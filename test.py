#!/usr/bin/env python3
"""test.py — Synthetic test for the patch tooling. Stdlib only.

Creates a throwaway repo under the system temp dir, exercises export.py /
apply.py / upgrade.py against it, asserts on outcomes. Touches nothing
outside the temp directory.

Usage:
    Linux / macOS:
        ./tools/test.py            run all scenarios
        ./tools/test.py --keep     don't delete the temp dir on exit
        ./tools/test.py --verbose  show subprocess output

    Windows:
        python tools\\test.py
        python tools\\test.py --keep
        python tools\\test.py --verbose

Layout produced inside the temp dir:

    <tmp>/cfh-test-XXXX/
    ├── remote.git/                  bare repo acting as 'origin'
    ├── src/                         synthetic chromium/src checkout
    └── Patches/
        ├── tools/                   copy of the real tools
        └── <tag>/                   per-version snapshots from export.py
            ├── manifest.json
            └── chrome/browser/hello.cc.patch
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


THIS_DIR = Path(__file__).resolve().parent
TOOL_FILES = ["_lib.py", "export.py", "apply.py", "upgrade.py"]


# ── Tiny test framework ────────────────────────────────────────────


class T:
    """Tracks pass/fail and prints. No external dep on pytest."""
    def __init__(self) -> None:
        self.passed = 0
        self.failed: list[str] = []

    def ok(self, msg: str) -> None:
        self.passed += 1
        print(f"  OK   {msg}")

    def fail(self, msg: str) -> None:
        self.failed.append(msg)
        print(f"  FAIL {msg}", file=sys.stderr)

    def expect(self, cond: bool, msg: str) -> bool:
        (self.ok if cond else self.fail)(msg)
        return cond

    def summary(self) -> int:
        total = self.passed + len(self.failed)
        print()
        if self.failed:
            print(f"FAILED  {len(self.failed)}/{total}")
            for line in self.failed:
                print(f"  - {line}", file=sys.stderr)
            return 1
        print(f"PASSED  {total}/{total}")
        return 0


# ── Subprocess helpers ─────────────────────────────────────────────


def run(args: list[str], cwd: Path, verbose: bool = False,
        env_extra: dict | None = None) -> subprocess.CompletedProcess:
    import os
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    r = subprocess.run(
        args, cwd=str(cwd), capture_output=True,
        text=True, encoding="utf-8", errors="surrogateescape", env=env,
    )
    if verbose:
        print(f"$ {' '.join(args)}  (cwd={cwd})")
        if r.stdout:
            print(r.stdout, end="")
        if r.stderr:
            print(r.stderr, end="", file=sys.stderr)
    return r


def git(args: list[str], cwd: Path, verbose: bool = False) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd, verbose)


# ── Test environment setup ─────────────────────────────────────────


def build_sandbox(verbose: bool = False) -> Path:
    """Create /tmp/cfh-test-X/ with src/, Patches/, and a bare remote."""
    root = Path(tempfile.mkdtemp(prefix="cfh-test-"))
    (root / "Patches").mkdir()
    (root / "Patches" / "tools").mkdir()

    # Copy the four real tool files in. Pure copy (works on Windows; no symlinks).
    for fname in TOOL_FILES:
        shutil.copy2(THIS_DIR / fname, root / "Patches" / "tools" / fname)

    # Bare remote repo (so upgrade.py has a remote to fetch from).
    remote = root / "remote.git"
    git(["init", "--bare", str(remote)], cwd=root, verbose=verbose)

    # Working src/.
    src = root / "src"
    src.mkdir()
    git(["init", "-b", "main", str(src)], cwd=root, verbose=verbose)
    # Identity so commits don't blow up on machines without a global config.
    git(["config", "user.email", "test@example.com"], cwd=src, verbose=verbose)
    git(["config", "user.name", "test"], cwd=src, verbose=verbose)
    # Disable line-ending conversion so byte-exact diffs round-trip on Windows.
    git(["config", "core.autocrlf", "false"], cwd=src, verbose=verbose)
    git(["config", "core.safecrlf", "false"], cwd=src, verbose=verbose)
    git(["remote", "add", "origin", str(remote)], cwd=src, verbose=verbose)

    # Initial content.
    (src / "chrome" / "browser").mkdir(parents=True)
    (src / "chrome" / "browser" / "hello.cc").write_text(
        '#include <iostream>\nint main(){std::cout<<"hello\\n";return 0;}\n',
        encoding="utf-8",
    )
    git(["add", "-A"], cwd=src, verbose=verbose)
    git(["commit", "-m", "initial"], cwd=src, verbose=verbose)
    git(["tag", "143.0.7499.170"], cwd=src, verbose=verbose)
    git(["push", "origin", "main", "--tags"], cwd=src, verbose=verbose)

    return root


def make_branch_with_changes(root: Path, tag: str, verbose: bool = False) -> None:
    """Branch off `tag` as my_local_<tag>; modify hello.cc; commit."""
    src = root / "src"
    git(["checkout", "-B", f"my_local_{tag}", tag], cwd=src, verbose=verbose)
    f = src / "chrome" / "browser" / "hello.cc"
    f.write_text(
        '#include <iostream>\nint main(){std::cout<<"PATCHED\\n";return 0;}\n',
        encoding="utf-8",
    )
    git(["commit", "-am", "patched"], cwd=src, verbose=verbose)


def make_upstream_tag(root: Path, new_tag: str, verbose: bool = False) -> None:
    """Switch to main, add a non-conflicting upstream change, tag it."""
    src = root / "src"
    git(["checkout", "main"], cwd=src, verbose=verbose)
    (src / "AUTHORS").write_text("upstream change in v2\n", encoding="utf-8")
    git(["add", "-A"], cwd=src, verbose=verbose)
    git(["commit", "-m", "upstream v2"], cwd=src, verbose=verbose)
    git(["tag", new_tag], cwd=src, verbose=verbose)
    git(["push", "origin", "main", "--tags"], cwd=src, verbose=verbose)
    # Return to the patched branch so subsequent ops have a base.
    git(["checkout", "my_local_143.0.7499.170"], cwd=src, verbose=verbose)


# ── Scenarios ──────────────────────────────────────────────────────


def scn_export_dry_run(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] export.py --dry-run")
    tools = root / "Patches" / "tools"
    r = run([sys.executable, str(tools / "export.py"), "--dry-run"],
            cwd=tools, verbose=verbose)
    t.expect(r.returncode == 0, "dry-run exits 0")
    t.expect("chrome/browser/hello.cc" in r.stdout,
             "dry-run lists the modified file")
    t.expect(not (root / "Patches" / "143.0.7499.170").exists(),
             "dry-run creates no version dir")


def scn_export_writes_patches(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] export.py (real run)")
    tools = root / "Patches" / "tools"
    r = run([sys.executable, str(tools / "export.py")], cwd=tools, verbose=verbose)
    t.expect(r.returncode == 0, "export exits 0")

    version_dir = root / "Patches" / "143.0.7499.170"
    t.expect(version_dir.is_dir(), "Patches/143.0.7499.170/ exists")

    patch = version_dir / "chrome" / "browser" / "hello.cc.patch"
    t.expect(patch.is_file(), f"patch exists at {version_dir.name}/chrome/browser/hello.cc.patch")
    t.expect(patch.read_bytes().startswith(b"diff --git"),
             "patch starts with 'diff --git'")

    manifest = version_dir / "manifest.json"
    t.expect(manifest.is_file(), "manifest.json exists in version dir")
    import json
    try:
        m = json.loads(manifest.read_text(encoding="utf-8"))
        t.expect(m["base"] == "143.0.7499.170", "manifest base tag correct")
        t.expect(m["file_count"] == 1, "manifest file_count == 1")
        t.expect(len(m["sha256"]) == 64, "manifest sha256 is 64 hex chars")
    except Exception as e:
        t.fail(f"manifest unreadable: {e}")


def scn_export_no_changes(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] export.py with no diff against base")
    src = root / "src"
    git(["checkout", "143.0.7499.170"], cwd=src, verbose=verbose)
    git(["checkout", "-B", "my_local_143.0.7499.170"], cwd=src, verbose=verbose)
    tools = root / "Patches" / "tools"
    r = run([sys.executable, str(tools / "export.py")], cwd=tools, verbose=verbose)
    t.expect(r.returncode == 0, "no-changes exits 0")
    t.expect("no changes" in r.stdout.lower(), "prints 'no changes' message")
    # Restore patched state for downstream scenarios.
    make_branch_with_changes(root, "143.0.7499.170", verbose)
    # Re-export so apply scenarios have something to work with.
    run([sys.executable, str(tools / "export.py")], cwd=tools, verbose=verbose)


def scn_export_wrong_branch(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] export.py off a non-my_local_ branch")
    src = root / "src"
    git(["checkout", "main"], cwd=src, verbose=verbose)
    tools = root / "Patches" / "tools"
    r = run([sys.executable, str(tools / "export.py")], cwd=tools, verbose=verbose)
    t.expect(r.returncode != 0, "refuses to run (non-zero exit)")
    t.expect("my_local_" in r.stderr, "stderr explains the my_local_ requirement")
    git(["checkout", "my_local_143.0.7499.170"], cwd=src, verbose=verbose)


def scn_apply_dry_run(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] apply.py --dry-run on a fresh checkout")
    src = root / "src"
    # Bare tag, no patches applied — simulates a fresh sync from another machine.
    git(["checkout", "-B", "fresh", "143.0.7499.170"], cwd=src, verbose=verbose)
    tools = root / "Patches" / "tools"
    # Branch isn't my_local_*, so --from is required.
    r = run([sys.executable, str(tools / "apply.py"), "--dry-run",
             "--from=143.0.7499.170"],
            cwd=tools, verbose=verbose)
    t.expect(r.returncode == 0, "dry-run exits 0 (no conflicts)")
    content = (src / "chrome" / "browser" / "hello.cc").read_text(encoding="utf-8")
    t.expect("PATCHED" not in content, "dry-run did not modify the file")


def scn_apply_writes_changes(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] apply.py (real run)")
    src = root / "src"
    tools = root / "Patches" / "tools"
    r = run([sys.executable, str(tools / "apply.py"), "--from=143.0.7499.170"],
            cwd=tools, verbose=verbose)
    t.expect(r.returncode == 0, "apply exits 0")
    content = (src / "chrome" / "browser" / "hello.cc").read_text(encoding="utf-8")
    t.expect("PATCHED" in content, "file contains the patched string")


def scn_apply_refuses_dirty(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] apply.py refuses on dirty tree")
    src = root / "src"
    git(["reset", "--hard", "143.0.7499.170"], cwd=src, verbose=verbose)
    # Introduce a dirty edit
    (src / "chrome" / "browser" / "hello.cc").write_text(
        "stray edit\n", encoding="utf-8")
    tools = root / "Patches" / "tools"
    r = run([sys.executable, str(tools / "apply.py")], cwd=tools, verbose=verbose)
    t.expect(r.returncode == 1, "exits 1 on dirty tree")
    t.expect("uncommitted" in r.stderr.lower(), "stderr names the cause")
    git(["checkout", "--", "."], cwd=src, verbose=verbose)


def scn_upgrade_clean(root: Path, t: T, verbose: bool) -> None:
    print("\n[scn] upgrade.py to a new tag (clean replay)")
    src = root / "src"
    # Make sure we're on the patched branch first (previous scenario put us on 'fresh').
    git(["checkout", "my_local_143.0.7499.170"], cwd=src, verbose=verbose)
    make_upstream_tag(root, "144.0.7500.0", verbose)
    tools = root / "Patches" / "tools"
    r = run([sys.executable, str(tools / "upgrade.py"), "144.0.7500.0"],
            cwd=tools, verbose=verbose)
    t.expect(r.returncode == 0, "upgrade exits 0 (clean replay)")
    current = git(["branch", "--show-current"], cwd=src).stdout.strip()
    t.expect(current == "my_local_144.0.7500.0",
             "now on new my_local_<tag> branch")
    content = (src / "chrome" / "browser" / "hello.cc").read_text(encoding="utf-8")
    t.expect("PATCHED" in content, "patched content survives the upgrade")


# ── Main ───────────────────────────────────────────────────────────


def main() -> int:
    p = argparse.ArgumentParser(prog="test_harness.py",
                                description="Synthetic test for the patch tooling.")
    p.add_argument("--keep", action="store_true",
                   help="Leave the temp dir on exit for inspection.")
    p.add_argument("--verbose", action="store_true",
                   help="Print subprocess output as scenarios run.")
    args = p.parse_args()

    t = T()
    root = build_sandbox(verbose=args.verbose)
    print(f"sandbox: {root}")

    try:
        make_branch_with_changes(root, "143.0.7499.170", verbose=args.verbose)

        scn_export_dry_run(root, t, args.verbose)
        scn_export_writes_patches(root, t, args.verbose)
        scn_export_no_changes(root, t, args.verbose)
        scn_export_wrong_branch(root, t, args.verbose)
        scn_apply_dry_run(root, t, args.verbose)
        scn_apply_writes_changes(root, t, args.verbose)
        scn_apply_refuses_dirty(root, t, args.verbose)
        scn_upgrade_clean(root, t, args.verbose)

    finally:
        if args.keep:
            print(f"\nsandbox kept at: {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
            print(f"\nsandbox cleaned: {root}")

    return t.summary()


if __name__ == "__main__":
    sys.exit(main())
