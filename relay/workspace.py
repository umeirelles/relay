"""Own the checkout lock, Git snapshot and user-supplied check command."""

import contextlib
import fcntl
import hashlib
import os
import re
import signal
import subprocess as sp
import tempfile
from pathlib import Path

from relay.model import EMPTY, Stop

MAX_PATCH = 240_000


def git(*args, env=None):
    p = sp.run(["git", *args], capture_output=True, env=env, timeout=120)
    if p.returncode:
        raise Stop(
            p.stderr.decode(errors="replace").strip() or f"git {args[0]} failed", category="git_error"
        )
    return p.stdout


def checkout():
    """One NUL-delimited read for HEAD, branch, staged changes and new files."""
    status = git(
        "--no-optional-locks",
        "status",
        "--porcelain=v2",
        "--branch",
        "-z",
        "--no-ahead-behind",
        "--no-renames",
        "--untracked-files=normal",
        "--ignore-submodules=none",
    )
    headers = {}
    changed = new_files = False
    for entry in status.split(b"\0"):
        if not entry:
            continue
        if entry.startswith(b"# "):
            name, _, value = entry[2:].partition(b" ")
            headers[name] = value
            continue
        changed = True
        if entry.startswith(b"? "):
            new_files = True
        elif not entry.startswith(b"1 ."):
            raise Stop(
                "The staging area changed. Inspect it before continuing.", category="checkout_changed"
            )
    oid, branch = headers.get(b"branch.oid"), headers.get(b"branch.head")
    if not oid or oid == b"(initial)" or not branch:
        raise Stop("Start from a Git checkout with an existing commit.")
    return (oid.decode(), os.fsdecode(branch)), changed, new_files


def starting_point():
    base, changed, _ = checkout()
    if changed:
        raise Stop("Start from a clean checkout. Your pending edits were left untouched.")
    return base


def snapshot(home, original):
    """Only new files need an auxiliary index. Never stage anything in the user's index."""
    base, changed, new_files = checkout()
    if base != original:
        raise Stop(
            "The branch or HEAD changed. Inspect the checkout before continuing.",
            category="checkout_changed",
        )
    if not changed:
        return EMPTY, ""
    flags = (
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "--ignore-submodules=none",
        "--full-index",
        original[0],
        "--",
    )
    if new_files:
        with tempfile.TemporaryDirectory(dir=home) as temporary:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(temporary) / "index"))
            git("read-tree", original[0], env=env)
            # Intent-to-add includes untracked files in the diff without staging their contents.
            git("add", "--intent-to-add", "--", ".", env=env)
            patch = git("diff", *flags, env=env)
    else:
        patch = git("diff", *flags)
    if len(patch) > MAX_PATCH:
        raise Stop(
            f"Patch exceeds {MAX_PATCH:,} bytes. Split the task for a complete review.",
            category="unsupported_patch",
        )
    if re.search(rb"^Binary files .* differ$", patch, re.M):
        raise Stop(
            "Binary change detected. This version reviews text patches only.",
            category="unsupported_patch",
        )
    if re.search(rb"^(?:new file mode |deleted file mode |index .* )160000$", patch, re.M):
        raise Stop("Submodule change detected. Review it separately.", category="unsupported_patch")
    try:
        return hashlib.sha256(patch).hexdigest(), patch.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Stop("This version reviews UTF-8 patches only.", category="unsupported_patch") from exc


@contextlib.contextmanager
def locked(home):
    with (home / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Stop("Another Relay run is active in this checkout. Nothing was queued.") from exc
        yield lock.fileno()


class LocalWorkspace:
    def __init__(self, job, lease):
        self.job, self.lease = job, lease

    def snapshot(self, base):
        return snapshot(self.job.parent, base)

    def check(self, command, number, attempt, timeout):
        """Keep the full log on disk and send at most its last 8 KB to the agents."""
        log = self.job / f"check-{number}-{attempt[:10]}.log"
        with log.open("w+b") as out:
            child = sp.Popen(
                command,
                start_new_session=True,
                umask=0o077,
                pass_fds=(self.lease,),
                stdin=sp.DEVNULL,
                stdout=out,
                stderr=sp.STDOUT,
            )
            try:
                child.wait(timeout=timeout)
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                with contextlib.suppress(sp.TimeoutExpired):
                    child.wait(timeout=3)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                raise
            size = os.fstat(out.fileno()).st_size
            out.seek(max(0, size - 8000))
            return child.returncode, out.read(8000).decode(errors="replace"), log.name
