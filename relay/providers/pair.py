"""Sequential access to two independent native conversations."""

import asyncio

from relay.core.model import Receipt, Stop

from .claude import Claude
from .codex import Codex


class Pair:
    """Keep one event loop across synchronous Git/check steps and serialize model turns."""

    def __init__(self, state, folder, timeout, lease_fd, simulator=None):
        self.timeout = timeout
        self.members = {}
        for role in ["executor", "reviewer"]:
            name = state[role]
            adapter = {"codex": Codex, "claude": Claude}[name]
            self.members[name] = adapter(role, state["models"][name], folder)

            self.members[name].lease_fd = lease_fd
            if simulator is not None:
                self.members[name].launch = [*simulator, name]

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

    def invoke(self, name, prompt):
        for m in self.members.values():
            if m.process.returncode is not None:
                raise Stop(f"{m.program} died. Its conversation cannot be assumed to continue.")
        return self.wait(self.members[name].turn(prompt), self.timeout)

    def send(self, name, prompt) -> tuple[str, Receipt]:
        reply, request = self.invoke(name, prompt)
        session = self.members[name]
        return reply, Receipt(
            provider=name, session=session.session, request=request, pid=session.process.pid
        )
