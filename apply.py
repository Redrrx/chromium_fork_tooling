#!/usr/bin/env python3
"""apply.py — Apply Patches/<tag>/*.patch onto chromium/src.

Usage:
    apply.py                       apply patches for the current branch's tag
    apply.py --from=<tag>          apply patches from a specific version dir
    apply.py --dry-run             report which patches would apply cleanly
    apply.py --help / --version

Requires: Python 3.8+, clean working tree in chromium/src.
Env:      CHROMIUM_SRC, LOG_LEVEL (quiet|info|debug)
Exits:    0 all clean / 1 conflicts / 3 internal rollback fired
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _lib import (  # noqa: E402
    Paths, die, err, fail_block, file_lock, git_text,
    make_logger, progress, setup_paths,
)


VERSION = "4.0"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="apply.py",
        description="Apply Patches/<tag>/*.patch onto chromium/src.",
    )
    p.add_argument("--from", dest="from_tag", default="",
                   help="Version dir to apply from (default: current branch's tag).")
    p.add_argument("--dry-run", action="store_true",
                   help="Check which patches would apply cleanly. Write nothing.")
    p.add_argument("--version", action="version", version=f"apply.py v{VERSION}")
    return p.parse_args()


# Exit if working tree has uncommitted edits.
def refuse_if_dirty(paths: Paths) -> None:
    raw = git_text(["status", "--porcelain"], cwd=paths.chromium_src, check=False)
    dirty = [ln for ln in raw.splitlines() if ln and not ln.startswith("?")]
    if not dirty:
        return
    err(
        f"working tree has {len(dirty)} uncommitted change(s); refusing to apply.",
        "applying patches on top of dirty state would entangle your edits with ours.",
        *(f"  {line}" for line in dirty[:10]),
        *([f"  ... and {len(dirty) - 10} more"] if len(dirty) > 10 else []),
        hint="commit, stash, or `git checkout -- .` before re-running.",
    )
    sys.exit(1)


# Decide which version dir to read patches from.
def resolve_source_dir(paths: Paths, from_tag: str, log) -> tuple[Path, str]:
    if from_tag:
        tag = from_tag
    else:
        branch = git_text(["branch", "--show-current"],
                          cwd=paths.chromium_src, check=False).strip()
        if not branch.startswith("my_local_"):
            die(log,
                f"cannot determine source version: current branch '{branch}' "
                "is not my_local_*",
                "either branch into my_local_<tag> or pass --from=<tag> explicitly.",
                hint="apply.py --from=146.0.7680.177")
        tag = branch[len("my_local_"):]

    src = paths.patches_dir / tag
    if not src.is_dir():
        die(log,
            f"no patches dir at Patches/{tag}/",
            "either you've never exported for this version, or the dir was deleted.",
            hint=f"ls {paths.patches_dir}  # see available versions")
    return src, tag


# Sorted so parent paths apply before children.
def collect_patches(source_dir: Path) -> list[Path]:
    return sorted(source_dir.rglob("*.patch"))


def patch_target(source_dir: Path, patch: Path) -> str:
    rel = patch.relative_to(source_dir).as_posix()
    return rel[: -len(".patch")]


# Enforce one patch per source file.
def assert_unique_targets(source_dir: Path, patches: list[Path], log) -> None:
    seen: set[str] = set()
    for p in patches:
        src = patch_target(source_dir, p)
        if src in seen:
            die(log,
                f"two patches target the same source: {src}",
                "one source file may have at most one .patch — applying twice would corrupt the tree.",
                hint=f"find {source_dir} -name '*.patch' | grep '{src}' to inspect.")
        seen.add(src)


# Dry-check every patch via git apply --check. Nothing changes on disk.
def preflight(paths: Paths, source_dir: Path, patches: list[Path], dry_run: bool
              ) -> tuple[list[Path], list[Path], dict[Path, str]]:
    clean: list[Path] = []
    conflicts: list[Path] = []
    reasons: dict[Path, str] = {}
    tick = progress("checking", len(patches))

    for idx, p in enumerate(patches, 1):
        src = patch_target(source_dir, p)
        r = subprocess.run(
            ["git", "apply", "--check", str(p)],
            cwd=str(paths.chromium_src), check=False,
            capture_output=True, text=True,
            encoding="utf-8", errors="surrogateescape",
        )
        if r.returncode == 0:
            clean.append(p)
            if dry_run:
                tick(idx); print(f"  OK:       {src}")
                continue
        else:
            err_lines = [ln for ln in r.stderr.splitlines() if ln.strip()]
            reason = err_lines[0] if err_lines else "unspecified"
            conflicts.append(p)
            reasons[p] = reason
            tick(idx)
            print(f"  CONFLICT: {src}", file=sys.stderr)
            print(f"            └─ {reason}", file=sys.stderr)
            continue
        tick(idx)

    return clean, conflicts, reasons


# Apply patches that passed preflight. Tracks modified vs created files.
def apply_clean_set(paths: Paths, source_dir: Path, clean: list[Path]
                    ) -> tuple[int, list[str], list[str], list[str]]:
    ok = 0
    apply_failures: list[str] = []
    modified: list[str] = []
    new_files: list[str] = []
    tick = progress("applying", len(clean))

    for idx, p in enumerate(clean, 1):
        src_rel = patch_target(source_dir, p)
        target = paths.chromium_src / src_rel
        (modified if target.exists() else new_files).append(src_rel)

        r = subprocess.run(
            ["git", "apply", str(p)],
            cwd=str(paths.chromium_src), check=False,
            capture_output=True, text=True,
            encoding="utf-8", errors="surrogateescape",
        )
        if r.returncode == 0:
            ok += 1
            tick(idx); print(f"  OK:       {src_rel}")
            continue

        err_lines = [ln for ln in r.stderr.splitlines() if ln.strip()]
        reason = err_lines[0] if err_lines else "apply failed"
        apply_failures.append(f"{src_rel} ({reason})")
        tick(idx)
        print(f"  APPLY FAIL: {src_rel}", file=sys.stderr)
        print(f"              └─ {reason}", file=sys.stderr)

    return ok, apply_failures, modified, new_files


# Restore only what we touched.
def rollback(paths: Paths, modified: list[str], new_files: list[str], log) -> None:
    log("warn", "rollback fired")
    print("\nrolling back applied patches...", file=sys.stderr)

    for i in range(0, len(modified), 100):
        chunk = modified[i:i + 100]
        subprocess.run(
            ["git", "checkout", "HEAD", "--", *chunk],
            cwd=str(paths.chromium_src), check=False, capture_output=True,
        )

    for f in new_files:
        (paths.chromium_src / f).unlink(missing_ok=True)

    for f in new_files:
        d = (paths.chromium_src / f).parent
        while d != paths.chromium_src and d.is_dir():
            try:
                d.rmdir()
            except OSError:
                break
            d = d.parent

    print("rollback complete; tree restored", file=sys.stderr)


def report_conflicts(source_dir: Path, ok: int, total: int,
                     conflicts: list[Path], reasons: dict[Path, str],
                     modified: list[str], new_files: list[str],
                     paths: Paths) -> None:
    lines: list[str] = []
    lines.append(f"{ok}/{total} clean patches APPLIED.")
    lines.append(f"{len(conflicts)} patch(es) NOT APPLIED (conflicts).")
    lines.append("")
    lines.append("STATE: chromium/src is PARTIALLY MODIFIED:")
    lines.append(f"  - modified files: {len(modified)} (visible in `git status`)")
    lines.append(f"  - new files created: {len(new_files)}")
    lines.append("  - conflicting patches are untouched on disk.")
    lines.append("")
    lines.append("CONFLICTS:")
    for c in conflicts:
        src = patch_target(source_dir, c)
        lines.append(f"  - {src}")
        lines.append(f"      reason: {reasons.get(c, 'unspecified')}")
    lines.append("")
    lines.append("NEXT:")
    lines.append(f"  inspect each: git apply --reject {source_dir}/<path>.patch")
    lines.append("  fix manually, build, then re-export:")
    lines.append(f"  re-export:    {paths.script_dir}/export.py")
    lines.append("")
    lines.append("ROLLBACK (drop everything this run applied):")
    if modified:
        sample = " ".join(modified[:3]) + (" ..." if len(modified) > 3 else "")
        lines.append(f"  git checkout HEAD -- {sample}")
    if new_files:
        lines.append(f"  rm {len(new_files)} new file(s)")

    fail_block(
        f"!! APPLY INCOMPLETE — {ok}/{total} applied, {len(conflicts)} conflict(s)",
        lines,
    )


def main() -> int:
    args = parse_args()
    paths = setup_paths(__file__)
    log = make_logger(paths.log_file, "apply")

    with file_lock(paths.patches_dir / ".apply.lock"):
        log("info", f"started dry_run={args.dry_run} from={args.from_tag or 'auto'}")

        refuse_if_dirty(paths)

        source_dir, source_tag = resolve_source_dir(paths, args.from_tag, log)
        branch = git_text(["branch", "--show-current"],
                          cwd=paths.chromium_src, check=False).strip() or "DETACHED"
        print(f"applying patches from: Patches/{source_tag}/")
        print(f"onto branch:           {branch}")

        manifest_path = source_dir / "manifest.json"
        if manifest_path.is_file():
            try:
                m = json.loads(manifest_path.read_text(encoding="utf-8"))
                print(f"manifest: base={m.get('base','?')} "
                      f"sha256={m.get('sha256','?')[:12]}... "
                      f"files={m.get('file_count','?')}")
            except (json.JSONDecodeError, OSError) as e:
                print(f"manifest: present but unreadable ({e})", file=sys.stderr)
        print()

        patches = collect_patches(source_dir)
        if not patches:
            print(f"no patches found in Patches/{source_tag}/")
            return 0

        assert_unique_targets(source_dir, patches, log)
        clean, conflicts, reasons = preflight(paths, source_dir, patches, args.dry_run)

        if args.dry_run:
            print()
            print(f"would apply: {len(clean)}/{len(patches)} clean, "
                  f"{len(conflicts)} conflict(s)")
            return 1 if conflicts else 0

        ok, apply_failures, modified, new_files = apply_clean_set(
            paths, source_dir, clean)

        verify_errors = 0
        if ok > 0 and not modified and not new_files:
            print(f"VERIFY: {ok} patches reported success but no files changed",
                  file=sys.stderr)
            verify_errors += 1
        if apply_failures:
            verify_errors += 1

        if verify_errors:
            rollback_lines = [
                "Some patches passed --check but failed during actual apply.",
                "This is rare and usually indicates whitespace or line-ending drift.",
                "",
            ]
            if apply_failures:
                rollback_lines.append("UNEXPECTED FAILURES:")
                for line in apply_failures:
                    rollback_lines.append(f"  - {line}")
                rollback_lines.append("")
            rollback_lines.extend([
                f"AUTO-ROLLBACK FIRING: restoring {len(modified)} modified file(s) "
                f"and removing {len(new_files)} new file(s).",
                "",
                "STATE AFTER ROLLBACK: chromium/src will match HEAD exactly.",
            ])
            fail_block(
                f"!! APPLY ABORTED — {len(apply_failures)} unexpected failure(s)",
                rollback_lines,
            )
            rollback(paths, modified, new_files, log)
            log("error", "verification failed; rollback fired")
            return 3

        print()
        print(f"result: {ok}/{len(patches)} applied, {len(conflicts)} conflict(s)")

        if conflicts:
            report_conflicts(source_dir, ok, len(patches), conflicts, reasons,
                             modified, new_files, paths)
            log("warn", f"conflicts={len(conflicts)} clean={ok}")
            return 1

        log("info", f"ok {ok}/{len(patches)}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
