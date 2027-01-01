"""End-to-end tests for one isolated Git job with scripted providers."""

import fcntl
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

from support import CLI, TASK, Sandbox

from relay.model import Job, Stop
from relay.providers.pair import Pair


class Architecture(unittest.TestCase):
    def test_workflow_imports_stand_alone(self):
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import sys
import relay.workflow
for name in sys.modules:
    if name.startswith('relay.'):
        assert name in {"relay.workflow", "relay.conversation", "relay.model"}, name
""",
            ],
            cwd=CLI,
            check=True,
        )


class JobTransitions(unittest.TestCase):
    def setUp(self):
        self.job = Job(task=TASK, executor="codex", reviewer="claude", base=("commit", "main"))

    def test_interrupted_attempt_cannot_advance_or_be_replayed(self):
        writer = self.job.begin()
        paused = writer.pause("interrupted")
        self.assertEqual(self.job.round, 0)
        self.assertIsNone(self.job.pending)
        with self.assertRaises(FrozenInstanceError):
            paused.phase = "done"
        with self.assertRaises(Stop):
            paused.handoff(writer.pending.id, "patch")
        again = paused.resume(paused.patch, retry=True).begin()
        with self.assertRaisesRegex(Stop, "Stale"):
            again.handoff(writer.pending.id, "patch")

    def test_only_a_reviewer_can_approve_the_same_patch(self):
        with self.assertRaisesRegex(Stop, "different providers"):
            replace(self.job, reviewer=self.job.executor)
        writer = self.job.begin()
        with self.assertRaisesRegex(Stop, "reviewer"):
            writer.approve(writer.pending.id, "OK", "patch")
        reviewer = writer.handoff(writer.pending.id, "patch").begin()
        with self.assertRaisesRegex(Stop, "outside"):
            reviewer.approve(reviewer.pending.id, "OK", "changed")
        self.assertEqual(reviewer.approve(reviewer.pending.id, "OK", "patch").phase, "done")

    def test_pair_stops_when_a_session_is_unavailable(self):
        pair = Pair(self.job, Path(CLI), timeout=1, lease_fd=0)
        self.assertFalse(pair.members["codex"].is_alive())
        with self.assertRaisesRegex(Stop, "codex died"):
            pair.send("claude", "review")


class Checkout(Sandbox):
    def test_codex_executes_and_stops(self):
        head = self.git("rev-parse", "HEAD")
        self.assertIn("APPROVED", self.relay("codex", TASK))
        self.assertEqual(
            self.calls(), ["codex execute 1", "claude review 1", "codex execute 2", "claude review 2"]
        )
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse(self.git("diff", "--cached", "--name-only"))
        self.assertIn("empty list", self.relay("chat"))
        self.assertEqual(self.state()["phase"], "done")
        self.assertIn("done", self.relay("status"))
        self.relay("resume", code=2)
        self.assertEqual(len(self.calls()), 4)

    def test_claude_executes(self):
        self.relay("claude", TASK)
        self.assertEqual(
            self.calls(), ["claude execute 1", "codex review 1", "claude execute 2", "codex review 2"]
        )

    def test_check_failure_reaches_both_roles(self):
        check = shlex.join(
            [
                sys.executable,
                "-c",
                "from mean import mean; "
                "assert 'else 0' in open('mean.py').read(), 'empty list fails'; "
                "assert mean([])==0; print('verified')",
            ]
        )
        log = self.relay("codex", TASK, "--check", check, case="check")
        self.assertIn("FAILED", log)
        self.assertIn("PASSED", log)
        self.assertEqual(
            self.calls(), ["codex execute 1", "claude review 1", "codex execute 2", "claude review 2"]
        )

    def test_round_limit_and_resume(self):
        self.assertIn("Round limit", self.relay("claude", TASK, "--rounds", "1", code=2))
        self.assertEqual(len(self.calls()), 2)
        identity = self.job()
        self.relay("resume")
        self.assertEqual(self.job(), identity)
        self.assertEqual(self.state()["phase"], "done")

    def test_external_change_before_resume(self):
        self.relay("codex", TASK, "--rounds", "1", code=2)
        (self.repo / "mean.py").write_text("User changed this.\n")
        self.assertIn("outside", self.relay("resume", code=2))
        self.assertEqual(len(self.calls()), 2)

    def test_answer_reaches_both_agents(self):
        self.relay("codex", TASK, case="question", code=2)
        self.assertIn("Need a decision", self.relay("status"))
        self.relay("resume", case="question", code=2)
        self.assertEqual(len(self.calls()), 1)
        self.relay("resume", "--answer", "Use zero.", case="question")
        self.assertEqual(self.calls(), ["codex execute 1", "codex execute 2", "claude review 2"])
        self.assertEqual(self.state()["phase"], "done")

    def test_changed_branch_stops_resume(self):
        self.relay("codex", TASK, "--rounds", "1", code=2)
        self.git("switch", "-q", "-c", "other")
        out = self.relay("resume", code=2)
        self.assertIn("branch", out)
        self.assertIn("git status", out)
        self.assertNotIn("relay resume", out)
        self.assertEqual(len(self.calls()), 2)

    def test_only_budget_limits_discussion(self):
        log = self.relay("codex", TASK, "--rounds", "4", case="stalled", code=2)
        self.assertIn("Round limit", log)
        self.assertEqual(len(self.calls()), 8)

    def test_three_round_session_identity(self):
        self.relay("codex", TASK, case="three")
        with closing(sqlite3.connect(self.home / "runs.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            rows = list(
                db.execute("SELECT sender,session,request,pid FROM events WHERE request IS NOT NULL")
            )
        for provider in ("codex", "claude"):
            turns = [row for row in rows if row["sender"] == provider]
            self.assertEqual(len({x["pid"] for x in turns}), 1)
            self.assertEqual(len({x["session"] for x in turns}), 1)
            self.assertEqual(len({x["request"] for x in turns}), 3)
            with self.assertRaises(ProcessLookupError):
                os.kill(turns[0]["pid"], 0)
        self.assertEqual(self.state()["handoffs"], 5)
        self.assertEqual(len(self.calls()), 6)

    def test_prose_passes_the_turn_without_approving(self):
        self.relay("codex", TASK, "--rounds", "1", case="invalid", code=2)
        self.assertEqual(self.state()["phase"], "execute")
        self.assertIn("I would call this APPROVED in prose.", self.relay("chat"))
        self.relay("resume", case="valid")
        self.assertEqual(self.calls()[-2:], ["codex execute 2", "claude review 2"])

    def test_status_detects_drift(self):
        self.relay("claude", TASK)
        self.assertIn("unchanged", self.relay("status"))
        (self.repo / "mean.py").write_text("def mean(xs): return -1")
        self.assertIn("changed since approval", self.relay("status"))

    def test_early_result_waits_for_turn_id(self):
        self.assertIn("APPROVED", self.relay("claude", TASK, case="early"))

    def test_cancelled_even_with_final_pass(self):
        self.assertIn("interrupted", self.relay("claude", TASK, case="interrupted", code=2))
        self.assertEqual(self.state()["phase"], "review")

    def test_child_does_not_finish_parent(self):
        self.assertNotIn("APPROVED", self.relay("claude", TASK, case="child", code=2))
        self.assertEqual(self.state()["phase"], "review")

    def test_unconfirmed_sandbox_stops_before_writer(self):
        self.assertIn("sandbox", self.relay("claude", TASK, case="writable", code=2))
        failure = json.loads(self.relay("log", "--json"))["events"][-1]
        self.assertEqual(failure["provider"], "codex")
        self.assertEqual(failure["error"], "provider_startup")
        self.assertEqual(failure["sessions"][0]["provider"], "claude")
        self.assertEqual(self.calls(), [])

    def test_abandon_does_not_delete_files_or_repeat_work(self):
        self.relay("claude", TASK, case="blocked_review", code=2)
        before = (self.repo / "mean.py").read_text()
        self.relay("codex", TASK, code=2)
        self.relay("abandon")
        self.relay("resume", code=2)
        self.assertEqual(self.state()["phase"], "abandoned")
        self.assertEqual(before, (self.repo / "mean.py").read_text())
        self.assertEqual(self.calls(), ["claude execute 1", "codex review 1"])

    def test_user_edits_are_preserved(self):
        (self.repo / "pending").write_text("keep")
        self.assertIn("clean checkout", self.relay("codex", TASK, code=2))
        self.assertEqual(self.calls(), [])
        self.assertEqual((self.repo / "pending").read_text(), "keep")

    def test_no_overlap(self):
        (self.repo / ".git/relay").mkdir()
        with (self.repo / ".git/relay/lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("Nothing was queued", self.relay("claude", TASK, code=2))
        self.assertEqual(self.calls(), [])

    def test_signed_out_reviewer(self):
        self.relay("codex", TASK, case="signed_out", code=2)
        self.assertFalse(self.calls())

    def test_failed_cli(self):
        self.assertIn("code 7", self.relay("codex", TASK, case="fail", code=2))
        failure = json.loads(self.relay("log", "--json"))["events"][-1]
        self.assertEqual((failure["error"], failure["exit_code"]), ("provider_exit", 7))
        self.assertEqual(self.calls(), ["codex execute 1"])

    def test_timeout(self):
        self.assertIn("timed out", self.relay("codex", TASK, "--timeout", "1", case="timeout", code=2))
        events = json.loads(self.relay("log", "--json"))["events"]
        failure = events[-1]
        self.assertEqual(failure["error"], "provider_timeout")
        self.assertEqual(failure["level"], "ERROR")
        self.assertEqual(failure["provider"], "codex")
        self.assertEqual(failure["session"], events[1]["sessions"][0]["session"])
        self.assertEqual(failure["attempt"], events[-2]["attempt"])
        self.assertTrue(failure["request"])
        self.assertGreaterEqual(failure["duration_ms"], 900)
        self.assertGreater(failure["pid"], 0)
        self.assertNotIn("CODEX", self.relay("chat"))
        self.assertEqual(self.calls(), ["codex execute 1"])

    def test_invalid_approval_can_retry_review_only(self):
        self.relay("codex", TASK, case="bad_json", code=2)
        failure = json.loads(self.relay("log", "--json"))["events"][-1]
        self.assertEqual(failure["provider"], "claude")
        self.assertEqual(failure["error"], "provider_protocol")
        self.assertTrue(failure["request"])
        self.assertEqual(self.state()["phase"], "review")
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1", "claude review 1"])
        events = json.loads(self.relay("log", "--json"))["events"]
        self.assertEqual(events[-1]["kind"], "approved")
        self.assertNotEqual(failure["attempt"], events[-1]["attempt"])
        self.assertEqual(sum("run_ms" in e for e in events), 2)

    def test_test_command_cannot_change_patch(self):
        check = shlex.join([sys.executable, "-c", "open('mean.py','w').write('changed')"])
        out = self.relay("codex", TASK, "--check", check, code=2)
        self.assertIn("outside", out)
        self.assertIn("git diff", out)
        self.assertNotIn("--retry", out)
        self.assertEqual(self.calls(), ["codex execute 1"])


def negative_test(case, count):
    def test(self):
        log = self.relay("codex", TASK, case=case, code=2)
        self.assertNotIn("APPROVED", log)
        self.assertNotEqual(self.state()["phase"], "done")
        self.assertEqual(len(self.calls()), count)

    return test


for scenario in ["blocked", "writer_approval", "stage", "binary"]:
    setattr(Checkout, "test_" + scenario, negative_test(scenario, 1))
for scenario in [
    "empty",
    "duplicate",
    "truncated",
    "nonterminal",
    "code_only",
    "contradiction",
    "mutate",
    "blocked_review",
    "claude_error",
    "missing",
    "late",
    "noid",
]:
    setattr(Checkout, "test_" + scenario, negative_test(scenario, 2))


if __name__ == "__main__":
    unittest.main()
