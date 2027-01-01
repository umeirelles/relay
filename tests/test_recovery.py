"""Kill only a disposable test coordinator while the simulated CLIs are running."""

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import support as t

from relay.terminal import busy


def interrupt_case(test, case):
    waiting = test.repo / ".git/waiting"
    test.addCleanup(waiting.unlink, missing_ok=True)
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
    waiting.unlink()
    deadline = time.monotonic() + 10
    while busy(test.repo / ".git/relay"):
        if time.monotonic() > deadline:
            test.fail("Child retained the checkout lock")
        time.sleep(0.03)
    test.assertEqual(json.loads(test.relay("status", "--json"))["status"], "INTERRUPTED")


class Recovery(t.Sandbox):
    def test_mid_write(self):
        interrupt_case(self, "hold_writer")
        self.assertIn("side effects", self.relay("resume", code=2))
        out = self.relay("resume", "--retry", code=2)
        self.assertIn("Edits found", out)
        self.assertIn("relay resume --retry --keep-edits", out)
        self.assertEqual(self.calls(), ["codex execute 1"])
        self.assertIn("sum(xs)", (self.repo / "mean.py").read_text())
        self.relay("resume", "--retry", "--keep-edits", case="valid")
        self.assertIn("sum(xs)", self.prompts()[1])
        self.assertEqual(self.calls(), ["codex execute 1", "codex execute 2", "claude review 2"])
        self.assertEqual(self.state().phase, "done")

    def test_mid_review(self):
        interrupt_case(self, "hold_reviewer")
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1", "claude review 1"])
        self.assertIn("Previous read-only review", self.relay("log"))

    def test_check_timeout(self):
        command = t.check(
            "from pathlib import Path; import time; "
            "p=Path('.git/checked'); first=not p.exists(); p.touch(); time.sleep(5 if first else 0)"
        )
        out = self.relay("codex", t.TASK, "--check", command, "--timeout", "2", case="valid", code=1)
        self.assertNotIn(".git/checked", out)
        failure = self.events()[-1]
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

    def test_resumed_review_rechecks_before_accepting_approval(self):
        # The environment changes while Git still sees the exact same patch.
        check = t.check(
            "from pathlib import Path; import sys; sys.exit(9 if Path('.git/now-fails').exists() else 0)"
        )
        self.relay("codex", t.TASK, "--check", check, case="bad_json", code=2)
        saved = self.state()
        self.assertEqual(saved.phase, "review")
        self.assertEqual(saved.check_result, 0)
        failure = self.events()[-1]
        self.assertEqual(failure["error"], "provider_protocol")
        self.assertEqual(failure["provider"], "claude")
        self.assertTrue(failure["request"])
        (self.repo / ".git/now-fails").touch()
        out = self.relay("resume", "--rounds", "1", case="valid", code=2)
        self.assertIn("Approval withheld", out)
        self.assertEqual(self.calls()[2:4], ["claude review 1", "codex execute 2"])
        for prompt in self.prompts()[2:]:
            self.assertIn("User check exited 9", prompt)
        events = self.events()
        actions = [e for e in events if e["kind"] == "dispatch" and e["rev"] > failure["rev"]]
        self.assertEqual([e["action"] for e in actions[:3]], ["check", "review", "execute"])
        self.assertEqual(actions[0]["patch"], saved.patch)
        self.assertNotEqual(actions[1]["attempt"], failure["attempt"])
        self.assertEqual(sum("run_ms" in e for e in events), 2)
        self.assertEqual(self.state().phase, "execute")
        self.assertNotIn("APPROVED", self.relay("chat"))

    def test_answer_to_reviewer_rechecks_without_repeating_writer(self):
        check = t.check("open('.git/checks','a').write('x')")
        self.relay("claude", t.TASK, "--check", check, case="blocked_review", code=2)
        self.assertEqual(self.state().blocked_role, "reviewer")
        self.relay("resume", "--answer", "Use zero.", case="valid")
        self.assertIsNone(self.state().blocked_role)
        self.assertEqual(self.prompts()[-1].count("Use zero."), 1)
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
            self.assertEqual(self.state().outstanding, "execute")
            db.execute("DROP TRIGGER refuse_pause")
        self.assertIn("side effects", self.relay("resume", code=2))
        self.relay("resume", "--retry", case="valid")
        self.assertEqual(self.state().phase, "done")

    def test_changed_review_gives_actionable_advice_until_patch_is_restored(self):
        out = self.relay("codex", t.TASK, case="mutate", code=2)
        status = json.loads(self.relay("status", "--json"))
        self.assertEqual(status["checkout"], "changed")
        self.assertIn("relay abandon", status["next_step"])
        for text in (out, self.relay("status"), self.relay("resume", code=2)):
            self.assertEqual(text.count("Files changed outside"), 1)
            self.assertIn("git diff", text)
            self.assertIn("relay abandon", text)
            self.assertNotIn("relay resume", text)
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1"])
        target = self.repo / "mean.py"
        self.assertIn("Reviewer changed", target.read_text())
        target.write_text("def mean(xs):\n    return sum(xs) / len(xs)\n")
        self.assertIn("Next   relay resume", self.relay("status"))
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1", "claude review 1"])
