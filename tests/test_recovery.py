"""Kill only a disposable test coordinator while the simulated CLIs are running."""

import json
import shlex
import subprocess
import sys
import time

import support as t


def interrupt_case(test, case):
    waiting = test.repo / ".git/waiting"
    runner = subprocess.Popen(
        [sys.executable, "-B", t.CLI, "codex", t.TASK],
        cwd=test.repo,
        env=dict(test.env, RELAY_CASE=case),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 12
        while not waiting.exists() and time.monotonic() < deadline:
            test.assertIsNone(runner.poll())
            time.sleep(0.03)
        test.assertTrue(waiting.exists())
        status = json.loads(test.relay("status", "--json"))
        test.assertTrue(status["active"])
        test.assertEqual(status["outstanding"], "review" if case == "hold_reviewer" else "execute")
    finally:
        if runner.poll() is None:
            runner.kill()
        runner.wait(timeout=4)
    # The child process still holds the checkout lock until its endpoints close.
    test.assertIn("Nothing was queued", test.relay("resume", code=2))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = json.loads(test.relay("status", "--json"))
        if not data["active"]:
            test.assertEqual(data["status"], "INTERRUPTED")
            return
        time.sleep(0.08)
    test.fail("Child retained the checkout lock")


class Recovery(t.Sandbox):
    def test_mid_write(self):
        interrupt_case(self, "hold_writer")
        self.assertIn("side effects", self.relay("resume", code=2))
        self.assertIn("Edits found", self.relay("resume", "--retry", code=2))
        self.assertEqual(self.calls(), ["codex execute 1"])
        self.relay("resume", "--retry", "--keep-edits", case="recovered")
        self.assertEqual(self.calls(), ["codex execute 1", "codex execute 2", "claude review 2"])
        self.assertEqual(self.state()["phase"], "done")

    def test_mid_review(self):
        interrupt_case(self, "hold_reviewer")
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1", "claude review 1"])
        self.assertIn("Previous read-only review", self.relay("log"))

    def test_check_timeout(self):
        command = shlex.join(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import time; "
                "p=Path('.git/checked'); first=not p.exists(); p.touch(); time.sleep(5 if first else 0)",
            ]
        )
        out = self.relay("codex", t.TASK, "--check", command, "--timeout", "2", case="valid", code=1)
        self.assertNotIn(".git/checked", out)
        failure = json.loads(self.relay("log", "--json"))["events"][-1]
        self.assertEqual(failure["error"], "check_timeout")
        self.assertEqual(failure["action"], "check")
        self.assertNotIn("provider", failure)
        self.assertGreaterEqual(failure["duration_ms"], 1900)
        self.assertIn("side effects", self.relay("resume", code=2))
        self.assertIn(
            "Only an interrupted writer", self.relay("resume", "--retry", "--keep-edits", code=2)
        )
        self.assertEqual(self.calls(), ["codex execute 1"])
        self.relay("resume", "--retry", case="valid")
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1"])

    def test_blocked_reviewer(self):
        self.relay("claude", t.TASK, case="blocked_review", code=2)
        self.relay("resume", "--answer", "Use zero.", case="valid")
        self.assertNotIn("blocked_role", self.state())
        self.assertEqual(self.calls(), ["claude execute 1", "codex review 1", "codex review 1"])

    def test_private_trace_and_debug_output(self):
        token = "PRIVATE-TRACE-CANARY"
        check = shlex.join([sys.executable, "-c", f"print('{token}')"])
        run = subprocess.run(
            [sys.executable, "-B", t.CLI, "--debug", "codex", token, "--check", check],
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
        self.assertEqual(data["job"], self.state()["id"])
        self.assertEqual(data["status"], "APPROVED")
        self.assertGreater(data["measured_ms"], 0)
        events = data["events"]
        self.assertEqual([e["rev"] for e in events], list(range(len(events))))
        sessions = events[1]["sessions"]
        self.assertEqual([s["provider"] for s in sessions], ["codex", "claude"])
        starts = {e["attempt"]: e for e in events if e["kind"] == "dispatch"}
        self.assertEqual(len(starts), 6)
        for e in events:
            if e["kind"] in ("checked", "handoff", "approved"):
                self.assertEqual(e["action"], starts.pop(e["attempt"])["action"])
                self.assertGreaterEqual(e["duration_ms"], 0)
        self.assertFalse(starts)

    def test_status_and_log(self):
        self.relay("claude", t.TASK)
        log = self.relay("log")
        self.assertIn("Approved", log)
        self.assertNotIn("empty list", log)
        self.assertIn("empty list", self.relay("chat"))
        data = json.loads(self.relay("status", "--json"))
        self.assertEqual(data["checkout"], "same")
        self.assertEqual(data["status"], "APPROVED")
        self.assertEqual(data["handoffs"], 3)
        self.assertIsNone(data["outstanding"])
        self.assertNotIn("session", data)
        (self.repo / "mean.py").write_text("changed")
        self.assertEqual(json.loads(self.relay("status", "--json"))["checkout"], "changed")
