"""One foreground run, two long-lived stdio sessions. Python 3.11+, POSIX."""

import asyncio
import contextlib
import json
import logging
import os
import signal

from relay.model import Receipt, Stop, reference

log = logging.getLogger(__name__)


def identity(value, what):
    if not isinstance(value, str) or not value:
        raise Stop(f"Missing {what}.")
    return value


class Session:
    def __init__(self, role, model, folder, lease_fd, simulator):
        self.model, self.lease_fd = model, lease_fd
        self.writing = role == "executor"
        self.launch = [*(simulator or ()), self.program]
        self.errors = folder / f"{self.program}.stderr"
        self._process = None
        self._session = None
        self._request = None

    def diagnostics(self):
        """A failed turn has no accepted receipt. Keep its identifiers separate."""
        return dict(
            provider=self.program,
            pid=self._process.pid if self._process else None,
            session=reference(self._session),
            request=reference(self._request),
        )

    def is_alive(self):
        return self._process is not None and self._process.returncode is None

    async def turn(self, prompt) -> tuple[str, Receipt]:
        self._request = None
        reply, request = await self._turn(prompt)
        return reply, Receipt(
            provider=self.program, session=self._session, request=request, pid=self._process.pid
        )

    async def start(self):
        with self.errors.open("ab") as errors:
            self._process = await asyncio.create_subprocess_exec(
                *self.launch,
                *self.flags(),
                # Keep the checkout locked if Relay exits while this CLI is still editing.
                pass_fds=(self.lease_fd,),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=errors,
                start_new_session=True,
                limit=8 * 1024 * 1024,
            )
        log.debug("%s started pid=%s", self.program, self._process.pid)
        await self.initialize()
        log.debug("%s ready session=%s", self.program, reference(self._session))

    async def read(self):
        data = await self._process.stdout.readline()
        if not data:
            code = await self._process.wait()
            raise Stop(
                f"{self.program} exited with code {code}. See {self.errors}",
                category="provider_exit",
                exit_code=code,
            )
        event = json.loads(data)
        if not isinstance(event, dict):
            raise Stop(f"Invalid event from {self.program}.")
        return event

    async def send(self, data):
        self._process.stdin.write(json.dumps(data, ensure_ascii=False).encode() + b"\n")
        await self._process.stdin.drain()

    async def close(self):
        p = self._process
        if p is None:
            return
        log.debug("%s closing pid=%s", self.program, p.pid)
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
                break
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(p.wait(), 2)
        log.debug("%s cleanup pid=%s exit=%s", self.program, p.pid, p.returncode)
