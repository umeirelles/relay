"""CLI entry point and dependency assembly."""

import contextlib
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

from relay.core.model import EMPTY, PEER, TERMINAL, RunOptions, Stop
from relay.core.workflow import Coordinator
from relay.providers.doctor import doctor
from relay.providers.pair import Pair
from relay.storage.journal import Journal
from relay.workspace.checks import LocalWorkspace
from relay.workspace.git import git, locked, starting_point

from .arguments import parse
from .screen import say, stream
from .status import read_only, report


def prepare_job(args):
    task = (sys.stdin.read() if args.task == "-" else args.task).strip()
    if not task:
        raise Stop("Provide one non-empty task.")
    check = shlex.split(args.check) if args.check is not None else None
    if check is not None and (not check or not shutil.which(check[0])):
        raise Stop("Check command not found. Give a program and its arguments.")
    job_id = uuid.uuid4().hex[:20]
    state = dict(
        id=job_id,
        task=task,
        executor=args.action,
        reviewer=PEER[args.action],
        models=dict(codex=args.codex_model, claude=args.claude_model),
        base=starting_point(),
        patch=EMPTY,
        check=check,
        round=0,
        phase="execute",
        reason="",
        handoffs=0,
    )
    return state


def dispatch(args, simulator=None):
    os.chdir(args.repo)
    os.chdir(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
    gitdir = Path(os.fsdecode(git("rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    lock_dir, home = gitdir / "relay", gitdir / "relay-05"
    if args.action in ("status", "log", "chat"):
        return read_only(args, home, lock_dir)
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    with locked(lock_dir) as fd:
        home.mkdir(mode=0o700, exist_ok=True)
        with contextlib.closing(Journal(home)) as db:
            state = db.current(required=args.action not in PEER)
            if args.action == "abandon":
                if state["phase"] in TERMINAL:
                    raise Stop("This task has already ended.")
                db.change(
                    state,
                    "abandoned",
                    "Files retained",
                    finish=(state["pending"] or {}).get("id"),
                    phase="abandoned",
                    reason="Stopped by user. Files retained.",
                    paused=False,
                )
                report(state)
                return
            if args.action in PEER and state and state["phase"] not in TERMINAL:
                raise Stop("Unfinished job. Inspect relay status, then resume or abandon.")
            if args.action == "resume" and state["phase"] in TERMINAL:
                raise Stop("Job already ended. There is nothing to resume.")
            new = args.action in PEER
            if new:
                state = prepare_job(args)
            demo = simulator is not None
            if not demo and not doctor(say, diagnostics=False):
                raise Stop("Check both CLI logins. No new turn dispatched.")
            job = home / state["id"]
            if new:
                job.mkdir(mode=0o700)
                state = db.create(state)
            options = RunOptions(
                args.action, args.timeout, args.rounds, args.answer, args.retry, args.keep_edits
            )
            pair = Pair(state, job, args.timeout, fd, simulator)
            coordinator = Coordinator(db, state, options, LocalWorkspace(job, fd), stream)
            say("Task   " + state["task"])
            if not demo:
                say(f"Run    {job}")
            try:
                coordinator.run(pair)
            finally:
                current = db.current()
                if current["phase"] == "done":
                    say(
                        "\nAPPROVED    ·    Stopped. Changes remain uncommitted."
                        if not demo
                        else "\nAPPROVED    ·    Simulation finished. No provider calls."
                    )
                else:
                    report(current)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "_simulate":
        from relay.demo.simulator import simulate

        simulate(*sys.argv[2:4], sys.argv[4:])
        return 0
    args = parse()
    if args.action == "doctor":
        return 0 if doctor(say) else 1
    if args.action == "demo":
        from relay.demo.run import demo

        demo(args, dispatch, say)
    else:
        if any(
            k in os.environ for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
        ):
            raise Stop("Use a normal checkout without Git directory overrides.")
        dispatch(args)
    return 0


def cli():
    os.umask(0o077)

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        return main()
    except KeyboardInterrupt:
        say("Interrupted. No automatic continuation.")
        return 130
    except (Stop, OSError, ValueError, KeyError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        say(f"STOPPED    {exc}")
        return 2 if isinstance(exc, Stop) else 1
