"""Follow natural exchanges through both native protocols and the durable transcript."""

import json
import shlex
import sys
import unittest

from support import TASK, Sandbox

from relay.conversation import Signal, parse_reply
from relay.model import Stop


def check(code):
    return shlex.join([sys.executable, "-I", "-c", code])


class Footer(unittest.TestCase):
    def test_one_line_is_enough_for_approval(self):
        self.assertEqual(
            parse_reply("reviewer", "APPROVED\r\n"), dict(signal=Signal.APPROVED, message="")
        )

    def test_prose_is_preserved(self):
        text = "  Is this APPROVED by the user?\r\n\r\n• Não sei.\r\n    return 0"
        reply = parse_reply("executor", text + "\r\nHANDOFF\r\n")
        self.assertEqual(reply["message"], text)
        self.assertEqual(reply["signal"], Signal.HANDOFF)

    def test_fenced_examples_are_data(self):
        text = "The command can print\n~~~text\nAPPROVED\n~~~\nWhat do you think?"
        self.assertEqual(parse_reply("reviewer", text + "\nHANDOFF")["message"], text)

    def test_ordinary_text_never_needs_a_footer(self):
        for raw in (
            "approved",
            "It looks APPROVED",
            "   APPROVED",
            "APPROVED\nAnything else?",
            "> APPROVED",
            "OK\n**APPROVED**",
            "Olá!\n\n    return 0\n",
            "How about this?",
        ):
            for role in ("executor", "reviewer"):
                self.assertEqual(parse_reply(role, raw), dict(signal="HANDOFF", message=raw))

    def test_invalid_signals_never_approve(self):
        tests = [
            "",
            None,
            {"signal": "APPROVED"},
            "APPROVED\nHANDOFF",
            "FAILED\nAPPROVED",
            "~~~text\nAPPROVED",
            "BLOCKED",
            "HANDOFF",
            "FAILED",
        ]
        for value in tests:
            with self.subTest(value=value), self.assertRaises(Stop):
                parse_reply("reviewer", value)
        with self.assertRaises(Stop):
            parse_reply("executor", "Looks good.\nAPPROVED")


