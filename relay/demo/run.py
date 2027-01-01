"""Setup for a disposable offline run."""

import os
import shutil
import sys
import tempfile
from pathlib import Path

from relay.core.model import Stop
from relay.workspace.git import git


def demo(args, dispatch, say):
    """Use bundled protocol simulators only, with a private Git repo and home."""
    entry = Path(__file__).resolve().parents[2]
    simulator = [sys.executable, "-I", "-B", str(entry), "_simulate", "fast" if args.fast else "paced"]
    if entry.is_dir() and not (entry / "__main__.py").is_file():
        simulator = [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "relay",
            "_simulate",
            "fast" if args.fast else "paced",
        ]
    say("OFFLINE DEMO    /    simulated providers and a temporary Git checkout")
    git_bin = shutil.which("git")
    if not git_bin:
        raise Stop("Install Git to run the demo.")
    original = Path.cwd()
    environment = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="relay-demo-") as tmp:
        try:
            os.environ.clear()
            os.environ.update(
                HOME=tmp,
                PATH=str(Path(git_bin).parent) + os.pathsep + os.defpath,
                TMPDIR=tmp,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL=os.devnull,
                LANG="en_US.UTF-8",
            )
            repo = Path(tmp) / "arithmetic"
            repo.mkdir()
            os.chdir(repo)
            git("init", "-q")
            Path("mean.py").write_text("def mean(xs):\n    pass\n", encoding="utf-8")
            git("add", "mean.py")
            git(
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Relay",
                "-c",
                "user.email=offline@example.invalid",
                "commit",
                "-qm",
                "demo",
            )
            args.action = args.writer
            args.task = "Implement the arithmetic mean. Return zero for an empty list."
            args.repo = repo
            args.check = None
            args.rounds, args.timeout = 3, 30
            args.claude_model = args.codex_model = None
            dispatch(args, simulator)
        finally:
            os.chdir(original)
            os.environ.clear()
            os.environ.update(environment)
