"""CLI entry point and dependency assembly."""

import argparse
import contextlib
import logging
import os
import shlex
import shutil
import signal
import sqlite3
import sys
from pathlib import Path
from subprocess import TimeoutExpired

from . import __version__
from .model import PEER, TERMINAL, Job, Models, Stop
from .providers.doctor import doctor
from .providers.pair import Pair
from .storage import Journal
from .terminal import checkout_state, next_step, read_only, report, say, stream
from .workflow import AgentPair, Coordinator, failure_message
from .workspace import LocalWorkspace, git, locked, starting_point


def positive(value):
    x = int(value)
    if x <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return x


def parse():
    parser = argparse.ArgumentParser(
        prog="relay", description="One coding task. The selected agent executes and its peer reviews."
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git checkout or a subdirectory")
    parser.add_argument("--debug", action="store_true", help="write live Relay diagnostics to stderr")
    parser.add_argument("--plain", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="version", version=f"Relay {__version__} preview")
    groups = parser.add_subparsers(dest="action", required=True)
    hooks = groups.add_parser("hooks", help="configure session discovery in this checkout")
    hooks.add_argument("operation", choices=["install", "remove"])
    groups.add_parser("sessions", help="list registered terminals in this checkout")
    link = groups.add_parser("link", help="link two running sessions for one task")
    link.add_argument("ids", nargs="*", help="two session IDs or omit for a picker")
    link.add_argument(
        "--reviewer", choices=PEER, default="codex", help="read-only reviewer (default codex)"
    )
    link.add_argument(
        "--message", help="let the reviewer plan a new task or review current edits first"
    )
    link.add_argument("--check", help="trusted check required before approval")
    link.add_argument("--rounds", type=positive, default=5)
    link.add_argument("--timeout", type=positive, default=1200, help="seconds per turn or check")
    groups.add_parser("doctor", help="check CLI versions and login status")
    groups.add_parser("abandon", help="close the paused job without deleting changes")
    status = groups.add_parser("status", help="inspect the latest job")
    flags = status.add_mutually_exclusive_group()
    flags.add_argument("--json", action="store_true", help="machine-readable status")
    flags.add_argument(
        "--watch", action="store_true", help="follow a running job without controlling it"
    )
    groups.add_parser("chat", help="read the latest task conversation")
    timeline = groups.add_parser("log", help="show the latest job's execution timeline")
    detail = timeline.add_mutually_exclusive_group()
    detail.add_argument("--json", action="store_true", help="export structured trace metadata")
    detail.add_argument(
        "--verbose", action="store_true", help="include attempt and provider identifiers"
    )
    demo = groups.add_parser("demo", help="watch a simulated two-round job offline")
    demo.add_argument("writer", nargs="?", choices=PEER, default="codex")
    demo.add_argument("--fast", action="store_true", help="omit the demo pacing")
    for action in [*PEER, "resume"]:
        command = groups.add_parser(
            action,
            help=f"{action} executes, {PEER[action]} reviews"
            if action in PEER
            else "continue a paused job with new sessions",
        )
        command.add_argument("--rounds", type=positive, default=5, help="maximum new executor turns")
        command.add_argument(
            "--timeout", type=positive, default=1200, help="seconds per check or provider turn"
        )
        if action in PEER:
            command.add_argument(
                "reviewer", nargs="?", choices=[PEER[action]], help="optional reviewer"
            )
            command.add_argument("task", help="one request, or - for stdin")
            command.add_argument("--check", help="trusted check required before approval")
            command.add_argument("--codex-model")
            command.add_argument("--claude-model")
        else:
            command.add_argument("--answer", help="answer a pending question")
            command.add_argument(
                "--retry",
                action="store_true",
                help="authorize another attempt after an uncertain writer or check",
            )
            command.add_argument(
                "--keep-edits",
                action="store_true",
                help="with --retry, retain and adopt a partial writer patch",
            )
    return parser.parse_args()


def check_command(args):
    check = shlex.split(args.check) if args.check is not None else None
    if check is not None and (not check or not shutil.which(check[0])):
        raise Stop("Check command not found. Give a program and its arguments.")
    return tuple(check) if check else None


def prepare_job(args):
    task = (sys.stdin.read() if args.task == "-" else args.task).strip()
    return Job.start(
        task=task,
        executor=args.action,
        models=Models(codex=args.codex_model, claude=args.claude_model),
        base=starting_point(),
        check=check_command(args),
    )


def dispatch(args, simulator=None):
    os.chdir(args.repo)
    os.chdir(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
    gitdir = Path(os.fsdecode(git("rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    lock_dir, home = gitdir / "relay", gitdir / "relay-05"
    if args.action in ("status", "log", "chat"):
        return read_only(args, home, lock_dir)

    lock_dir.mkdir(mode=0o700, exist_ok=True)
    home.mkdir(mode=0o700, exist_ok=True)
    if args.action in ("hooks", "sessions", "link"):
        from .hook_config import configure
        from .link import prepare_link, show_sessions
        from .providers.registry import SessionRegistry

        if args.action == "hooks":
            with locked(lock_dir):
                return configure(home, args.operation)
        if not (home / "hooks.json").is_file():
            raise Stop(
                "Run relay hooks install here. Start new sessions or reopen saved chats with claude --resume and codex resume."
            )
        if args.action == "sessions":
            with SessionRegistry(home) as registry:
                return show_sessions(registry.sessions())

    with (
        locked(lock_dir) as fd,
        contextlib.closing(Journal(home)) as db,
        contextlib.ExitStack() as stack,
    ):
        pair: AgentPair | None = None
        new = args.action in PEER or args.action == "link"
        job = db.current(required=not new)
        if new:
            if job and job.phase not in TERMINAL:
                raise Stop("Unfinished job. Inspect relay status, then resume or abandon.")
            if args.action == "link":
                registry = stack.enter_context(SessionRegistry(home))
                job, pair = prepare_link(
                    registry,
                    home,
                    labels=args.ids,
                    reviewer=args.reviewer,
                    check=check_command(args),
                    timeout=args.timeout,
                    message=args.message,
                )
            else:
                job = prepare_job(args)
        elif job.phase in TERMINAL:
            raise Stop("This task has already ended.")
        elif args.action == "abandon":
            return report(db.save(job.abandon(), "abandoned", "Files retained", attempt=job.pending))

        if pair is None and simulator is None and not doctor(say, diagnostics=False):
            raise Stop("Check both CLI logins. No new turn dispatched.")
        folder = home / job.id
        if new:
            folder.mkdir(mode=0o700)
            job = db.create(job)

        coordinator = Coordinator(db, job, LocalWorkspace(folder, fd), stream)
        try:
            if not new:
                coordinator.resume(answer=args.answer, retry=args.retry, keep_edits=args.keep_edits)
            say("Task   " + job.task)
            if simulator is None:
                say(f"Run    {folder}")
            if pair is None:
                pair = Pair(coordinator.job, folder, args.timeout, fd, simulator)
            coordinator.run(pair, rounds=args.rounds, timeout=args.timeout)
        except (Exception, KeyboardInterrupt) as exc:
            # Avoid a second database read when saving the pause may itself have failed.
            state = coordinator.job
            if state.phase not in TERMINAL:
                exc.add_note("Next   " + next_step(state, checkout_state(home, state)))
            raise
        ending = (
            "Simulation finished. No provider calls."
            if simulator
            else "Stopped. Changes remain uncommitted."
        )
        stream("\nAPPROVED    ·    " + ending)


def main():
    if len(sys.argv) in (5, 6) and sys.argv[1] == "_hook":
        from .providers.hooks import hook

        return hook(Path(sys.argv[2]), Path(sys.argv[3]), *sys.argv[4:])
    if len(sys.argv) > 1 and sys.argv[1] == "_simulate":
        from .demo import simulate

        simulate(sys.argv[2], sys.argv[3], sys.argv[4:])
        return 0
    args = parse()
    if args.debug:
        logger = logging.getLogger("relay")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s DEBUG %(message)s", "%H:%M:%S"))
        logger.addHandler(handler)
    if args.action == "doctor":
        return 0 if doctor(say) else 1
    if args.action == "demo":
        from .demo import demo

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
    except (
        KeyboardInterrupt,
        TimeoutExpired,
        Stop,
        OSError,
        ValueError,
        KeyError,
        sqlite3.Error,
    ) as exc:
        say(f"STOPPED    {failure_message(exc)}")
        for note in getattr(exc, "__notes__", ()):
            say(f"  {note}")
        if isinstance(exc, KeyboardInterrupt):
            return 130
        return 2 if isinstance(exc, Stop) else 1
