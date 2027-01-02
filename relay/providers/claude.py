"""Post peer messages to the receiving Claude Code session's local inbox."""

import json
import os
import socket
import stat
import struct
import sys
from contextlib import contextmanager
from pathlib import Path

from relay import Stop

from .registry import TerminalSession


def is_spare(member: TerminalSession) -> bool:
    # Standby workers have real hooks and inboxes. A resumed chat can keep the
    # same process name, so only trust an explicit flag for this session.
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        info = json.loads((config / "sessions" / f"{member.pid}.json").read_bytes())
    except (OSError, ValueError):
        return False
    return (
        isinstance(info, dict) and info.get("sessionId") == member.native and info.get("spare") is True
    )


def available(path: str | None) -> bool:
    if not path or not os.path.isabs(path):
        return False
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()


def _peer_pid(client: socket.socket) -> int:
    if sys.platform == "darwin":
        # SOL_LOCAL / LOCAL_PEERPID in macOS sys/un.h aren't exposed by Python.
        return client.getsockopt(0, 2)
    if sys.platform == "linux":
        credentials = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        return struct.unpack("iII", credentials)[0]
    raise Stop("Claude inbox delivery requires macOS or Linux.")


@contextmanager
def connect(member: TerminalSession, timeout: float):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        try:
            if not member.inbox:
                raise Stop(f"No Claude inbox for {member.label}.")
            client.connect(member.inbox)
            if _peer_pid(client) != member.pid:
                raise Stop(f"{member.label}'s inbox now belongs to a different process.")
        except (OSError, ValueError):
            raise Stop(f"Cannot connect to {member.label}'s inbox.") from None
        yield client


@contextmanager
def prepare(member: TerminalSession, text: str, timeout: float):
    # Claude owns the peer framing and inbound policy. Never use its child token.
    frame = (
        json.dumps(
            {"type": "user", "message": {"role": "user", "content": text}},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )
    if len(frame) > 1_000_000:
        raise Stop("Reply is too large for Claude's inbox. Send a shorter reply.")
    with connect(member, timeout) as client:
        # Only UserPromptSubmit confirms receipt.
        yield lambda: client.sendall(frame)
