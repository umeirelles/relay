"""Check control lines directly and follow conversations through both offline CLIs."""

import json
import os
import unittest

from support import TASK, Sandbox, check

from relay.conversation import Signal, parse_reply
from relay.model import Stop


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
            "I would call this APPROVED in prose.",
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
        for value, reason in (
            ("", "Empty reply"),
            (None, "Invalid agent reply"),
            ({"signal": "APPROVED"}, "Invalid agent reply"),
            ("APPROVED\nHANDOFF", "Multiple control lines"),
            ("FAILED\nAPPROVED", "Multiple control lines"),
            ("APPROVED\nAPPROVED", "Multiple control lines"),
            ("~~~text\nAPPROVED", "unfinished code block"),
            ("Example output\n```\nAPPROVED", "unfinished code block"),
            ("BLOCKED", "Missing message"),
            ("HANDOFF", "Missing message"),
            ("FAILED", "Missing message"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(Stop, reason):
                parse_reply("reviewer", value)
        with self.assertRaisesRegex(Stop, "Only the reviewer"):
            parse_reply("executor", "Looks good.\nAPPROVED")


class Conversation(Sandbox):
    def test_question_before_edits_and_clean_handoff(self):
        self.relay("claude", "codex", TASK, case="talk")
        self.assertEqual(
            self.calls(), ["claude execute 1", "codex review 1", "claude execute 2", "codex review 2"]
        )
        first, question, reply, review = self.prompts()
        self.assertIn(TASK, first)
        self.assertIn(TASK, question)
        self.assertNotIn("diff --git", question)
        self.assertIn(
            "What should we do for the empty list?\n\nI think 0 fits here. Você concorda?", question
        )
        self.assertEqual(reply, "From codex\nYes, return 0 for an empty list.\nKeep the public name.")
        self.assertNotIn(TASK, review)
        self.assertNotIn("Você concorda?", review)
        self.assertIn("if xs else 0", review)
        self.assertIn("diff --git a/new file.md", review)
        self.assertIn("deleted file mode", review)
        self.assertFalse(any(p.suffix in (".json", ".md", ".diff") for p in self.home.rglob("*")))
        transcript = self.relay("chat")
        self.assertIn("Você concorda?", transcript)
        self.assertEqual(transcript.count("HANDOFF"), 3)
        self.assertEqual(transcript.count("APPROVED"), 1)
        self.assertNotIn("diff --git", transcript)
        self.assertNotIn("session_id", transcript)

    def test_discussion_keeps_sessions_and_sends_unchanged_evidence_once(self):
        cmd = check("open('.git/check-calls','a').write('x'); print('verified once')")
        self.relay("codex", TASK, "--check", cmd, case="debate")
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "x")
        prompts = self.prompts()
        self.assertEqual([i for i, p in enumerate(prompts) if "diff --git" in p], [1])
        for prompt in prompts[2::2]:
            self.assertIn("Could you return 0?", prompt)
        for prompt in prompts[3::2]:
            self.assertIn("existing guard", prompt)
        self.assertEqual(sum(p.count("verified once") for p in prompts), 1)
        self.assertIn("You're right", self.relay("chat"))
        log = json.loads(self.relay("log", "--json"))
        self.assertEqual(log["status"], "APPROVED")
        self.assertEqual(log["handoffs"], 5)
        for provider in ("codex", "claude"):
            turns = [e for e in log["events"] if e.get("provider") == provider and "request" in e]
            self.assertEqual(len(turns), 3)
            self.assertEqual(len({t["session"] for t in turns}), 1)
            self.assertEqual(len({t["request"] for t in turns}), 3)
            self.assertEqual(len({t["pid"] for t in turns}), 1)
            with self.assertRaises(ProcessLookupError):
                os.kill(turns[0]["pid"], 0)

    def test_patch_changes_and_resume_both_require_a_fresh_check(self):
        cmd = check("open('.git/check-calls','a').write('x')")
        out = self.relay("codex", TASK, "--check", cmd, "--rounds", "2", case="three", code=2)
        self.assertIn("Round limit", out)
        self.assertEqual(len(self.calls()), 4)
        original = self.state()
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "xx")
        self.relay("resume", case="three")
        resumed = self.state()
        self.assertEqual(resumed.id, original.id)
        self.assertEqual(resumed.patch, original.patch)
        self.assertEqual(resumed.phase, "done")
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "xxx")

    def test_failure_is_an_acknowledged_stop(self):
        self.relay("codex", TASK, case="failed_writer", code=2)
        self.assertIsNone(self.state().pending)
        self.assertTrue(self.state().paused)
        self.assertEqual(self.calls(), ["codex execute 1"])
        self.assertIn("disk space", self.relay("status"))
        self.assertIn("FAILED", self.relay("chat"))
        self.relay("resume", case="valid")
        self.assertIn("disk space", self.prompts()[1])
        self.assertIn("return 0", self.prompts()[1])
        self.assertEqual(self.calls(), ["codex execute 1", "codex execute 2", "claude review 2"])

    def test_reviewer_failure_does_not_rerun_writer(self):
        out = self.relay("claude", TASK, case="failed_reviewer", code=2)
        self.assertIn("codex reported a failure", out)
        self.assertEqual(self.state().phase, "review")
        self.assertIsNone(self.state().pending)
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["claude execute 1", "codex review 1", "codex review 1"])
        self.assertIn("could not read the fixture", self.prompts()[-1])

    def test_one_decision_reaches_both_roles_in_order(self):
        self.relay("codex", TASK, case="question", code=2)
        self.assertIn("Need a decision", self.relay("status"))
        self.assertIn("--answer", self.relay("resume", code=2))
        self.assertEqual(self.calls(), ["codex execute 1"])
        self.relay("resume", "--answer", "Use zero.", case="question")
        self.assertEqual(self.calls(), ["codex execute 1", "codex execute 2", "claude review 2"])
        for prompt in self.prompts()[1:]:
            self.assertEqual(prompt.count("Use zero."), 1)
        chat = self.relay("chat")
        self.assertEqual(chat.count("Use zero."), 1)
        self.assertLess(chat.index("Need a decision"), chat.index("Use zero."))
        self.assertLess(chat.index("Use zero."), chat.index("Implementation 2"))

    def test_rejected_reply_is_never_forwarded(self):
        out = self.relay("codex", TASK, case="contradiction", code=2)
        self.assertIn("Multiple control lines", out)
        self.assertEqual(self.state().phase, "review")
        self.assertNotIn("Please stop.", self.relay("chat"))
        self.relay("resume", case="valid")
        self.assertEqual(self.calls(), ["codex execute 1", "claude review 1", "claude review 1"])
        self.assertNotIn("Please stop.", self.prompts()[-1])
        self.assertEqual(self.relay("chat").count("APPROVED"), 1)
