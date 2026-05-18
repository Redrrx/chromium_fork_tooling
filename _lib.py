"""Shared helpers. Linux / macOS / Windows. Python 3.8+. Stdlib only."""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable


@dataclass(frozen=True)
class Paths:
    script_dir: Path
    patches_dir: Path
    chromium_src: Path
    log_file: Path


def setup_paths(script_file: str) -> Paths:
    # Patches/ sits above tools/. chromium/src sits next to Patches/.
    script_dir = Path(script_file).resolve().parent
    patches_dir = script_dir.parent
    env_src = os.environ.get("CHROMIUM_SRC", "").strip()
    chromium_src = Path(env_src).resolve() if env_src else (patches_dir.parent / "src").resolve()

    if not (chromium_src / ".git").is_dir():
        print(f"ERROR: cannot find chromium/src (tried {chromium_src})", file=sys.stderr)
        print("       set CHROMIUM_SRC env var to override", file=sys.stderr)
        sys.exit(1)

    return Paths(script_dir, patches_dir, chromium_src, patches_dir / ".log")


def make_logger(log_file: Path, script_name: str):
    # log(severity, msg) writes to .log and stderr. LOG_LEVEL: quiet|info|debug.
    level = os.environ.get("LOG_LEVEL", "info")

    def log(severity: str, msg: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(f"{ts}\t{severity}\t{script_name}\t{msg}\n")
        except OSError:
            pass
        if level == "quiet" and severity != "error":
            return
        print(f"[{severity}] {msg}", file=sys.stderr)

    return log


@contextmanager
def file_lock(path: Path):
    # Non-blocking exclusive lock. fcntl on POSIX, msvcrt on Windows.
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("w")
    try:
        if sys.platform == "win32":
            import msvcrt
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                print(f"ERROR: another instance running (lock: {path})", file=sys.stderr)
                sys.exit(1)
            try:
                yield
            finally:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(f"ERROR: another instance running (lock: {path})", file=sys.stderr)
                sys.exit(1)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        fh.close()


def git_text(args: Iterable[str], cwd: Path, check: bool = True) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd), check=check, capture_output=True,
        text=True, encoding="utf-8", errors="surrogateescape",
    ).stdout


def git_bytes(args: Iterable[str], cwd: Path, check: bool = True) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd), check=check, capture_output=True,
    ).stdout


def git_ok(args: Iterable[str], cwd: Path) -> bool:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd), check=False, capture_output=True,
    ).returncode == 0


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def err(msg: str, *details: str, hint: str = "") -> None:
    # Loud failure message: 'ERROR: msg' + indented details + optional hint.
    print(f"\nERROR: {msg}", file=sys.stderr)
    for d in details:
        print(f"    {d}", file=sys.stderr)
    if hint:
        print(f"    hint: {hint}", file=sys.stderr)
    print(file=sys.stderr)


def warn(msg: str, *details: str) -> None:
    print(f"\nWARNING: {msg}", file=sys.stderr)
    for d in details:
        print(f"    {d}", file=sys.stderr)


def fail_block(title: str, lines: Iterable[str]) -> None:
    # Incident-report box for stateful failures (verify fail, rollback fired).
    bar = "=" * 64
    print(f"\n{bar}", file=sys.stderr)
    print(title, file=sys.stderr)
    print(bar, file=sys.stderr)
    for line in lines:
        print(line, file=sys.stderr)
    print(f"{bar}\n", file=sys.stderr)


def die(log, msg: str, *details: str, hint: str = "") -> None:
    log("error", msg)
    err(msg, *details, hint=hint)
    sys.exit(1)


def progress(label: str, total: int) -> Callable[[int], None]:
    # Returns update(i). Renders '[####    ] i/total' on stderr, overwriting.
    # No-op when stderr isn't a TTY (CI, redirected logs) or total is 0.
    if total <= 0 or not sys.stderr.isatty():
        return lambda _i: None

    width = 28
    last = [-1]

    def update(i: int) -> None:
        # Throttle to avoid flooding when total is small or i increments per file.
        pct = int(100 * i / total)
        if pct == last[0] and i < total:
            return
        last[0] = pct
        done = int(width * i / total)
        bar = "█" * done + "░" * (width - done)
        sys.stderr.write(f"\r{label} [{bar}] {i}/{total}")
        sys.stderr.flush()
        if i >= total:
            sys.stderr.write("\n")

    return update
