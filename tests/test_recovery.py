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
        self.relay("codex", t.TASK, "--check", command, "--timeout", "2", case="valid", code=1)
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

    def test_status_and_log(self):
        self.relay("claude", t.TASK)
        log = self.relay("log")
        self.assertIn("empty list", log)
        data = json.loads(self.relay("status", "--json"))
        self.assertEqual(data["checkout"], "same")
        self.assertEqual(data["status"], "APPROVED")
        self.assertEqual(data["handoffs"], 3)
        self.assertIsNone(data["outstanding"])
        self.assertNotIn("session", data)
        (self.repo / "mean.py").write_text("changed")
        self.assertEqual(json.loads(self.relay("status", "--json"))["checkout"], "changed")
