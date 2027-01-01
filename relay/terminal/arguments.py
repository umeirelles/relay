"""Command-line syntax only."""

import argparse
from pathlib import Path

from relay.core.model import PEER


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
    parser.add_argument("--plain", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="version", version="Relay 0.5 preview")
    groups = parser.add_subparsers(dest="action", required=True)
    groups.add_parser("doctor", help="check CLI versions and login status")
    groups.add_parser("abandon", help="close the paused job without deleting changes")
    status = groups.add_parser("status", help="inspect the latest job")
    flags = status.add_mutually_exclusive_group()
    flags.add_argument("--json", action="store_true", help="machine-readable status")
    flags.add_argument(
        "--watch", action="store_true", help="follow a running job without controlling it"
    )
    groups.add_parser("chat", help="read the latest task conversation")
    groups.add_parser("log", help="show the latest job's recorded transitions")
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
    parser.set_defaults(retry=False, keep_edits=False, answer=None)
    return parser.parse_args()
