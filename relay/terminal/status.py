"""Read-only status, timeline and summary rendering."""

import contextlib
import json
import subprocess
import time

from relay.core.model import EMPTY, TERMINAL, Stop
from relay.storage.journal import Journal
from relay.workspace.git import locked, snapshot

from .screen import badge, check_text, next_step, say, stream


def report(s, active=False, drift=None):
    say(f"RELAY   /   {badge(s, active)}    ·    round {s['round']}    ·    {s['phase']}")
    say(f"  {s['executor']} executes   →   {s['reviewer']} reviews")
    say("  " + s["task"])
    if s["patch"] != EMPTY:
        say(f"  Patch {s['patch'][:10]}   ·   {check_text(s)}")
    say(f"  Handoffs   {s['handoffs']}")
    if s["phase"] == "blocked":
        say("  " + s["question"])
    elif s["reason"]:
        say("  " + s["reason"])
    if drift is not None:
        say(
            "  "
            + {
                "same": "Reviewed patch unchanged.",
                "changed": "Checkout changed since approval. The earlier review no longer covers these files.",
                "unknown": "Cannot verify the current checkout against the approved patch.",
            }[drift]
        )
    if s["phase"] not in TERMINAL and not active:
        say("  Next   " + next_step(s))
    if s["phase"] == "done":
        say("  Stopped. Changes remain uncommitted.")
    say("")


def busy(lock_dir):
    if not (lock_dir / "lock").is_file():
        return False
    try:
        with locked(lock_dir):
            return False
    except Stop:
        return True


def read_only(args, home, lock_dir):
    with contextlib.closing(Journal(home, readonly=True)) as db:
        state = db.current()
        if args.action == "chat":
            say("USER    /    TASK")
            for line in state["task"].splitlines():
                say("  " + line)
            for message in db.messages(state):
                say("")
                say(f"{message['sender'].upper()}    /    {message['signal']}")
                for line in message["message"].splitlines():
                    say("  " + line)
            return
        if args.action == "log":
            say(f"RELAY    /    {state['id']}    ·    {state['task']}")
            for e in db.events(state):
                say(
                    f"{time.strftime('%H:%M:%S', time.localtime(e['at']))}   {e['round']:02d}   {e['note']}"
                )
            return
        active = state["phase"] not in TERMINAL and busy(lock_dir)
        if args.watch and active:
            after = -1
            while True:
                if state["rev"] != after:
                    for event in db.events(state, after=after):
                        stream(event["note"])
                    after = state["rev"]
                if not active:
                    break
                time.sleep(0.35)
                fresh = db.current()
                if fresh["id"] != state["id"]:
                    return
                state = fresh
                active = state["phase"] not in TERMINAL and busy(lock_dir)
        drift = None
        if state["phase"] == "done":
            try:
                drift = "same" if snapshot(home, state["base"])[0] == state["patch"] else "changed"
            except (Stop, OSError, ValueError, subprocess.TimeoutExpired):
                drift = "unknown"
        if args.json:
            value = {
                k: state.get(k)
                for k in (
                    "id",
                    "executor",
                    "reviewer",
                    "task",
                    "phase",
                    "round",
                    "rev",
                    "patch",
                    "handoffs",
                    "reason",
                    "question",
                    "created",
                    "updated",
                )
            }
            value.update(
                status=badge(state, active),
                active=active,
                checkout=drift,
                check=check_text(state),
                outstanding=(state["pending"] or {}).get("action"),
            )
            print(json.dumps(value, ensure_ascii=True))
        else:
            report(state, active, drift)
