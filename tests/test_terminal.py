"""The live display cannot influence workflow state or provider output."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import CLI

from relay.model import Job
from relay.terminal import badge, clean, next_step, stream


class Display(unittest.TestCase):
    def test_plain_stream_preserves_lines(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            stream("First\n\nSecond\x1b[2J")
        self.assertEqual(out.getvalue(), "First\n\nSecond[2J\n")

    def test_output_is_not_a_terminal_control_channel(self):
        self.assertEqual(clean("zero\x1b[2J\u202e\0"), "zero[2J")
        self.assertEqual(clean("first\nsecond"), "first second")

    def test_correct_recovery_hints(self):
        writer = Job(task="Fix", base=("commit", "main"), executor="codex", reviewer="claude").begin()
        reviewer = writer.handoff(writer.pending.id, "patch").begin()
        self.assertEqual(badge(reviewer, False), "INTERRUPTED")
        self.assertEqual(next_step(reviewer), "relay resume")
        self.assertIn("--retry", next_step(writer))

    def test_offline_demo_ignores_provider_executables(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            marker = path / "unexpected-call"
            for name in ("claude", "codex"):
                script = path / name
                script.write_text('#!/bin/sh\nprintf called >> "$MARKER"\nexit 7\n')
                script.chmod(0o700)
            env = dict(
                os.environ,
                PATH=folder + os.pathsep + os.environ["PATH"],
                NO_COLOR="1",
                MARKER=str(marker),
            )
            for primary in ("claude", "codex"):
                p = subprocess.run(
                    [sys.executable, "-B", CLI, "demo", primary, "--fast"],
                    cwd=folder,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=25,
                )
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("Simulation finished", p.stdout)
                self.assertNotIn("\x1b", p.stdout)
                self.assertFalse(marker.exists())
