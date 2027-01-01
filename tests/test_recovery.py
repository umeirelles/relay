"""Kill only a disposable test coordinator while the simulated CLIs are running."""

import json
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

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
        out = self.relay("resume", "--retry", code=2)
        self.assertIn("Edits found", out)
        self.assertIn("relay resume --retry --keep-edits", out)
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

    def test_resumed_review_rechecks_before_accepting_approval(self):
        # The environment changes while Git still sees the exact same patch.
        check = shlex.join(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; sys.exit(9 if Path('.git/now-fails').exists() else 0)",
            ]
        )
        self.relay("codex", t.TASK, "--check", check, case="bad_json", code=2)
        patch = self.state()["patch"]
        self.assertEqual(self.state()["evidence"]["exit_code"], 0)
        (self.repo / ".git/now-fails").touch()
        out = self.relay("resume", "--rounds", "1", case="valid", code=2)
        self.assertIn("Approval withheld", out)
        prompts = [
            json.loads(line)["text"] for line in (self.repo / ".git/prompts").read_text().splitlines()
        ]
        self.assertIn("User check exited 9", prompts[2])
        self.assertIn("User check exited 9", prompts[3])
        events = json.loads(self.relay("log", "--json"))["events"]
        actions = [e for e in events if e["kind"] == "dispatch"]
        self.assertEqual([e["action"] for e in actions[3:6]], ["check", "review", "execute"])
        self.assertEqual(actions[3]["patch"], patch)
        self.assertNotIn("APPROVED", self.relay("chat"))

    def test_answer_to_reviewer_rechecks_without_repeating_writer(self):
        check = shlex.join([sys.executable, "-c", "open('.git/checks','a').write('x')"])
        self.relay("claude", t.TASK, "--check", check, case="blocked_review", code=2)
        self.relay("resume", "--answer", "Use zero.", case="valid")
        self.assertEqual((self.repo / ".git/checks").read_text(), "xx")
        self.assertEqual(self.calls(), ["claude execute 1", "codex review 1", "codex review 1"])
        self.assertEqual(self.relay("chat").count("Use zero."), 1)

    def test_pause_write_failure_preserves_provider_error_and_pending_writer(self):
        self.relay("codex", t.TASK, "--rounds", "1", code=2)
        with closing(sqlite3.connect(self.home / "runs.sqlite3")) as db:
            db.execute("""CREATE TRIGGER refuse_pause BEFORE INSERT ON events WHEN NEW.kind='paused'
                          BEGIN SELECT RAISE(ABORT, 'journal unavailable'); END""")
            out = self.relay("resume", case="fail", code=2)
            self.assertEqual(out.count("codex exited with code 7"), 1)
            self.assertIn("Could not save the pause (journal unavailable)", out)
            self.assertLess(out.index("code 7"), out.index("journal unavailable"))
            self.assertIn("--retry", out)
            self.assertEqual(self.state()["pending"]["action"], "execute")
            db.execute("DROP TRIGGER refuse_pause")
        self.assertIn("side effects", self.relay("resume", code=2))
        self.relay("resume", "--retry", case="valid")
        self.assertEqual(self.state()["phase"], "done")

    def test_changed_review_gives_actionable_advice_until_patch_is_restored(self):
        out = self.relay("codex", t.TASK, case="mutate", code=2)
        status = json.loads(self.relay("status", "--json"))
        self.assertEqual(status["checkout"], "changed")
        self.assertIn("relay abandon", status["next_step"])
        for text in (out, self.relay("status"), self.relay("resume", code=2)):
            self.assertEqual(text.count("Files changed outside"), 1)
            self.assertIn("git diff", text)
            self.assertIn("relay abandon", text)
            self.assertNotIn("Next   relay resume", text)
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1"])
        target = self.repo / "mean.py"
        self.assertIn("Reviewer changed", target.read_text())
        target.write_text("def mean(xs):\n    return sum(xs) / len(xs)\n")
        self.assertIn("Next   relay resume", self.relay("status"))
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1", "claude review 1"])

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
