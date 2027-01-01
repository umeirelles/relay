"""Integration tests run real Git, the actual CLI entry point and two offline executables."""

import json
import os
import shlex
import subprocess as sp
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from relay.storage import Journal

HERE = Path(__file__).resolve().parent
CLI = str(HERE.parent)
TASK = "Implement mean. An empty list returns zero."


def check(code):
    return shlex.join([sys.executable, "-B", "-c", code])


class Sandbox(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "toy project"
        self.repo.mkdir()
        self.env = dict(
            os.environ,
            PATH=f"{root}:{os.environ['PATH']}",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            PYTHONDONTWRITEBYTECODE="1",
        )
        for name in ["GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"]:
            self.env.pop(name, None)
        for agent in ("claude", "codex"):
            script = root / agent
            script.write_text(
                f"#!/usr/bin/env python3\nimport sys\nsys.path.insert(0, {CLI!r})\n"
                + (HERE / "fake_cli.py").read_text()
            )
            script.chmod(0o700)
        self.git("init", "-q")
        (self.repo / "mean.py").write_text("def mean(xs):\n    pass\n")
        (self.repo / "obsolete").touch()
        self.git("add", ".")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base"
        )
        self.home = self.repo / ".git/relay-05"

    def git(self, *args):
        return sp.check_output(["git", *args], cwd=self.repo, text=True, env=self.env).strip()

    def relay(self, *args, case="normal", code=0):
        command = [sys.executable, CLI, *args]
        p = sp.run(
            command,
            cwd=self.repo,
            text=True,
            capture_output=True,
            env=dict(self.env, RELAY_CASE=case),
            timeout=25,
        )
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return p.stdout

    def calls(self):
        path = self.repo / ".git/calls"
        return path.read_text().splitlines() if path.exists() else []

    def prompts(self):
        return [json.loads(line) for line in (self.repo / ".git/prompts").read_text().splitlines()]

    def events(self):
        return json.loads(self.relay("log", "--json"))["events"]

    def state(self):
        with closing(Journal(self.home, readonly=True)) as db:
            return db.current()
