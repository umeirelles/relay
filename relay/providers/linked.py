"""Forward final replies between two existing sessions using native CLI hooks."""

import asyncio
import select
import sys

from relay import Stop

from .codex import queue_message
from .herdr import Herdr
from .registry import PAUSE_WORD, Selection, SessionRegistry, TerminalSession


class LinkedPair:
    def __init__(self, registry: SessionRegistry, selection: Selection, timeout: float | None):
        self.registry = registry
        self.selection = selection
        self.timeout = timeout
        self.herdr = Herdr()

    def run(self, message: str | None, rounds: int | None, emit):
        writer, reviewer = self.selection.members
        for member in self.selection.members:
            self.herdr.pane(member, self.registry.sessions())
        self.registry.attach(self.selection, native_prompt=message is None)
        emit(
            f"Linked · {reviewer.label} {reviewer.provider} (reviewer) ↔ "
            f"{writer.label} {writer.provider} (implementer) · s + Enter to send now · "
            "Enter to pause · Ctrl+C to disconnect"
        )
        if message is None:
            emit("Type in either terminal to start.")
        else:
            self._send(reviewer, message)
            emit(f"Opening message → {reviewer.label}")

        handoffs = 0
        pause = False

        def on_wait(phase, new_guidance, issue):
            nonlocal pause, handoffs
            if issue:
                pause = False
                emit(f"Paused · {issue} · Still linked. Type in either chat when idle to resume.")
            if new_guidance:
                emit(
                    f"Private · {reviewer.label} · s + Enter to send the latest reply to {writer.label}."
                )
            if not sys.stdin.isatty() or not select.select([sys.stdin], [], [], 0)[0]:
                return
            key = sys.stdin.readline().strip()
            if key in ("", PAUSE_WORD) and phase == "held":
                self.registry.discard_held()
                emit("Paused · Unsent reply discarded.")
            elif key in ("", PAUSE_WORD) and phase not in ("waiting", "paused"):
                pause = True
                emit("Pausing · The current reply will stay in its own terminal.")
            elif key.lower() == "s":
                if pause or (rounds is not None and handoffs >= rounds * 2):
                    emit("Forwarding paused or limited. No message sent.")
                    return
                if phase == "held":
                    self.registry.retry_held()
                elif self._send_now(emit):
                    handoffs += 1
                    emit(f"{reviewer.label} → {writer.label} · Submitted to the active session.")

        while True:
            sender, reply = self.registry.reply(self.timeout, on_wait)
            if pause or reply is None:
                if self.registry.pause(sender, reply):
                    pause = False
                    emit(f"Paused · No handoff from {sender.label} · Type in either agent to resume.")
                continue
            if rounds is not None and handoffs >= rounds * 2:
                emit(f"Round limit reached. Disconnected. The last reply stayed in {sender.label}.")
                return
            recipient = self.selection.peer(sender)
            if self._send(recipient, reply, emit):
                handoffs += 1
                emit(f"{sender.label} → {recipient.label}")

    def _send_now(self, emit) -> bool:
        writer = self.selection.writer
        guidance = self.registry.latest_guidance()
        if not guidance:
            emit("No private reviewer reply to send.")
            return False
        # Refuse a blocked pane or draft without consuming the queue.
        try:
            pane = self.herdr.pane(writer, self.registry.sessions(), now=True)
            if writer.provider == "claude":
                self.herdr.check_claude(pane, guidance)
        except Stop:
            emit("Cannot safely send now. Check the implementer pane. Reply stays private.")
            return False
        if not self.registry.dispatch(writer, guidance, now=True):
            emit("Turn changed. No private reply sent.")
            return False
        return self._deliver(writer, pane, guidance, emit)

    def _send(self, member: TerminalSession, message: str, emit=None) -> bool:
        try:
            pane = self.herdr.pane(member, self.registry.sessions(), handoff=True)
            if member.provider == "claude":
                self.herdr.check_claude(pane, message)
        except Stop as exc:
            if emit is None:
                raise
            self.registry.delivery_failed(member, message, submitted=False)
            emit(f"Paused · {exc} · Still linked. s + Enter to retry, Enter to discard.")
            return False
        if not self.registry.dispatch(member, message):
            return False
        return self._deliver(member, pane, message, emit)

    def _deliver(self, member: TerminalSession, pane: str, message: str, emit):
        try:
            if member.provider == "codex":
                asyncio.run(queue_message(member.native, message, min(self.timeout or 15, 15)))
            else:
                self.herdr.prompt_claude(pane, message)
        except (Stop, OSError, ValueError) as exc:
            if emit is None:
                raise
            self.registry.delivery_failed(member, message, submitted=True)
            emit(str(exc) if isinstance(exc, Stop) else "Could not confirm delivery. Check the pane.")
            return False
        return True
