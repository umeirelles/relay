"""Pick a reviewer and an implementer from live sessions in this checkout."""

import os
import select
import shutil
import sys
import termios
import time
import tty
from pathlib import Path

from . import Stop
from .providers.delivery import Delivery
from .providers.registry import Selection, SessionRegistry, TerminalSession


def choose(sessions: dict[str, TerminalSession], labels: list[str]) -> Selection:
    if len(labels) != 2:
        raise Stop("Choose the reviewer first, then the implementer.")
    try:
        reviewer, writer = (sessions[label.upper()] for label in labels)
    except KeyError:
        raise Stop("Unknown or closed session. Run relay to see available chats.") from None
    return Selection(writer=writer, reviewer=reviewer)


class Picker:
    def __init__(self, reviewer: str | None):
        self.reviewer = reviewer
        self.selected: list[TerminalSession] = []
        self.focus: str | None = None

    def refresh(self, sessions, states):
        # Never carry a selection across a restart, even if the label was reused.
        ready = {label: sessions[label] for label, state in states.items() if state == "ready"}
        for i, member in enumerate(self.selected):
            if ready.get(member.label) != member:
                del self.selected[i:]
                break
        # Keep working chats reachable with the arrows. Only idle chats can be selected.
        self.rows = [
            label
            for label, state in states.items()
            if state in ("ready", "working")
            and sessions[label] not in self.selected
            and (
                self.selected
                or not self.reviewer
                or self.reviewer in (label.lower(), sessions[label].provider)
            )
        ]
        self.options = {k: ready[k] for k in self.rows if k in ready}
        if self.focus not in self.rows:
            self.focus = next(iter(self.options), next(iter(self.rows), None))

    def press(self, key):
        if key == "back":
            if self.selected:
                self.focus = self.selected.pop().label
        elif len(self.selected) == 2:
            if key == "y":
                reviewer, writer = self.selected
                return Selection(writer=writer, reviewer=reviewer)
        elif self.focus:
            if key == "enter" and self.focus in self.options:
                self.selected.append(self.options[self.focus])
                self.focus = None
            elif key in ("up", "down"):
                labels = self.rows
                index = labels.index(self.focus) + (1 if key == "down" else -1)
                self.focus = labels[index % len(labels)]
        return None

    def render(self, sessions, states):
        step = len(self.selected)
        title = ("1/2  Choose reviewer", "2/2  Choose implementer", "Connect these sessions?")[step]
        if not step and self.reviewer:
            title += f"  ({self.reviewer})"
        folder = "".join(c for c in Path.cwd().name if c.isprintable())
        width, height = shutil.get_terminal_size()
        rows = [f"Relay  ·  {folder}", "", title]
        if step:
            rows.append(f"Reviewer     {self.selected[0].label}  {self.selected[0].provider}")
        if step == 2:
            rows.append(f"Implementer  {self.selected[1].label}  {self.selected[1].provider}")
            rows.extend(["", "y Connect    ← Back    q Cancel"])
        else:
            if "no inbox" in states.values():
                rows.append("Check Claude’s peer address in /status. Resume the chat if needed.")
            elif any(
                state == "ambiguous" and sessions[k].provider == "claude" for k, state in states.items()
            ):
                rows.append("Claude chats share an inbox. Resume the intended chat separately.")
            elif "ambiguous" in states.values():
                rows.append("Run separate Codex chats with --no-daemon.")
            elif len(states) < 2:
                rows.append(
                    "Waiting for a second chat."
                    if states
                    else "Waiting for hooks. Open two chats here."
                )
                rows.append("Already running? Check /hooks. Resume missing chats at the project root.")
                rows.append("Claude   claude --resume")
                rows.append("Codex    codex resume · Review /hooks, then send a prompt if needed.")
            elif not self.rows:
                rows.append("Waiting for an eligible session…")
            if states:
                rows.extend(["", "    ID    Agent     Joined    State"])
            labels = list(states)
            count = max(1, height - len(rows) - 3)
            start = max(0, labels.index(self.focus) - count + 1) if self.focus else 0
            for label in labels[start : start + count]:
                m = sessions[label]
                joined = time.strftime("%H:%M:%S", time.localtime(m.started))
                state = "reviewer" if m in self.selected else states[label]
                if state == "ready" and label not in self.options:
                    state = "filtered"
                mark = "›" if self.focus == label else " "
                rows.append(f"  {mark} {label:<5} {m.provider:<9} {joined}  {state}")
            select_hint = "Enter Select"
            if self.focus and self.focus not in self.options:
                select_hint = f"{self.focus} is working · Enter when ready"
            rows.extend(["", f"↑↓ Move   {select_hint}   ← Back   q Cancel"])
        for i, row in enumerate(rows):
            text = row[: width - 1]
            rows[i] = f"\033[7m{text}\033[0m" if row.startswith("  ›") else text
        return "\n".join(rows)


def _key(fd):
    if not select.select([fd], [], [], 0.6)[0]:
        return ""
    c = os.read(fd, 1).lower()
    if c == b"\x1b":
        if not select.select([fd], [], [], 0.08)[0]:
            return "q"
        if os.read(fd, 1) in (b"[", b"O") and select.select([fd], [], [], 0.08)[0]:
            return {b"A": "up", b"B": "down", b"D": "back"}.get(os.read(fd, 1), "")
    return {b"\r": "enter", b"\n": "enter", b"\x7f": "back", b"\x04": "q", b"": "q"}.get(
        c, c.decode("ascii", "ignore")
    )


def pick(registry: SessionRegistry, reviewer: str | None) -> Selection | None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Stop("Use a terminal for the picker or pass REVIEWER IMPLEMENTER IDs.")
    menu = Picker(reviewer)
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    last = None
    try:
        tty.setcbreak(fd)
        print("\033[?1049h\033[?25l", end="", flush=True)
        while True:
            sessions = registry.sessions()
            states = Delivery.states(sessions)
            menu.refresh(sessions, states)
            view = menu.render(sessions, states)
            if view != last:
                print("\033[H\033[2J" + view, end="", flush=True)
                last = view
            key = _key(fd)
            if key == "q":
                return None
            if pair := menu.press(key):
                return pair
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)
        print("\033[?25h\033[?1049l", end="", flush=True)
