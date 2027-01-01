"""Ordinary final messages pass the turn. Only explicit control lines change that default."""

import re
from enum import StrEnum
from typing import TypedDict

from .model import Stop


class Signal(StrEnum):
    HANDOFF = "HANDOFF"
    APPROVED = "APPROVED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


SIGNALS = frozenset(Signal)


class Reply(TypedDict):
    signal: Signal
    message: str


def parse_reply(role: str, text: str) -> Reply:
    """Read a completed native turn. Prose, quotes and code samples cannot approve a job."""
    if not isinstance(text, str) or role not in ("executor", "reviewer"):
        raise Stop("Invalid agent reply.")
    if not text.strip():
        raise Stop("Empty reply. No handoff.")
    body, _, last = text.rstrip("\r\n ").rpartition("\n")
    if last not in SIGNALS:
        return Reply(signal=Signal.HANDOFF, message=text)
    signal = Signal(last)
    fence = ""
    for line in body.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if match and match[1].startswith(fence) and not line[match.end() :].strip():
                fence = ""
        elif match:
            fence = match[1]
        elif line.strip() in SIGNALS:
            raise Stop("Multiple control lines. No handoff.")
    if fence:
        raise Stop("Signal inside an unfinished code block. No handoff.")
    if signal == Signal.APPROVED and role != "reviewer":
        raise Stop("Only the reviewer may approve.")
    if signal != Signal.APPROVED and not body.strip():
        raise Stop(f"Missing message from {role}. No handoff.")
    return Reply(signal=signal, message=body.rstrip("\r\n"))
