"""Check the live hook registration and prepare one native delivery."""

import asyncio
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace

from relay import Stop

from . import claude
from .codex import queue_message
from .registry import SessionRegistry, TerminalSession


class Delivery:
    def __init__(self, registry: SessionRegistry, timeout: float | None = None):
        self.registry = registry
        self.timeout = min(timeout or 15, 15)

    @staticmethod
    def states(sessions: dict[str, TerminalSession]) -> dict[str, str]:
        addresses = {
            label: (m.provider, m.inbox if m.provider == "claude" else m.pid)
            for label, m in sessions.items()
            if m.provider != "claude" or not claude.is_spare(m)
        }
        counts = Counter(addresses.values())
        states = {}
        for label in addresses:
            member = sessions[label]
            if member.provider == "claude" and not claude.available(member.inbox):
                states[label] = "no inbox"
            elif counts[addresses[label]] > 1:
                states[label] = "ambiguous"
            else:
                states[label] = "ready" if member.state == "idle" else member.state
        return states

    def verify(self, member: TerminalSession):
        """Check both endpoints before sending even the opening message."""
        self._check(member)
        if member.provider == "claude":
            with claude.connect(member, self.timeout):
                pass

    def _check(self, member: TerminalSession):
        sessions = self.registry.sessions()
        current = sessions.get(member.label)
        if not current or current != replace(member, state=current.state):
            raise Stop(f"{member.label} changed. No message sent.")
        state = self.states(sessions).get(member.label)
        if state is None:
            raise Stop(f"{member.label} is a Claude standby worker. Choose a chat.")
        if state == "no inbox":
            raise Stop(f"No Claude inbox for {member.label}. Check /status and resume the chat.")
        if state == "ambiguous":
            if member.provider == "codex":
                raise Stop("Ambiguous Codex sessions. Run codex --no-daemon in separate terminals.")
            raise Stop(f"Multiple Claude chats share {member.label}'s inbox. Resume the intended chat.")

    @contextmanager
    def prepare(self, member: TerminalSession, message: str):
        self._check(member)
        if member.provider == "codex":
            yield lambda: asyncio.run(queue_message(member.native, message, self.timeout))
        else:
            with claude.prepare(member, message, self.timeout) as send:
                yield send
