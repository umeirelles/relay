"""Exercise provider events in memory and CLI boundaries with real subprocesses."""

import contextlib
import io
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from support import CLI, TASK, Sandbox, check

from relay.cli import parse
from relay.model import Job, Stop
from relay.providers.claude import Claude
from relay.providers.codex import Codex
from relay.providers.pair import Pair


class Arguments(unittest.TestCase):
    def test_same_provider_or_multiple_tasks_rejected(self):
        for extra in ("codex", "second task"):
            with self.subTest(extra=extra), patch.object(sys, "argv", ["relay", "codex", extra, TASK]):
                with (
                    contextlib.redirect_stderr(io.StringIO()) as err,
                    self.assertRaises(SystemExit) as ex,
                ):
                    parse()
                self.assertEqual(ex.exception.code, 2)
                self.assertIn("reviewer", err.getvalue())


class JobTransitions(unittest.TestCase):
    def setUp(self):
        self.job = Job(task=TASK, executor="codex", reviewer="claude", base=("commit", "main"))

    def test_interrupted_attempt_cannot_advance_or_be_replayed(self):
        writer = self.job.begin()
        paused = writer.pause("interrupted")
        self.assertEqual(self.job.round, 0)
        self.assertIsNone(self.job.pending)
        with self.assertRaisesRegex(Stop, "Stale"):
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
        empty = writer.handoff(writer.pending.id, writer.patch).begin()
        with self.assertRaisesRegex(Stop, "No patch"):
            empty.approve(empty.pending.id, "OK", empty.patch)
        reviewer = writer.handoff(writer.pending.id, "patch").begin()
        with self.assertRaisesRegex(Stop, "outside"):
            reviewer.approve(reviewer.pending.id, "OK", "changed")
        self.assertEqual(reviewer.approve(reviewer.pending.id, "OK", "patch").phase, "done")

    def test_resume_rejects_external_edits_even_with_an_answer(self):
        writer = self.job.begin()
        review = writer.handoff(writer.pending.id, "patch").begin()
        waiting = review.block(review.pending.id, "Use zero?", "patch")
        with self.assertRaisesRegex(Stop, "outside"):
            waiting.resume("user edits", answer="Yes")
        returned = review.handoff(review.pending.id, "patch").pause("Round limit")
        with self.assertRaisesRegex(Stop, "outside"):
            returned.resume("user edits")

    def test_failed_check_blocks_approval_and_reruns_on_the_same_patch(self):
        writer = replace(self.job, check=("verify",)).begin()
        checking = writer.handoff(writer.pending.id, "patch").begin()
        review = checking.checked(checking.pending.id, 1, "failed").begin()
        with self.assertRaisesRegex(Stop, "has not passed"):
            review.approve(review.pending.id, "OK", "patch")
        returned = review.handoff(review.pending.id, "patch").begin()
        self.assertEqual(returned.handoff(returned.pending.id, "patch").phase, "check")

    def test_pair_stops_when_a_session_is_unavailable(self):
        pair = Pair(self.job, Path(CLI), timeout=1, lease_fd=0)
        self.assertFalse(pair.members["codex"].is_alive())
        with self.assertRaisesRegex(Stop, "codex died"):
            pair.send("claude", "review")


