"""Read-only status, timeline and summary rendering."""

import contextlib
import json
import subprocess
import time

from .model import EMPTY, TERMINAL, Stop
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
    if not state.check:
        return "No independent check configured"
    if state.check_result == 0:
        return "Independent check passed"
    if state.outstanding == "check":
        return "Check pending"
    if state.check_result is not None:
        return "Last check failed"
    return "Check required"


def badge(state, active):
    if state.phase == "done":
        return "APPROVED"
    if state.phase == "abandoned":
        return "ABANDONED"
    if state.phase == "blocked":
        return "NEEDS INPUT"
    if state.paused:
        return "PAUSED"
    if not active:
        return "INTERRUPTED"
    return (
        {"execute": "WRITING", "check": "CHECKING", "review": "REVIEWING"}[state.phase]
        if state.pending
        else "PREPARING"
    )


def checkout_state(home, state):
    try:
        return "same" if snapshot(home, state.base)[0] == state.patch else "changed"
    except (Stop, OSError, ValueError, subprocess.TimeoutExpired):
        return "unknown"


def next_step(state, drift=None):
    if drift == "unknown":
        return "Cannot verify the checkout. Check git status and HEAD, then run relay status."
    if drift == "changed":
        if state.outstanding == "execute":
            return (
                "Inspect git status and git diff. To adopt the partial edits, "
                "use relay resume --retry --keep-edits."
            )
        return (
            "Inspect git status and git diff. Undo only unexpected edits, then run relay status. "
            "To end the job and keep the files, use relay abandon."
        )
    if state.phase == "blocked":
        return 'relay resume --answer "your decision"'
    if state.outstanding in ("execute", "check"):
        return "Inspect the working tree before relay resume --retry"
    return "relay resume"


def report(s, active=False, drift=None):
    say(f"RELAY   /   {badge(s, active)}    ·    round {s.round}    ·    {s.phase}")
    say(f"  {s.executor} executes   →   {s.reviewer} reviews")
    say("  " + s.task)
    if s.patch != EMPTY:
        say(f"  Patch {s.patch[:10]}   ·   {check_text(s)}")
    say(f"  Handoffs   {s.handoffs}")
    if s.phase == "blocked":
        say(f"  {s.question}")
    elif s.reason:
        label = "  " if s.phase in TERMINAL else "  Last stop   "
        say(label + s.reason)
    if s.phase == "done" and drift is not None:
        say(
            "  "
            + {
                "same": "Reviewed patch unchanged.",
                "changed": "Checkout changed since approval. The earlier review no longer covers these files.",
                "unknown": "Cannot verify the current checkout against the approved patch.",
            }[drift]
        )
    if s.phase not in TERMINAL and not active:
        say("  Next   " + next_step(s, drift))
    if s.phase == "done":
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
    stream(job.task)
    for msg in messages:
        say("")
        say(f"{msg['sender'].upper()}    /    {msg['signal']}")
        stream(msg["message"])


def level(event):
    if event.get("error") in ("round_limit", "interrupted", "approval_withheld"):
        return "WARNING"
    if event.get("error") or event["kind"] in ("failed", "check_failed"):
        return "ERROR"
    return "WARNING" if event["kind"] in ("blocked", "paused", "abandoned") else "INFO"


def timeline(args, db, job, active):
    events = list(db.timeline(job))
    for event in events:
        event["level"] = level(event)
        action = event.get("action")
        if action in ("execute", "review"):
            event.setdefault("provider", job.executor if action == "execute" else job.reviewer)

    status = badge(job, active)
    measured = round(sum(e.get("run_ms", 0) for e in events), 2)
    if args.json:
        summary = dict(
            job=job.id,
            executor=job.executor,
            reviewer=job.reviewer,
            status=status,
            phase=job.phase,
            rounds=job.round,
            handoffs=job.handoffs,
            measured_ms=measured,
        )
        print(json.dumps({**summary, "events": events}))
        return

    say(f"RELAY    /    {job.id}    ·    {job.executor} executes   →   {job.reviewer} reviews")
    for event in events:
        stamp = time.strftime("%H:%M:%S", time.localtime(event["at"]))
        kind = event["kind"]
        action = event.get("action")
        label = kind.replace("_", " ").capitalize()
        if kind == "dispatch":
            label = {
                "execute": "Executor started",
                "review": "Review started",
                "check": "Check started",
            }.get(action, "Turn started")
        elif kind == "resumed" and action == "review":
            label = "Previous read-only review interrupted"
        elif kind == "handoff" and action:
            label = "Sent to reviewer" if action == "execute" else "Returned to executor"
        elif kind == "checked":
            label = "Check passed"
        if event.get("error") and event["error"] != kind:
            label += f"  ·  {event['error']}"
        if "exit_code" in event:
            label += f"  ·  exit {event['exit_code']}"
        if "duration_ms" in event:
            label += f"  ·  {event['duration_ms']} ms"
        say(
            f"{stamp}  {event['level']:<7}  {event['round']:02d}   {event.get('provider', ''):<7}  {label}"
        )
        for session in event.get("sessions", []):
            say(
                f"                      {session['provider']:<7}  Ready  ·  {session['duration_ms']} ms"
            )
            if args.verbose:
                identifiers(session)
        if args.verbose:
            identifiers(event)
    timing = f"   ·   {measured / 1000:.2f}s measured" if measured else ""
    say(f"{status}    ·    Rounds {job.round}   ·   Handoffs {job.handoffs}{timing}")


def identifiers(event):
    fields = ("rev", "attempt", "pid", "session", "request", "patch")
    details = (f"{k}={str(event[k])[:16]}" for k in fields if event.get(k) is not None)
    say("      " + "  ".join(details))


def read_only(args, home, lock_dir):
    with contextlib.closing(Journal(home, readonly=True)) as db:
        state = db.current()
        if args.action == "chat":
            return transcript(state, db.messages(state))
        active = state.phase not in TERMINAL and busy(lock_dir)
        if args.action == "log":
            return timeline(args, db, state, active)

        if args.watch and active:
            after = -1
            while True:
                if state.rev != after:
                    for event in db.events(state, after=after):
                        stream(event["note"])
                    after = state.rev
                if not active:
                    break
                time.sleep(0.35)
                fresh = db.current()
                if fresh.id != state.id:
                    return
                state = fresh
                active = state.phase not in TERMINAL and busy(lock_dir)

    drift = None if active or state.phase == "abandoned" else checkout_state(home, state)
    if not args.json:
        return report(state, active, drift)
    fields = (
        "id executor reviewer task phase round rev patch handoffs reason question created updated"
    ).split()
    value = {k: getattr(state, k) for k in fields}
    value.update(
        status=badge(state, active),
        active=active,
        checkout=drift,
        next_step=next_step(state, drift) if not active and state.phase not in TERMINAL else None,
        check=check_text(state),
        outstanding=state.outstanding,
    )
    print(json.dumps(value))
