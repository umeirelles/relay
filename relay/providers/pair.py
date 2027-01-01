"""Sequential access to two independent native conversations."""

import asyncio
import time

from relay.model import Job, Receipt, Stop, elapsed_ms

from .claude import Claude
from .codex import Codex
from .session import Session

ADAPTERS = {"codex": Codex, "claude": Claude}


class Pair:
    """Keep one event loop across synchronous Git/check steps and serialize model turns."""

    native_prompt = False

    def __init__(self, job: Job, folder, timeout, lease_fd, simulator=None):
        self.timeout = timeout
        self.members: dict[str, Session] = {}
        self.sessions: list[dict] = []
        self._active: Session | None = None
        for role, name in (("executor", job.executor), ("reviewer", job.reviewer)):
            self.members[name] = ADAPTERS[name](
                role, getattr(job.models, name), folder, lease_fd, simulator
            )

    async def setup(self):
        for member in self.members.values():
            self._active = member
            start = time.monotonic()
            await member.start()
            self.sessions.append(dict(member.diagnostics(), duration_ms=elapsed_ms(start)))
        self._active = None

    async def shutdown(self):
        await asyncio.gather(*(m.close() for m in self.members.values()))

    def wait(self, future, timeout):
        try:
            return self.runner.run(asyncio.wait_for(future, timeout))
        except Stop as exc:
            if not exc.category:
                exc.category = (
                    "provider_startup"
                    if len(self.sessions) < len(self.members)
                    else "provider_protocol"
                )
            raise
        except TimeoutError as exc:
            raise Stop("Provider timed out. No handoff.", category="provider_timeout") from exc
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            raise Stop(
                f"Invalid or broken CLI stream ({type(exc).__name__}). No handoff.",
                category="provider_protocol",
            ) from exc

    def __enter__(self):
        self.runner = asyncio.Runner()
        try:
            self.wait(self.setup(), min(self.timeout, 60))
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        try:
            self.runner.run(self.shutdown())
        finally:
            self.runner.close()

    def failure_details(self, action):
        if not self._active:
            return {}
        if len(self.sessions) < len(self.members):
            return dict(self._active.diagnostics(), action="startup", sessions=self.sessions)
        return self._active.diagnostics() if action in ("execute", "review") else {}

    def send(self, name, prompt) -> tuple[str, Receipt]:
        for member in self.members.values():
            if not member.is_alive():
                self._active = member
                raise Stop(
                    f"{member.program} died. Its conversation cannot be assumed to continue.",
                    category="provider_exit",
                )
        self._active = self.members[name]
        return self.wait(self._active.turn(prompt), self.timeout)
