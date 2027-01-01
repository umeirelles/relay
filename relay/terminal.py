"""Read-only status, timeline and summary rendering."""

import contextlib
import json
import subprocess
import time

from .model import EMPTY, TERMINAL, Stop, check_passed
from .storage import Journal
from .workspace import locked, snapshot


def clean(value):
    line = str(value).replace("\n", " ").replace("\t", " ")
    return "".join(x for x in line if x.isprintable())


def say(message):
    print(clean(message), flush=True)


def stream(message):
    for line in message.split("\n"):
        say(line)


def check_text(state):
    if not state.get("check"):
        return "No independent check configured"
    ev = state.get("evidence")
    if check_passed(state):
        return "Independent check passed"
    if (state.get("pending") or {}).get("action") == "check":
        return "Check pending"
    if ev and ev.get("exit_code") and ev["patch"] == state["patch"]:
        return "Last check failed"
    return "Check required"


def badge(state, active):
    if state["phase"] == "done":
        return "APPROVED"
    if state["phase"] == "abandoned":
        return "ABANDONED"
    if state["phase"] == "blocked":
        return "NEEDS INPUT"
    if state.get("paused"):
        return "PAUSED"
    if not active:
        return "INTERRUPTED"
    return (
        {"execute": "WRITING", "check": "CHECKING", "review": "REVIEWING"}[state["phase"]]
        if state.get("pending")
        else "PREPARING"
    )


def next_step(state):
    p = state.get("pending")
    if state["phase"] == "blocked":
        return 'relay resume --answer "your decision"'
    if p and p["action"] in ("execute", "check"):
        return "Inspect the working tree before relay resume --retry"
    return "relay resume"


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


def transcript(job, messages):
    say("USER    /    TASK")
    stream(job["task"])
    for msg in messages:
        say("")
        say(f"{msg['sender'].upper()}    /    {msg['signal']}")
        stream(msg["message"])


def read_only(args, home, lock_dir):
    with contextlib.closing(Journal(home, readonly=True)) as db:
        state = db.current()
        if args.action == "chat":
            return transcript(state, db.messages(state))
        if args.action == "log":
            say(f"RELAY    /    {state['id']}    ·    {state['task']}")
            for event in db.events(state):
                stamp = time.strftime("%H:%M:%S", time.localtime(event["at"]))
                say(f"{stamp}   {event['round']:02d}   {event['note'].strip()}")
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
    if not args.json:
        return report(state, active, drift)
    fields = (
        "id executor reviewer task phase round rev patch handoffs reason question created updated"
    ).split()
    value = {k: state.get(k) for k in fields}
    value.update(
        status=badge(state, active),
        active=active,
        checkout=drift,
        check=check_text(state),
        outstanding=(state["pending"] or {}).get("action"),
    )
    print(json.dumps(value))