class ProviderTurns(unittest.IsolatedAsyncioTestCase):
    # Feed native events to the real adapters. Only the transport and request ID are fixed.
    async def turn(self, adapter, *events):
        agent = adapter("reviewer", None, Path("."), 0, None)
        agent._session = "main"
        agent._process = SimpleNamespace(pid=1)
        agent.send = AsyncMock()
        agent.read = AsyncMock(side_effect=events)
        with patch("uuid.uuid4", return_value="request"):
            return await agent.turn("Review the patch")

    claude = dict(
        type="result",
        session_id="main",
        user_message_uuids=["request"],
        subtype="success",
        is_error=False,
        stop_reason="end_turn",
        result="Current reply",
    )

    async def test_claude_ignores_stale_results_and_accepts_the_matching_reply(self):
        text, receipt = await self.turn(
            Claude,
            dict(self.claude, session_id="other", result="Wrong session"),
            dict(self.claude, user_message_uuids=["old"], result="Stale reply"),
            dict(self.claude, user_message_uuids=["old"], is_error=True),
            self.claude,
        )
        self.assertEqual(text, "Current reply")
        self.assertEqual(receipt["request"], "request")

    async def test_claude_rejects_unverified_or_incomplete_replies(self):
        for change, reason in (
            (dict(user_message_uuids=None), "no message ID"),
            (dict(user_message_uuids=["old", "request"]), "ambiguous"),
            (dict(is_error=True), "unsuccessful"),
            (dict(stop_reason="tool_use"), "ended early"),
            (dict(stop_reason="max_tokens"), "ended early"),
            (dict(result=None), "Missing Claude final text"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(Stop, reason):
                await self.turn(Claude, {**self.claude, **change})

    start = dict(id="request", result=dict(turn=dict(id="turn")))
    item = dict(type="agentMessage", phase="final_answer", text="Current reply")
    final = dict(method="item/completed", params=dict(threadId="main", turnId="turn", item=item))
    done = dict(
        method="turn/completed", params=dict(threadId="main", turn=dict(id="turn", status="completed"))
    )

    async def test_codex_matches_early_events_to_the_parent_turn(self):
        child = dict(self.final["params"], threadId="child", item=dict(self.item, text="Child reply"))
        text, receipt = await self.turn(
            Codex,
            dict(self.final, params=dict(self.final["params"], turnId="old")),
            dict(self.final, params=child),
            dict(self.done, params=dict(self.done["params"], threadId="child")),
            self.final,
            self.done,
            self.start,
        )
        self.assertEqual(text, "Current reply")
        self.assertEqual(receipt["request"], "turn")

    async def test_codex_requires_one_final_answer_and_successful_completion(self):
        comment = dict(self.final["params"], item=dict(self.item, phase="commentary"))
        interrupted = dict(threadId="main", turn=dict(id="turn", status="interrupted"))
        for events, reason in (
            ((dict(self.final, params=comment), self.done), "no final answer"),
            ((self.final, self.final, self.done), "competing final answers"),
            ((self.final, dict(self.done, params=interrupted)), "interrupted"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(Stop, reason):
                await self.turn(Codex, self.start, *events)


class Checkout(Sandbox):
    def test_codex_fixes_a_failing_check_and_stops_at_approval(self):
        head = self.git("rev-parse", "HEAD")
        cmd = check("from mean import mean; assert mean([]) == 0; print('verified')")
        out = self.relay("codex", TASK, "--check", cmd)
        self.assertIn("APPROVED", out)
        self.assertEqual(
            self.calls(), ["codex execute 1", "claude review 1", "codex execute 2", "claude review 2"]
        )
        _, review, fix, final = self.prompts()
        self.assertIn("Implementation 1", review)
        self.assertIn("Could you return 0?", fix)
        self.assertIn("Implementation 2", final)
        self.assertIn("if xs else 0", final)
        for prompt in (review, fix):
            self.assertIn("User check exited 1", prompt)
            self.assertIn("ZeroDivisionError", prompt)
        self.assertIn("User check exited 0", final)
        self.assertIn("verified", final)
        self.assertNotIn("ZeroDivisionError", final)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse(self.git("diff", "--cached", "--name-only"))
        self.assertEqual(self.state().phase, "done")
        self.assertIn("already ended", self.relay("resume", code=2))
        self.assertEqual(len(self.calls()), 4)

    def test_changed_branch_stops_resume(self):
        self.relay("codex", TASK, "--rounds", "1", code=2)
        self.git("switch", "-q", "-c", "other")
        out = self.relay("resume", code=2)
        self.assertIn("branch", out)
        self.assertIn("git status", out)
        self.assertNotIn("relay resume", out)
        self.assertEqual(len(self.calls()), 2)

    def test_unconfirmed_sandbox_stops_before_writer(self):
        self.assertIn("sandbox", self.relay("claude", TASK, case="writable", code=2))
        failure = self.events()[-1]
        self.assertEqual(failure["provider"], "codex")
        self.assertEqual(failure["error"], "provider_startup")
        self.assertEqual(failure["sessions"][0]["provider"], "claude")
        self.assertEqual(self.calls(), [])

    def test_abandon_does_not_delete_files_or_repeat_work(self):
        self.relay("claude", TASK, case="blocked_review", code=2)
        before = (self.repo / "mean.py").read_text()
        self.assertIn("Unfinished job", self.relay("codex", TASK, code=2))
        self.relay("abandon")
        self.assertIn("already ended", self.relay("resume", code=2))
        self.assertEqual(self.state().phase, "abandoned")
        self.assertEqual(before, (self.repo / "mean.py").read_text())
        self.assertEqual(self.calls(), ["claude execute 1", "codex review 1"])

    def test_user_edits_are_preserved(self):
        (self.repo / "pending").write_text("keep")
        self.assertIn("clean checkout", self.relay("codex", TASK, code=2))
        self.assertEqual(self.calls(), [])
        self.assertEqual((self.repo / "pending").read_text(), "keep")

    def test_signed_out_reviewer(self):
        out = self.relay("codex", TASK, case="signed_out", code=2)
        self.assertIn("claude auth login", out)
        self.assertFalse(self.calls())

    def test_failed_cli(self):
        self.assertIn("code 7", self.relay("codex", TASK, case="fail", code=2))
        failure = self.events()[-1]
        self.assertEqual((failure["error"], failure["exit_code"]), ("provider_exit", 7))
        self.assertEqual(self.calls(), ["codex execute 1"])

    def test_timeout(self):
        self.assertIn("timed out", self.relay("codex", TASK, "--timeout", "1", case="timeout", code=2))
        events = self.events()
        failure = events[-1]
        self.assertEqual(failure["error"], "provider_timeout")
        self.assertEqual(failure["level"], "ERROR")
        self.assertEqual(failure["provider"], "codex")
        sessions = next(e["sessions"] for e in events if e["kind"] == "connected")
        self.assertEqual(
            failure["session"], next(s["session"] for s in sessions if s["provider"] == "codex")
        )
        self.assertEqual(failure["attempt"], events[-2]["attempt"])
        self.assertTrue(failure["request"])
        self.assertGreaterEqual(failure["duration_ms"], 900)
        self.assertGreater(failure["pid"], 0)
        self.assertNotIn("CODEX", self.relay("chat"))
        self.assertEqual(self.calls(), ["codex execute 1"])

    def test_check_cannot_change_patch(self):
        cmd = check("open('mean.py','w').write('changed')")
        out = self.relay("codex", TASK, "--check", cmd, code=2)
        self.assertIn("outside", out)
        self.assertIn("git diff", out)
        self.assertNotIn("--retry", out)
        self.assertEqual(self.calls(), ["codex execute 1"])
