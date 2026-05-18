#!/usr/bin/env python3
"""upgrade.py — Bump chromium/src to a new tag and replay patches.

Usage:
    upgrade.py <new-tag>                    bump and apply
    upgrade.py <new-tag> --remote=<name>    use a specific git remote
    upgrade.py --help / --version

Requires: Python 3.8+, clean working tree in chromium/src, currently on
          a my_local_<prev-tag> branch (so we know which version dir to
          replay from).
Env:      CHROMIUM_SRC, LOG_LEVEL (quiet|info|debug)
Exits:    0 clean apply / 1 conflicts (branch kept) / 2 bad args /
          3 catastrophic apply (branch deleted, tree restored)
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _lib import (  # noqa: E402
    Paths, die, err, fail_block, file_lock, git_ok, git_text,
    make_logger, setup_paths,
)


VERSION = "4.0"
TAG_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="upgrade.py",
        description="Bump chromium/src to a new tag and replay patches.",
    )
    p.add_argument("tag", help="Chromium release tag, e.g. 147.0.7700.100")
    p.add_argument("--remote", default="",
                   help="Git remote to fetch from (default: origin).")
    p.add_argument("--version", action="version", version=f"upgrade.py v{VERSION}")
    args = p.parse_args()
    if not TAG_RE.match(args.tag):
        print(f"ERROR: '{args.tag}' doesn't look like a Chromium tag (N.N.N.N)",
              file=sys.stderr)
        sys.exit(2)
    return args


def refuse_if_dirty(paths: Paths) -> None:
    raw = git_text(["status", "--porcelain"], cwd=paths.chromium_src, check=False)
    dirty = [ln for ln in raw.splitlines() if ln and not ln.startswith("?")]
    if not dirty:
        return
    err(
        f"working tree has {len(dirty)} uncommitted change(s); refusing to upgrade.",
        "an upgrade creates a new branch and rebases your tree onto it — dirty",
        "edits would end up in the new branch entangled with patch contents.",
        *(f"  {line}" for line in dirty[:10]),
        *([f"  ... and {len(dirty) - 10} more"] if len(dirty) > 10 else []),
        hint="commit, stash, or `git checkout -- .` before re-running.",
    )
    sys.exit(1)


def refuse_if_branch_exists(paths: Paths, branch: str) -> None:
    if git_ok(["rev-parse", "--verify", "--quiet", branch], cwd=paths.chromium_src):
        err(
            f"branch {branch} already exists",
            "a previous upgrade attempt to this tag is still around.",
            "we refuse to silently clobber it.",
            hint=f"if you're sure: cd {paths.chromium_src} && git branch -D {branch}",
        )
        sys.exit(1)


# Snapshot the current branch and extract the prev tag from it.
# Bail if the user isn't on a my_local_<tag> branch.
def remember_prev(paths: Paths, log) -> tuple[str, str]:
    cur = git_text(["branch", "--show-current"], cwd=paths.chromium_src,
                   check=False).strip()
    if not cur:
        die(log,
            "current state is detached HEAD",
            "we need to know which version's patches to replay onto the new tag.",
            hint="git checkout my_local_<your-current-tag>  # then retry")
    if not cur.startswith("my_local_"):
        die(log,
            f"current branch '{cur}' is not my_local_*",
            "we need to know which version's patches to replay onto the new tag.",
            hint="git checkout my_local_<your-current-tag>  # then retry")
    return cur, cur[len("my_local_"):]


# Pick a git remote. Order: --remote=, origin, first listed.
def resolve_remote(paths: Paths, override: str, log) -> str:
    if override:
        if not git_ok(["remote", "get-url", override], cwd=paths.chromium_src):
            die(log, f"remote '{override}' does not exist")
        return override
    if git_ok(["remote", "get-url", "origin"], cwd=paths.chromium_src):
        return "origin"
    remotes = git_text(["remote"], cwd=paths.chromium_src).splitlines()
    if remotes:
        return remotes[0].strip()
    die(log, "no git remote configured; add origin or pass --remote=NAME")
    return ""


def fetch_tag(paths: Paths, remote: str, tag: str, log) -> None:
    print(f"=== step 1/3: fetching {tag} from {remote} ===")
    if git_ok(["rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"],
              cwd=paths.chromium_src):
        print("tag already available locally")
    else:
        r = subprocess.run(
            ["git", "fetch", remote, "tag", tag, "--no-tags"],
            cwd=str(paths.chromium_src), check=False,
            capture_output=True, text=True,
            encoding="utf-8", errors="surrogateescape",
        )
        if r.returncode != 0:
            git_err = (r.stderr.strip() or r.stdout.strip() or "no output").splitlines()[-1]
            die(log,
                f"git fetch of tag {tag} from {remote} failed",
                f"git said: {git_err}",
                hint="check network and that the tag actually exists upstream "
                     "(chromiumdash.appspot.com/releases).")

    if not git_ok(["rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"],
                  cwd=paths.chromium_src):
        die(log,
            f"tag '{tag}' does not resolve to a commit",
            "the fetch succeeded but the ref points at something other than a commit.",
            hint="possibly a corrupt fetch; try `git fetch --tags` then retry.")


def create_branch(paths: Paths, branch: str, tag: str, log) -> None:
    print()
    print(f"=== step 2/3: creating {branch} from {tag} ===")
    r = subprocess.run(
        ["git", "checkout", "-b", branch, tag],
        cwd=str(paths.chromium_src), check=False,
        capture_output=True, text=True,
        encoding="utf-8", errors="surrogateescape",
    )
    if r.returncode != 0:
        git_err = (r.stderr.strip() or r.stdout.strip() or "no output").splitlines()[-1]
        die(log,
            f"could not create branch {branch}",
            f"git said: {git_err}",
            hint="the tag exists locally — likely a branch-name conflict.")


def rollback_upgrade(paths: Paths, prev_branch: str, new_branch: str,
                     new_tag: str, log) -> None:
    log("warn", "rollback fired")
    print("\nrolling back upgrade...", file=sys.stderr)
    current = git_text(["branch", "--show-current"],
                       cwd=paths.chromium_src, check=False).strip()
    if current == new_branch:
        subprocess.run(["git", "reset", "--hard", new_tag],
                       cwd=str(paths.chromium_src), check=False, capture_output=True)
        subprocess.run(["git", "checkout", prev_branch],
                       cwd=str(paths.chromium_src), check=False, capture_output=True)
    subprocess.run(["git", "branch", "-D", new_branch],
                   cwd=str(paths.chromium_src), check=False, capture_output=True)
    print(f"rollback complete; on {prev_branch}, {new_branch} deleted", file=sys.stderr)


# Hand off to apply.py with --from=<prev_tag> so it reads the right version dir.
def run_apply(paths: Paths, prev_tag: str) -> int:
    print()
    print(f"=== step 3/3: applying patches from Patches/{prev_tag}/ ===")
    apply_script = paths.script_dir / "apply.py"
    return subprocess.run(
        [sys.executable, str(apply_script), f"--from={prev_tag}"],
        check=False,
    ).returncode


def report(paths: Paths, exit_code: int, prev_branch: str, new_branch: str,
           new_tag: str, log) -> None:
    print()
    print("=" * 48)
    if exit_code == 0:
        print("ALL PATCHES APPLIED CLEANLY")
        log("info", f"ok clean apply on {new_branch}")
    elif exit_code == 1:
        print("PATCHES APPLIED WITH CONFLICTS (see above)")
        print(f"branch {new_branch} kept so you can resolve them.")
        log("warn", f"conflicts on {new_branch}")
    else:
        print(f"APPLY FAILED (exit {exit_code})")
        print(f"branch {new_branch} deleted; back on {prev_branch}.")
        log("error", f"catastrophic apply exit={exit_code}")

    print()
    print(f"previous: {prev_branch}")
    print(f"new:      {new_branch}")

    if exit_code in (0, 1):
        print()
        if exit_code == 1:
            print("STATE: tree is on the new branch with clean patches applied.")
            print("       conflicting patches NOT applied (see above).")
        else:
            print("STATE: tree is on the new branch with all patches applied.")
        print()
        print("NEXT:")
        print(f"  cd {paths.chromium_src}")
        print("  gclient sync --with_branch_heads --with_tags")
        print("  autoninja -C out/Release chrome")
        print(f"  {paths.script_dir}/export.py    # snapshots to Patches/{new_tag}/")
        print()
        print("ABORT this upgrade entirely:")
        print(f"  cd {paths.chromium_src} && git reset --hard && \\")
        print(f"     git checkout {prev_branch} && git branch -D {new_branch}")
    else:
        print()
        print("STATE: tree restored to its pre-upgrade state on branch "
              f"'{prev_branch}'.")
    print("=" * 48)


def main() -> int:
    args = parse_args()
    paths = setup_paths(__file__)
    log = make_logger(paths.log_file, "upgrade")

    new_tag = args.tag
    new_branch = f"my_local_{new_tag}"

    with file_lock(paths.patches_dir / ".upgrade.lock"):
        log("info", f"started target={new_tag} remote={args.remote or 'default'}")

        refuse_if_dirty(paths)
        refuse_if_branch_exists(paths, new_branch)
        prev_branch, prev_tag = remember_prev(paths, log)

        # Sanity-check that we actually have patches for the previous version.
        prev_dir = paths.patches_dir / prev_tag
        if not prev_dir.is_dir():
            die(log,
                f"no patches dir at Patches/{prev_tag}/",
                f"the current branch is {prev_branch} but no patches exist for that tag.",
                hint=f"if you haven't snapshotted yet: {paths.script_dir}/export.py "
                     "(while on the current branch)")

        remote = resolve_remote(paths, args.remote, log)

        fetch_tag(paths, remote, new_tag, log)
        create_branch(paths, new_branch, new_tag, log)

        try:
            apply_exit = run_apply(paths, prev_tag)
        except Exception:
            rollback_upgrade(paths, prev_branch, new_branch, new_tag, log)
            raise

        if apply_exit not in (0, 1):
            rollback_upgrade(paths, prev_branch, new_branch, new_tag, log)

        report(paths, apply_exit, prev_branch, new_branch, new_tag, log)
        return apply_exit


if __name__ == "__main__":
    sys.exit(main())
