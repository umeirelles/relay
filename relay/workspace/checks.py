"""Run the operator-selected check without a shell. Preserve bounded evidence."""

import contextlib
import os
import signal
import subprocess as sp

from .git import snapshot


def run_child(command, folder, label, timeout, lease_fd):
    """No shell. Kill the process group on cancellation, including any running tests."""
    stdout = folder / f"{label}.log"
    with stdout.open("wb") as out:
        child = sp.Popen(
            command,
            start_new_session=True,
            umask=0o077,
            pass_fds=(lease_fd,),
            stdin=sp.DEVNULL,
            stdout=out,
            stderr=sp.STDOUT,
        )
        try:
            child.communicate(timeout=timeout)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=3)
            except sp.TimeoutExpired:
                pass
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            raise
    return child.returncode, stdout


def check_tail(path):
    with path.open("rb") as src:
        src.seek(max(0, path.stat().st_size - 8000))
        return src.read().decode(errors="replace")


class LocalWorkspace:
    def __init__(self, job, lease):
        self.job, self.lease = job, lease

    def snapshot(self, base):
        return snapshot(self.job.parent, base)

    def check(self, command, number, attempt, timeout):
        code, out = run_child(command, self.job, f"check-{number}-{attempt[:10]}", timeout, self.lease)
        return code, check_tail(out), out.name
