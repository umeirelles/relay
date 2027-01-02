"""Forward final replies between two existing sessions using native CLI hooks."""

import select
import sys

from relay import Stop

from .delivery import Delivery
from .registry import PAUSE_WORD, Selection, SessionRegistry, TerminalSession


class LinkedPair:
    def __init__(self, registry: SessionRegistry, selection: Selection, timeout: float | None):
        self.registry = registry
        self.selection = selection
        self.timeout = timeout
        self.delivery = Delivery(registry, timeout)
        self.awaiting: tuple[TerminalSession, str] | None = None

    def run(self, message: str | None, rounds: int | None, emit):
        writer, reviewer = self.selection.members
        for member in self.selection.members:
            self.delivery.verify(member)
        self.registry.attach(self.selection, native_prompt=message is None)
        emit(
            f"Linked · {reviewer.label} {reviewer.provider} (reviewer) ↔ "
            f"{writer.label} {writer.provider} (implementer) · s + Enter to send now · "
            "Enter to pause forwarding · Ctrl+C to disconnect"
        )
        if message is None:
            emit("Type in either terminal to start.")
        else:
            self._send(reviewer, message, emit, opening=True)

        handoffs = 0
        pause = False
        show_resume = False

        def on_wait(phase, target, new_guidance, issue):
            nonlocal pause, handoffs, show_resume
            if show_resume and phase in ("running", "done"):
                emit(f"Forwarding resumed · Active chat {target}")
                show_resume = False
            if self.awaiting and phase not in ("sent", "steering"):
                member, notice = self.awaiting
                if self.registry.confirmed(member):
                    emit(notice)
                self.awaiting = None
            if issue:
                pause = False
                show_resume = True
                emit(
                    f"Forwarding paused · {issue} · When both chats are idle, type in either to resume."
                )
            if new_guidance:
                emit(
                    f"Private · {reviewer.label} · s + Enter to send the latest reply to {writer.label}."
                )
            if not sys.stdin.isatty() or not select.select([sys.stdin], [], [], 0)[0]:
                return
            key = sys.stdin.readline().strip()
            if key in ("", PAUSE_WORD) and self.awaiting and self.registry.cancel_unconfirmed():
                self.awaiting = None
            elif key in ("", PAUSE_WORD) and phase == "held":
                self.registry.discard_held()
                show_resume = True
                emit("Unsent reply discarded · Type in either chat to resume forwarding.")
            elif key in ("", PAUSE_WORD) and phase not in ("waiting", "paused"):
                pause = True
                emit("Pausing forwarding · The current reply will stay in its own chat.")
            elif key.lower() == "s":
                if pause or (rounds is not None and handoffs >= rounds * 2):
                    emit("Forwarding paused or limited. No message sent.")
                    return
                if phase == "held":
                    self.registry.retry_held()
                elif self._send_now(emit):
                    handoffs += 1

        while True:
            sender, reply = self.registry.reply(self.timeout, on_wait)
            if pause or reply is None:
                if self.registry.pause(sender, reply):
                    pause = False
                    show_resume = True
                    emit(
                        f"Forwarding paused · {sender.label}’s reply stayed local · Type in either chat to resume."
                    )
                continue
            if rounds is not None and handoffs >= rounds * 2:
                emit(f"Round limit reached. Disconnected. The last reply stayed in {sender.label}.")
                return
            recipient = self.selection.peer(sender)
            if self._send(recipient, reply, emit):
                handoffs += 1

    def _send_now(self, emit) -> bool:
        writer = self.selection.writer
        guidance = self.registry.latest_guidance()
        if not guidance:
            emit("No private reviewer reply to send.")
            return False
        return self._send(writer, guidance, emit, now=True)

    def _send(self, member: TerminalSession, message: str, emit, *, now=False, opening=False) -> bool:
        dispatched = False
        try:
            with self.delivery.prepare(member, message) as send:
                dispatched = self.registry.dispatch(member, message, now=now)
                if not dispatched:
                    if now:
                        emit("Turn changed. No private reply sent.")
                    return False
                send()
        except (Stop, OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, Stop) else "Could not confirm delivery."
            if dispatched:
                if not self.registry.cancel_unconfirmed(reason):
                    emit(reason)
            elif opening:
                raise
            elif now:
                emit(f"{reason} Reply stays private.")
            elif self.registry.hold_unsent(member, message):
                emit(f"Reply held · {reason} · s + Enter to retry, Enter to discard.")
            return False

        sender = "Opening message" if opening else self.selection.peer(member).label
        notice = f"{sender} → {member.label}"
        if now:
            notice += " · Submitted to the active session."
        if member.provider == "claude":
            self.awaiting = member, notice
            emit(f"Awaiting receipt from {member.label} · Enter to pause forwarding")
        else:
            emit(notice)
        return True
