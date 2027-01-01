"""Choose a pair, confirm the checkout and prepare one linked task."""

import os
import time
from pathlib import Path

from .model import PEER, Job, Stop
from .providers.linked import LinkedPair
from .providers.registry import Selection, SessionRegistry, TerminalSession
from .terminal import say, stream
from .workspace import checkout, git, snapshot


def show_sessions(sessions: dict[str, TerminalSession]):
    if not sessions:
        raise Stop(
            "No sessions. Start both CLIs here or reopen saved chats with claude --resume and codex resume."
        )
    say(f"Relay · {os.getcwd()}")
    say("  ID      Agent      Started    State")
    for member in sessions.values():
        started = time.strftime("%H:%M:%S", time.localtime(member.started))
        say(f"  {member.label:<7} {member.provider:<10} {started}   {member.state}")


def choose(sessions: dict[str, TerminalSession], labels, reviewer: str) -> Selection:
    if labels and len(labels) != 2:
        raise Stop("Choose exactly two IDs, one Claude and one Codex.")
    if not labels:
        show_sessions(sessions)
        labels = []
        try:
            for provider, role in [(PEER[reviewer], "implementer"), (reviewer, "reviewer")]:
                options = [
                    s.label for s in sessions.values() if s.provider == provider and s.state == "idle"
                ]
                if not options:
                    raise Stop(f"No idle {provider} session. Wait for it to finish or launch one.")
                label = (
                    options[0]
                    if len(options) == 1
                    else input(f"{provider} {role} ID ({', '.join(options)}) > ").strip().upper()
                )
                if label not in options:
                    raise Stop("Choose an available session from the list.")
                labels.append(label)
            say(f"{labels[0]} implements · {labels[1]} reviews")
            if input("Connect these two? [y/N] ").strip().lower() not in ("y", "yes"):
                raise Stop("Connection cancelled.")
        except EOFError:
            raise Stop("No selection. Pass two session IDs or run interactively.") from None

    try:
        first, second = (sessions[label.upper()] for label in labels)
    except KeyError:
        raise Stop("Unknown or closed session. Check relay sessions in this checkout.") from None
    return Selection(second, first) if first.provider == reviewer else Selection(first, second)


def prepare_link(
    registry: SessionRegistry,
    home: Path,
    *,
    labels: list[str],
    reviewer: str,
    check: tuple[str, ...] | None,
    timeout: float,
    message: str | None,
) -> tuple[Job, LinkedPair]:
    """An explicit CLI message reserves the first turn for the reviewer."""
    if message is not None and not message.strip():
        raise Stop("Provide a non-empty --message or omit it to start in either terminal.")
    selection = choose(registry.sessions(), labels, reviewer)
    base, _, _ = checkout()
    key, patch = snapshot(home, base)
    if patch:
        stream(git("status", "--short", "--untracked-files=all").decode(errors="replace").rstrip())
        try:
            answer = input(
                "Include all these edits in the task and share their diff with both agents? [y/N] "
            )
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            raise Stop("Link cancelled. Existing edits left untouched.")
    pair = LinkedPair(registry, selection, timeout, native_prompt=message is None)
    registry.attach(selection, native_prompt=pair.native_prompt)
    say(f"Linked · {selection.writer.label} implements · {selection.reviewer.label} reviews")
    if message is None:
        say("Start or continue a task in either terminal. Ctrl+C here disconnects both sessions.")
        initiator, task = registry.first_prompt(timeout)
    else:
        initiator, task = selection.reviewer, message
    if snapshot(home, base)[0] != key:
        raise Stop("Checkout changed before the task started.")
    job = Job.start(
        task=task,
        base=base,
        executor=selection.writer.provider,
        initiator=initiator.provider,
        check=check,
        patch=key,
    )
    return job, pair
