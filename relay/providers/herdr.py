"""Check the live chat identity before submitting a prompt to an existing terminal."""

import json
import os
import re
import socket
import time
from collections import Counter, defaultdict
from pathlib import Path

from relay import Stop

from .registry import TerminalSession


class Herdr:
    def __init__(self):
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        self.path = os.environ.get("HERDR_SOCKET_PATH") or str(config / "herdr/herdr.sock")

    def _call(self, method, **params):
        # Use the local socket so replies stay out of command arguments and shell history.
        request = dict(id="relay", method=method, params=params)
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(self.path)
                client.sendall(json.dumps(request, ensure_ascii=False).encode() + b"\n")
                with client.makefile("rb") as reader:
                    response = json.loads(reader.readline())
            if (
                isinstance(response, dict)
                and response.get("id") == "relay"
                and isinstance(response.get("result"), dict)
            ):
                return response["result"]
        except (OSError, ValueError):
            pass
        raise Stop(
            f"Herdr could not complete {method}. Check that Herdr is running and its integrations are enabled."
        )

    def _agents(self):
        by_id = defaultdict(list)
        for agent in self._call("agent.list")["agents"]:
            session = agent.get("agent_session") or {}
            if agent["agent"] in ("claude", "codex"):
                native = session.get("value") if session.get("kind") == "id" else None
                by_id[agent["agent"], native].append(agent)
        return by_id

    @staticmethod
    def _here(agent):
        return agent.get("cwd") and Path(agent["cwd"]).resolve() == Path.cwd()

    def _agent(self, member: TerminalSession, sessions: dict[str, TerminalSession], by_id) -> dict:
        matches = by_id[member.provider, member.native]
        if len(matches) != 1:
            raise Stop(
                f"Cannot identify a unique Herdr pane for {member.label}. Check the integration."
            )
        # The shared Codex server can report another thread on its first pane.
        if member.provider == "codex" and any(
            len(by_id[s.provider, s.native]) != 1
            for s in sessions.values()
            if s.provider == "codex" and s.pid == member.pid
        ):
            raise Stop("Ambiguous Codex sessions. Use codex --no-daemon in separate panes.")
        return matches[0]

    def discover(self, sessions: dict[str, TerminalSession]):
        """Match one Herdr snapshot to the hook registry without reading any chat text."""
        by_id = self._agents()
        states = {}
        registered = {(m.provider, m.native) for m in sessions.values()}
        missing = Counter(
            key[0]
            for key, panes in by_id.items()
            if key not in registered
            for pane in panes
            if self._here(pane)
        )
        for label, member in sessions.items():
            if not any(self._here(pane) for pane in by_id[member.provider, member.native]):
                continue
            try:
                agent = self._agent(member, sessions, by_id)
            except Stop:
                states[label] = "ambiguous"
                continue
            status = agent.get("agent_status")
            if member.state != "idle":
                states[label] = member.state
            elif status in ("done", "idle"):
                states[label] = "ready"
            else:
                states[label] = "working" if status == "working" else "blocked"
        return states, missing

    def pane(
        self, member: TerminalSession, sessions: dict[str, TerminalSession], *, handoff=False, now=False
    ) -> str:
        # A native Stop can precede Herdr's idle update. Recheck the same
        # chat and checkout before sending, never retry the submission itself.
        deadline = time.monotonic() + 3
        while True:
            agent = self._agent(member, sessions, self._agents())
            if not self._here(agent):
                break
            status = agent.get("agent_status")
            if status in ("done", "idle") or (now and status == "working"):
                return agent["pane_id"]
            if not handoff or status != "working" or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        raise Stop(f"{member.label} is not ready in this checkout.")

    def check_claude(self, pane: str, message: str):
        # Terminal clients can interpret pasted text as a command or keystrokes.
        if message.lstrip().startswith(("/", "!")) or any(
            (ord(c) < 32 and c not in "\n\t") or 127 <= ord(c) <= 159
            for c in message.replace("\r\n", "\n")
        ):
            raise Stop("Possible terminal command or control character. No prompt sent.")
        # Idle includes a partially typed draft. Never press Enter on top of it.
        screen = self._call("agent.read", target=pane, source="visible", lines=8, format="ansi")[
            "read"
        ]["text"]
        # Claude renders placeholder suggestions in faint text. Preserve any typed prefix.
        screen = re.sub(r"\x1b\[2m[^\x1b\r\n]*\x1b\[0m", "", screen)
        lines = re.sub(r"\x1b\[[\d;]*m", "", screen).splitlines()
        prompt = next((i for i in reversed(range(len(lines))) if lines[i].startswith("❯")), None)
        if (
            prompt is None
            or lines[prompt].strip() != "❯"
            or prompt + 1 >= len(lines)
            or not lines[prompt + 1].startswith("──")
        ):
            raise Stop("Cannot confirm an empty Claude prompt. Check for a draft or dialog.")

    def prompt_claude(self, pane: str, message: str):
        self.check_claude(pane, message)
        result = self._call("agent.prompt", target=pane, text=message)
        if result.get("type") != "agent_prompted":
            raise Stop("Herdr did not confirm submission. Check the pane before reconnecting.")
