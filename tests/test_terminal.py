"""The live display cannot influence workflow state or provider output."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import CLI, TASK, Sandbox, check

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


class RunOutput(Sandbox):
    def test_private_trace_and_debug_output(self):
        token = "PRIVATE-TRACE-CANARY"
        cmd = check(f"print('{token}')")
        run = subprocess.run(
            [sys.executable, "-B", CLI, "--debug", "codex", token, "--check", cmd],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=25,
            check=True,
        )
        self.assertIn("codex started", run.stderr)
        self.assertIn("claude cleanup", run.stderr)
        self.assertNotIn("DEBUG", run.stdout)
        raw = self.relay("log", "--json")
        verbose = self.relay("log", "--verbose")
        self.assertIn("attempt=", verbose)
        for output in (self.relay("log"), verbose, raw, run.stderr):
            for text in (token, "Implementation 1", "empty list", "mean.py", "def mean"):
                self.assertNotIn(text, output)
        data = json.loads(raw)
        self.assertEqual(data["job"], self.state().id)
        self.assertEqual(data["status"], "APPROVED")
        self.assertGreater(data["measured_ms"], 0)
        events = data["events"]
        self.assertEqual([e["rev"] for e in events], list(range(len(events))))
        sessions = next(e["sessions"] for e in events if e["kind"] == "connected")
        self.assertEqual([s["provider"] for s in sessions], ["codex", "claude"])
        starts = {e["attempt"]: e for e in events if e["kind"] == "dispatch"}
        self.assertEqual(len(starts), 6)
        for e in events:
            if e["kind"] in ("checked", "handoff", "approved"):
                self.assertEqual(e["action"], starts.pop(e["attempt"])["action"])
                self.assertGreaterEqual(e["duration_ms"], 0)
        self.assertFalse(starts)

    def test_status_and_log(self):
        self.relay("claude", TASK)
        self.assertEqual(
            self.calls(), ["claude execute 1", "codex review 1", "claude execute 2", "codex review 2"]
        )
        log = self.relay("log")
        self.assertIn("Approved", log)
        self.assertNotIn("empty list", log)
        self.assertIn("empty list", self.relay("chat"))
        data = json.loads(self.relay("status", "--json"))
        self.assertIn("unchanged", self.relay("status"))
        self.assertEqual(data["checkout"], "same")
        self.assertEqual(data["status"], "APPROVED")
        self.assertEqual(data["handoffs"], 3)
        self.assertIsNone(data["outstanding"])
        self.assertNotIn("session", data)
        (self.repo / "mean.py").write_text("changed")
        self.assertIn("changed since approval", self.relay("status"))
        self.assertEqual(json.loads(self.relay("status", "--json"))["checkout"], "changed")
