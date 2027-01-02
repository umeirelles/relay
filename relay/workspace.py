"""Git checkout discovery and exclusive access to its link and hooks."""

import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import Stop


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, timeout=120)
    if result.returncode:
        raise Stop(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


def checkout(repo: Path) -> Path:
    if any(k in os.environ for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        raise Stop("Use a normal checkout without Git directory overrides.")
    os.chdir(repo)
    os.chdir(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
    return Path(os.fsdecode(git("rev-parse", "--absolute-git-dir").rstrip(b"\n")))


@contextmanager
def locked(gitdir: Path):
    # Share the lock with already-running links, including earlier releases.
    directory = gitdir / "relay"
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Stop("Another Relay run is active in this checkout.") from exc
        yield
