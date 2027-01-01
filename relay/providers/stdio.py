"""One foreground run, two long-lived stdio sessions. Python 3.11+, POSIX."""

import asyncio
import contextlib
import json
import os
import signal

from relay.core.model import Stop


def identity(value, what):
    if not isinstance(value, str) or not value:
        raise Stop(f"Missing {what}.")
    return value


class Session:
    def __init__(self, role, model, folder):
        self.role, self.model, self.folder = role, model, folder
        self.writing = role == "executor"
        self.lease_fd = None
        self.launch = [self.program]
        self.process = None
        self.session = None

    async def start(self):
        with (self.folder / f"{self.program}.stderr").open("ab") as errors:
            self.process = await asyncio.create_subprocess_exec(
                *self.launch,
                *self.flags(),
                pass_fds=(self.lease_fd,) if self.lease_fd is not None else (),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=errors,
                start_new_session=True,
                limit=8 * 1024 * 1024,
            )
        await self.initialize()

    async def read(self):
        data = await self.process.stdout.readline()
        if not data:
            code = await self.process.wait()
            raise Stop(
                f"{self.program} exited with code {code}. See {self.folder}/{self.program}.stderr"
            )
        event = json.loads(data)
        if not isinstance(event, dict):
            raise Stop(f"Invalid event from {self.program}.")
        return event

    async def send(self, data):
        self.process.stdin.write(json.dumps(data, ensure_ascii=False).encode() + b"\n")
        await self.process.stdin.drain()

    async def close(self):
        p = self.process
        if p is None:
            return
        p.stdin.close()
        # Also stop descendants of a CLI whose primary process already exited.
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, sig)
            try:
                await asyncio.wait_for(p.communicate(), 1.5)
            except (TimeoutError, OSError):
                continue
            try:
                os.killpg(p.pid, 0)
            except ProcessLookupError:
                return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(p.wait(), 2)
