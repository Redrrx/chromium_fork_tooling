#!/usr/bin/env python3
"""export.py — Snapshot chromium/src changes to Patches/<tag>/*.patch.

Usage:
    export.py                 snapshot
    export.py --dry-run       list files, write nothing
    export.py --help / --version

Requires: Python 3.8+, current branch is my_local_<tag> in chromium/src.
Env:      CHROMIUM_SRC, LOG_LEVEL (quiet|info|debug)
Exits:    0 success / 1 user error or verification failure
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _lib import (  # noqa: E402
    Paths, die, err, fail_block, file_lock, git_bytes, git_ok, git_text,
    make_logger, progress, setup_paths, utc_now, warn,
)


VERSION = "4.0"

EXCLUDES = [
    ":!third_party/*/patches/*",
    ":!base/third_party/*/patches/*",
    ":!chrome/test/data/*/patches/*",
    ":!third_party/*/src/third_party/*",
    ":!docs/superpowers/*",
    ":!.zed/*",
    ":!.clangd",
    ":!.gitignore",
    ":!.claude/*",
]


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="export.py",
        description="Snapshot chromium/src changes to Patches/<tag>/*.patch.",
    )
    p.add_argument("--dry-run", action="store_true",
                   help="List files; write nothing.")
    p.add_argument("--version", action="version", version=f"export.py v{VERSION}")
    return p.parse_args()


# Confirm we're on my_local_<tag> and the tag exists.
def resolve_branch(paths: Paths, log) -> tuple[str, str]:
    branch = git_text(["branch", "--show-current"], cwd=paths.chromium_src).strip()
    if not branch.startswith("my_local_"):
        die(log,
            f"not on a my_local_* branch (current: '{branch or 'DETACHED HEAD'}')",
            "patches without a known upstream base are worthless.",
            hint="git checkout -B my_local_<chromium-tag> <chromium-tag>")
    base_tag = branch[len("my_local_"):]
    if not git_ok(["rev-parse", "--verify", base_tag], cwd=paths.chromium_src):
        die(log,
            f"base ref '{base_tag}' not found in repo",
            "the branch name implies a tag that this repo doesn't know about.",
            hint="git fetch --tags  # then retry")
    return branch, base_tag


# Files that differ between base tag and our branch. Null-safe parsing.
def collect_changed_files(paths: Paths, base_tag: str, branch: str) -> list[str]:
    raw = git_bytes(
        ["diff", f"{base_tag}..{branch}", "--diff-filter=d",
         "--name-only", "-z", "--", *EXCLUDES],
        cwd=paths.chromium_src,
    )
    return [f for f in raw.decode("utf-8", errors="surrogateescape").split("\0") if f]


# git shouldn't return dupes, but enforce the invariant anyway.
def assert_unique(files: list[str], log) -> None:
    seen: set[str] = set()
    for f in files:
        if f in seen:
            die(log,
                f"duplicate source in diff: {f}",
                "git diff returned the same path twice — this should not happen.",
                hint="something is wrong with the repository state; investigate manually.")
        seen.add(f)


# Loud warning that uncommitted edits won't be captured.
def warn_dirty(paths: Paths, log) -> None:
    raw = git_text(["status", "--porcelain", "--", *EXCLUDES],
                   cwd=paths.chromium_src, check=False)
    dirty = [ln for ln in raw.splitlines() if ln and not ln.startswith("?")]
    if not dirty:
        return
    log("warn", f"{len(dirty)} uncommitted change(s) will NOT be exported")
    print(f"WARNING: {len(dirty)} uncommitted change(s) will NOT be captured.", file=sys.stderr)
    for line in dirty[:5]:
        print(f"         {line}", file=sys.stderr)
    if len(dirty) > 5:
        print(f"         ... and {len(dirty) - 5} more", file=sys.stderr)


# Write one .patch per file into stage_dir. Returns counters + failure list.
def stage_patches(paths: Paths, stage_dir: Path,
                  base_tag: str, branch: str,
                  files: list[str]) -> tuple[int, int, int, list[str]]:
    ok = fail = empty = 0
    failed: list[str] = []
    tick = progress("staging", len(files))

    for idx, f in enumerate(files, 1):
        dest = stage_dir / f"{f}.patch"
        dest.parent.mkdir(parents=True, exist_ok=True)

        r = subprocess.run(
            ["git", "diff", f"{base_tag}..{branch}", "--", f],
            cwd=str(paths.chromium_src), check=False, capture_output=True,
        )

        if r.returncode != 0:
            err = r.stderr.decode("utf-8", errors="surrogateescape").splitlines()
            failed.append(f"{f} ({err[0] if err else 'git diff failed'})")
            fail += 1
        elif not r.stdout:
            empty += 1
        elif not r.stdout.startswith(b"diff --git"):
            failed.append(f"{f} (corrupt: missing 'diff --git' header)")
            fail += 1
        else:
            dest.write_bytes(r.stdout)
            ok += 1

        tick(idx)

    return ok, fail, empty, failed


# sha256(combined diff) must equal sha256(concat of per-file patches).
def verify_round_trip(paths: Paths, stage_dir: Path,
                      base_tag: str, branch: str,
                      files: list[str]) -> tuple[str, str, int]:
    combined = git_bytes(
        ["diff", f"{base_tag}..{branch}", "--diff-filter=d", "--", *EXCLUDES],
        cwd=paths.chromium_src,
    )
    combined_sha = hashlib.sha256(combined).hexdigest()

    h = hashlib.sha256()
    for f in files:
        p = stage_dir / f"{f}.patch"
        if p.is_file():
            h.update(p.read_bytes())

    return combined_sha, h.hexdigest(), sum(1 for _ in stage_dir.rglob("*.patch"))


# Atomic swap into Patches/<base_tag>/. Other version dirs are untouched.
def publish(paths: Paths, stage_dir: Path, base_tag: str) -> None:
    version_dir = paths.patches_dir / base_tag

    # Wipe any prior contents of this version dir; sibling version dirs survive.
    if version_dir.exists():
        shutil.rmtree(str(version_dir))
    version_dir.mkdir(parents=True)

    # Move staged patches in.
    for src in stage_dir.rglob("*.patch"):
        rel = src.relative_to(stage_dir)
        dst = version_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))


# Manifest written atomically inside the version dir.
def write_manifest(paths: Paths, base_tag: str, branch: str,
                   sha: str, file_count: int) -> None:
    version_dir = paths.patches_dir / base_tag
    target = version_dir / "manifest.json"
    manifest = {
        "base": base_tag,
        "type": "tag",
        "source_branch": branch,
        "generated": utc_now(),
        "sha256": sha,
        "file_count": file_count,
        "exporter_version": VERSION,
    }
    fd, tmp_path = tempfile.mkstemp(dir=str(version_dir), prefix=".manifest.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def report(ok: int, fail: int, empty: int, failed: list[str],
           base_tag: str, sha: str, paths: Paths, log) -> None:
    if empty:
        print(f"note: {empty} file(s) produced empty patches (skipped)")
    if fail:
        print(f"warning: {fail} file(s) failed:", file=sys.stderr)
        for line in failed:
            print(f"  - {line}", file=sys.stderr)
    print()
    print(f"ok: {ok} patches written to {paths.patches_dir.name}/{base_tag}/")
    print(f"    sha256: {sha}")
    log("info", f"ok {ok} patches into {base_tag}/ sha256={sha}")


def main() -> int:
    args = parse_args()
    paths = setup_paths(__file__)
    log = make_logger(paths.log_file, "export")

    with file_lock(paths.patches_dir / ".export.lock"):
        log("info", f"started dry_run={args.dry_run}")

        branch, base_tag = resolve_branch(paths, log)
        files = collect_changed_files(paths, base_tag, branch)

        if not files:
            print(f"no changes between {base_tag} and {branch}")
            return 0

        assert_unique(files, log)
        warn_dirty(paths, log)

        print(f"exporting {len(files)} patches ({base_tag} -> {branch}) "
              f"to {paths.patches_dir.name}/{base_tag}/")

        if args.dry_run:
            for f in files:
                print(f)
            return 0

        with tempfile.TemporaryDirectory(prefix="patches-export.") as stage_str:
            stage = Path(stage_str)
            ok, fail, empty, failed = stage_patches(paths, stage, base_tag, branch, files)
            combined_sha, concat_sha, staged_count = verify_round_trip(
                paths, stage, base_tag, branch, files
            )

            verify_lines: list[str] = []
            if staged_count != ok:
                verify_lines.append(
                    f"COUNT MISMATCH: expected {ok} staged files, found {staged_count} on disk")
            if ok + fail + empty != len(files):
                verify_lines.append(
                    f"ACCOUNTING: {len(files)} files in diff but only "
                    f"{ok + fail + empty} accounted for (ok={ok} fail={fail} empty={empty})")
            if combined_sha != concat_sha:
                verify_lines.append("SHA256 ROUND-TRIP FAILED:")
                verify_lines.append(f"  combined diff:    {combined_sha}")
                verify_lines.append(f"  concatenated:     {concat_sha}")
                verify_lines.append("  the per-file patches do not reconstruct the original diff.")

            if verify_lines:
                log("error", f"verification failed: {len(verify_lines)} check(s)")
                fail_block(
                    f"!! EXPORT ABORTED — verification failed ({len(verify_lines)} check(s))",
                    [
                        *verify_lines,
                        "",
                        f"STATE: nothing was published. Patches/{base_tag}/ on disk is UNCHANGED.",
                        "       the staged output is in a tmpdir and will be discarded.",
                        "",
                        "ACTION: this usually means the excludes filter and your actual changes",
                        "        disagree. Inspect manually:",
                        f"          cd {paths.chromium_src}",
                        f"          git diff {base_tag}..{branch} --diff-filter=d --stat",
                    ],
                )
                return 1

            publish(paths, stage, base_tag)
            write_manifest(paths, base_tag, branch, combined_sha, ok)

        report(ok, fail, empty, failed, base_tag, combined_sha, paths, log)
        return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