class Conversation(Sandbox):
    def prompts(self):
        return [
            json.loads(line)["text"] for line in (self.repo / ".git/prompts").read_text().splitlines()
        ]

    def test_question_before_edits_and_clean_handoff(self):
        self.relay("claude", "codex", TASK, case="talk")
        self.assertEqual(
            self.calls(), ["claude execute 1", "codex review 1", "claude execute 2", "codex review 2"]
        )
        first, question, reply, review = self.prompts()
        self.assertIn(TASK, first)
        self.assertIn(TASK, question)
        self.assertIn(
            "What should we do for the empty list?\n\nI think 0 fits here. Você concorda?", question
        )
        self.assertEqual(reply, "From codex\nYes, return 0 for an empty list.\nKeep the public name.")
        self.assertNotIn(TASK, review)
        self.assertNotIn("Você concorda?", review)
        self.assertIn("if xs else 0", review)
        self.assertFalse((self.job() / "001/changes.diff").exists())
        self.assertNotIn("issues", self.state())
        transcript = self.relay("chat")
        self.assertIn("Você concorda?", transcript)
        self.assertEqual(transcript.count("HANDOFF"), 3)
        self.assertEqual(transcript.count("APPROVED"), 1)
        self.assertNotIn("diff --git", transcript)
        self.assertNotIn("session_id", transcript)
        self.assertEqual(len(self.calls()), 4)

    def test_unchanged_code_can_be_discussed_and_approved(self):
        self.relay("codex", "claude", TASK, case="debate")
        self.assertEqual(self.state()["phase"], "done")
        self.assertEqual(len(self.calls()), 6)
        self.assertEqual(sum("diff --git" in p for p in self.prompts()), 1)
        self.assertIn("You're right", self.relay("chat"))

    def test_same_passing_check_runs_once_while_agents_discuss(self):
        cmd = check("open('.git/check-calls','a').write('x');print('verified once')")
        self.relay("codex", TASK, "--check", cmd, case="debate")
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "x")
        self.assertEqual(sum(p.count("verified once") for p in self.prompts()), 1)
        self.assertEqual(len(self.calls()), 6)
        self.assertEqual(self.state()["phase"], "done")

    def test_resume_rechecks_an_unchanged_submission(self):
        cmd = check("open('.git/check-calls','a').write('x')")
        self.relay("codex", TASK, "--check", cmd, "--rounds", "2", case="three", code=2)
        original = self.state()["patch"]
        self.relay("resume", case="three")
        self.assertEqual(self.state()["patch"], original)
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "xxx")

    def test_failing_check_permits_discussion_and_prevents_approval(self):
        out = self.relay(
            "claude",
            TASK,
            "--check",
            check("raise SystemExit(3)"),
            "--rounds",
            "2",
            case="valid",
            code=2,
        )
        self.assertIn("Approval withheld", out)
        self.assertEqual(
            self.calls(), ["claude execute 1", "codex review 1", "claude execute 2", "codex review 2"]
        )
        self.assertEqual(self.state()["phase"], "execute")
        self.assertNotIn("APPROVED", self.relay("chat"))
        prompts = self.prompts()
        self.assertTrue(all("User check exited 3" in prompt for prompt in prompts[1:]))

    def test_changed_patch_invalidates_a_pass(self):
        cmd = check("open('.git/check-calls','a').write('x')")
        self.relay("claude", TASK, "--check", cmd, case="normal")
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "xx")

    def test_no_diagnostic_copies_on_the_handoff_path(self):
        self.relay("codex", TASK)
        self.assertFalse(any(p.suffix in (".json", ".md", ".diff") for p in self.job().rglob("*")))
        self.assertIn("empty list", self.relay("chat"))

    def test_blocked_or_aborted_review_does_not_hide_user_changes(self):
        self.relay("codex", TASK, case="blocked_review", code=2)
        (self.repo / "mean.py").write_text("new changes")
        self.assertIn("outside", self.relay("resume", "--answer", "Continue", code=2))
        self.assertEqual(self.state()["phase"], "blocked")
        self.assertEqual(len(self.calls()), 2)

    def test_same_provider_or_multiple_tasks_rejected(self):
        for extra in ("codex", "second task"):
            self.relay("codex", extra, TASK, code=2)
        self.assertEqual(self.calls(), [])

    def test_failure_is_an_acknowledged_stop(self):
        self.relay("codex", TASK, case="failed_writer", code=2)
        self.assertIsNone(self.state()["pending"])
        self.assertTrue(self.state()["paused"])
        self.assertEqual(self.calls(), ["codex execute 1"])
        self.assertIn("disk space", self.relay("status"))
        self.assertIn("FAILED", self.relay("chat"))
        self.relay("resume", case="valid")
        self.assertIn("disk space", self.prompts()[1])
        self.assertIn("return 0", self.prompts()[1])
        self.assertEqual(self.calls(), ["codex execute 1", "codex execute 2", "claude review 2"])

    def test_reviewer_failure_does_not_rerun_writer(self):
        self.relay("claude", TASK, case="failed_reviewer", code=2)
        self.assertEqual(self.state()["phase"], "review")
        self.assertIsNone(self.state()["pending"])
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["claude execute 1", "codex review 1", "codex review 1"])

    def test_decision_enters_chat_once(self):
        self.relay("codex", TASK, case="question", code=2)
        self.relay("resume", "--answer", "Use zero.", case="question")
        chat = self.relay("chat")
        self.assertEqual(chat.count("Use zero."), 1)
        self.assertLess(chat.index("Need a decision"), chat.index("Use zero."))
        self.assertLess(chat.index("Use zero."), chat.index("Implementation 2"))

    def test_commentary_is_not_an_answer(self):
        self.assertIn("no final answer", self.relay("claude", TASK, case="commentary", code=2))
        self.assertNotIn("APPROVED", self.relay("chat"))

    def test_rejected_reply_is_never_forwarded(self):
        self.relay("codex", TASK, case="contradiction", code=2)
        self.assertNotIn("Please stop.", self.relay("chat"))
        self.relay("resume", case="valid")
        self.assertNotIn("Please stop.", self.prompts()[-1])
        self.assertEqual(self.relay("chat").count("APPROVED"), 1)

    def test_ambiguous_final_messages_do_not_approve(self):
        self.assertIn("competing final answers", self.relay("claude", TASK, case="two_finals", code=2))
        self.assertNotIn("APPROVED", self.relay("chat"))
