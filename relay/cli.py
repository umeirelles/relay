"""Command-line interface for two linked terminal sessions."""

import argparse
import os
import re
import signal
import sqlite3
import sys
from pathlib import Path
from subprocess import TimeoutExpired

from . import Stop, __version__, say
from .providers.hooks import hook
from .providers.registry import SessionRegistry
from .workspace import checkout, locked


def positive(value):
    x = int(value)
    if x <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return x


def parse():
    parser = argparse.ArgumentParser(
        prog="relay",
        usage="relay [options] [REVIEWER IMPLEMENTER]\n       relay [--repo REPO] {log,remove}",
        description="Connect two chats in this checkout. Pick the reviewer first, then the implementer.",
    )
    parser.add_argument(
        "ids",
        nargs="*",
        metavar="ID",
        help="two ordered IDs (e.g. B1 A2), log for delivery history, or remove for local hooks",
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git checkout or a subdirectory")
    parser.add_argument("--version", action="version", version=f"Relay {__version__} preview")
    parser.add_argument(
        "--reviewer", metavar="ID|codex|claude", type=str.lower, help="filter the reviewer choices"
    )
    parser.add_argument("--message", help="send this text to the reviewer after linking")
    parser.add_argument(
        "--rounds", type=positive, help="disconnect after N round trips (default unlimited)"
    )
    parser.add_argument(
        "--timeout", type=positive, help="seconds to wait for each reply (default unlimited)"
    )
    args = parser.parse_args()
    if args.ids in (["log"], ["remove"]):
        if any(x is not None for x in (args.reviewer, args.message, args.rounds, args.timeout)):
            parser.error(f"{args.ids[0]} takes no link options")
    elif args.ids:
        if len(args.ids) != 2 or not all(re.fullmatch("[ABab][1-9][0-9]*", s) for s in args.ids):
            parser.error("run relay to pick two sessions or specify REVIEWER IMPLEMENTER")
        if args.ids[0].upper() == args.ids[1].upper():
            parser.error("choose two different sessions")
        if args.reviewer:
            parser.error("the first ID is the reviewer. Use --reviewer only with the picker")
    elif args.reviewer and not re.fullmatch("codex|claude|[ab][1-9][0-9]*", args.reviewer):
        parser.error("use a session ID, codex or claude for --reviewer")
    if args.message is not None and not args.message.strip():
        raise Stop("Provide a non-empty --message or omit it to start in either terminal.")
    return args


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "_hook":
        return hook(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])

    args = parse()
    from .diagnostics import history
    from .hook_config import configure
    from .link import choose, pick
    from .providers.linked import LinkedPair

    gitdir = checkout(args.repo)
    home = gitdir / "relay-05"
    if args.ids == ["log"]:
        for line in history(home) or ["No Relay events in this checkout."]:
            say(line)
        return 0
    with locked(gitdir):
        if args.ids == ["remove"]:
            configure(home, "remove")
            return 0

        if not (home / "hooks.json").is_file():
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise Stop("Run relay in a terminal to set up this checkout first.")
            say(f"Relay · {Path.cwd()}")
            say("Relay needs local Claude Code and Codex hooks to detect sessions and final replies.")
            say("Use relay remove to restore the previous settings.")
            if input("Configure this checkout? [y/N] ").strip().lower() not in ("y", "yes"):
                return 0
            home.mkdir(mode=0o700, exist_ok=True)
            configure(home, "install")
            # A fresh registry can reuse old labels. Always show the actual chats first.
            args.ids = []

        with SessionRegistry(home) as registry:
            pair = choose(registry.sessions(), args.ids) if args.ids else pick(registry, args.reviewer)
            if pair:
                LinkedPair(registry, pair, args.timeout).run(args.message, args.rounds, say)
    return 0


def cli():
    os.umask(0o077)

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        return main()
    except (KeyboardInterrupt, EOFError):
        say("Disconnected.")
        return 130
    except TimeoutExpired:
        say("Command timed out.")
        return 1
    except (Stop, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        say(f"STOPPED    {exc}")
        return 2 if isinstance(exc, Stop) else 1
