"""Sequential access to two independent native conversations."""

import asyncio

from relay.model import Receipt, Stop

from .claude import Claude
from .codex import Codex

ADAPTERS = {"codex": Codex, "claude": Claude}


class Pair:
    """Keep one event loop across synchronous Git/check steps and serialize model turns."""

    def __init__(self, state, folder, timeout, lease_fd, simulator=None):
        self.timeout = timeout
        self.members = {}
        for role in ("executor", "reviewer"):
            name = state[role]
            self.members[name] = ADAPTERS[name](
                role, state["models"][name], folder, lease_fd, simulator
            )

    async def setup(self):
        for member in self.members.values():
            await member.start()

    async def shutdown(self):
        await asyncio.gather(*(m.close() for m in self.members.values()))

    def wait(self, future, timeout):
        try:
            return self.runner.run(asyncio.wait_for(future, timeout))
        except TimeoutError as exc:
            raise Stop("Provider timed out. No handoff.") from exc
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            raise Stop(f"Invalid or broken CLI stream ({type(exc).__name__}). No handoff.") from exc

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

    def send(self, name, prompt) -> tuple[str, Receipt]:
        for member in self.members.values():
            if member.process.returncode is not None:
                raise Stop(f"{member.program} died. Its conversation cannot be assumed to continue.")
        session = self.members[name]
        reply, request = self.wait(session.turn(prompt), self.timeout)
        return reply, Receipt(
            provider=name, session=session.session, request=request, pid=session.process.pid
        )
