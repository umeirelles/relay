"""Native hook requests are scripted. No credentials, models or terminal emulator required."""

import os
import tempfile
import unittest
from pathlib import Path

from relay import Stop, diagnostics
from relay.link import Picker, choose
from relay.providers.hooks import event
from relay.providers.linked import LinkedPair
from relay.providers.registry import Selection, SessionKey, SessionRegistry


class SelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.registry = self.enterContext(SessionRegistry(Path(tmp)))
        for name in ("A1", "A2", "B1", "B2", "B3"):
            self.assertIn(name, self.send(name, "SessionStart")["systemMessage"])

    def send(self, name, kind, req="1", **extra):
        agent = "codex" if name.startswith("B") else "claude"
        return event(
            self.registry,
            SessionKey(agent, "private-" + name, os.getpid()),
            dict(
                session_id="private-" + name, hook_event_name=kind, turn_id=req, prompt_id=req, **extra
            ),
        )

    def test_diagnostics_are_bounded_and_follow_transaction_rollback(self):
        db = self.registry._db
        with db:
            for i in range(205):
                diagnostics.record(db, f"event {i}")
        with self.assertRaises(ValueError), db:
            diagnostics.record(db, "rolled back")
            raise ValueError()
        events = [r[0] for r in db.execute("SELECT event FROM diagnostics ORDER BY id")]
        self.assertEqual(events, [f"event {i}" for i in range(5, 205)])

    def test_exact_selection_and_invalid_sets(self):
        for names in (["A1"], ["B1", "A1", "A2"], [], ["B1", "B1"], ["A9", "B2"]):
            with self.subTest(names=names), self.assertRaises(Stop):
                choose(self.registry.sessions(), names)
        members = choose(self.registry.sessions(), ["a2", "b2"])
        self.assertEqual(members.writer.native, "private-B2")
        self.assertEqual(members.reviewer.native, "private-A2")

    def test_picker_requires_two_choices_in_order_in_all_pairings(self):
        sessions = self.registry.sessions()
        for review, work in [("A2", "B3"), ("B2", "A1"), ("A1", "A2"), ("B2", "B1")]:
            menu = Picker(review.lower())
            states = {review: "ready", work: "ready"}
            menu.refresh(sessions, states)
            self.assertIsNone(menu.press("enter"))
            menu.refresh(sessions, states)
            self.assertEqual(list(menu.options), [work])
            self.assertIsNone(menu.press("y"))
            self.assertIsNone(menu.press("enter"))
            self.assertEqual(menu.press("y"), choose(sessions, [review, work]))
            self.assertNotIn("private-", menu.render(sessions, states))

    def test_picker_rechecks_both_choices_as_chats_change(self):
        sessions = self.registry.sessions()
        menu = Picker(None)
        states = dict(A1="working", A2="ready", B2="ready", B3="blocked")
        for _ in range(2):
            menu.refresh(sessions, states)
            menu.press("enter")
        self.assertEqual([s.label for s in menu.selected], ["A2", "B2"])
        states["B2"] = "working"
        menu.refresh(sessions, states)
        self.assertIsNone(menu.press("y"))
        self.assertEqual([s.label for s in menu.selected], ["A2"])
        menu.refresh(sessions, {})
        self.assertFalse(menu.selected)
        self.assertFalse(menu.options)

    def test_busy_closed_and_stale_sessions(self):
        self.send("A1", "UserPromptSubmit", prompt="private content")
        self.send("A1", "Stop", "older", last_assistant_message="stale")
        self.send("B1", "SessionEnd")
        self.registry.register(SessionKey("codex", "private-B2", 0))
        for names in (["A1", "B3"], ["A2", "B1"], ["A2", "B2"]):
            with self.assertRaises(Stop):
                choose(self.registry.sessions(), names)
        self.send("A1", "Stop", last_assistant_message="private reply")
        self.assertEqual(self.registry.sessions()["A1"].state, "idle")

    def assert_link_held(self):
        with self.assertRaisesRegex(Stop, "Timed out"):
            self.registry.reply(0.01)
        self.assertEqual(sum(s.state == "linked" for s in self.registry.sessions().values()), 2)
        self.assertEqual(self.registry._db.execute("SELECT phase FROM link").fetchone()[0], "paused")

    def test_unexpected_input_pauses_but_session_end_closes_pair(self):
        sessions = self.registry.sessions()
        writer, reviewer = sessions["A2"], sessions["B2"]
        self.registry.attach(Selection(writer, reviewer))
        with self.assertRaisesRegex(Stop, "already has a linked pair"):
            self.registry.attach(Selection(sessions["A1"], sessions["B3"]))
        self.assertEqual(self.send(reviewer.label, "UserPromptSubmit", prompt="first task"), {})
        self.assertEqual(self.send(writer.label, "UserPromptSubmit", prompt="user input"), {})
        self.assert_link_held()
        self.send("A2", "Stop", last_assistant_message="late")
        self.registry.detach()
        self.assertEqual(self.registry.sessions()["B2"].state, "working")
        self.send("B2", "Stop", last_assistant_message="manual response")
        self.registry.attach(Selection(writer, reviewer))
        self.send("A1", "SessionEnd")
        self.assertEqual(self.registry.sessions()["A2"].state, "linked")
        self.send("A2", "SessionEnd")
        with self.assertRaisesRegex(Stop, "closed or changed"):
            self.registry.reply(1)

    def test_side_conversations_stay_private_in_each_role_pairing(self):
        for review, work in [("B1", "A1"), ("A1", "B1"), ("A1", "A2"), ("B1", "B2")]:
            for writer_first in (False, True):
                with self.subTest(review=review, work=work, writer_first=writer_first):
                    pair = choose(self.registry.sessions(), [review, work])
                    self.registry.attach(pair)
                    self.send(work, "UserPromptSubmit", "w", prompt="start")
                    self.send(review, "UserPromptSubmit", "r1", prompt="side question")
                    self.send(review, "Stop", "r1", last_assistant_message="first answer")
                    self.assertEqual(self.registry.latest_guidance(), "first answer")
                    self.send(review, "UserPromptSubmit", "r2", prompt="another question")
                    self.send(review, "Stop", "r1", last_assistant_message="stale")
                    self.assertIsNone(self.registry.latest_guidance())
                    if writer_first:
                        self.send(work, "Stop", "w", last_assistant_message="report")
                    self.send(review, "Stop", "r2", last_assistant_message="private answer")
                    if not writer_first:
                        self.assertEqual(self.registry.latest_guidance(), "private answer")
                        self.send(work, "Stop", "w", last_assistant_message="report")
                    self.assertEqual(self.registry.reply(1), (pair.writer, "report"))
                    self.assertIsNone(self.registry.latest_guidance())
                    self.registry.dispatch(pair.reviewer, "report")
                    self.send(review, "UserPromptSubmit", "r3", prompt="report")
                    self.send(review, "Stop", "r3", last_assistant_message="correction")
                    self.assertEqual(self.registry.reply(1), (pair.reviewer, "correction"))
                    self.registry.detach()

    def test_follow_up_while_codex_queue_is_pending_does_not_claim_the_queued_turn(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        self.registry.attach(pair, native_prompt=False)
        self.registry.dispatch(pair.reviewer, "opening")
        self.send("B1", "UserPromptSubmit", "manual", prompt="new requirement")
        self.send("B1", "Stop", "manual", last_assistant_message="first")
        with self.assertRaisesRegex(Stop, "Timed out"):
            self.registry.reply(0.01)
        self.send("B1", "UserPromptSubmit", "queued", prompt="opening")
        self.send("B1", "Stop", "queued", last_assistant_message="second")
        self.assertEqual(self.registry.reply(1), (pair.reviewer, "second"))

    def test_send_now_without_an_inbox_keeps_a_blocked_reply_private(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        link = LinkedPair(self.registry, pair, None)
        self.registry.attach(pair)
        self.send("A1", "UserPromptSubmit", "work", prompt="build")
        self.send("B1", "UserPromptSubmit", "review", prompt="new note")
        self.send("B1", "Stop", "review", last_assistant_message="new guidance")
        log = []
        self.assertFalse(link._send_now(log.append))
        self.assertEqual(self.registry.latest_guidance(), "new guidance")
        self.send("A1", "Stop", "work", last_assistant_message="finished")
        self.assertFalse(self.registry.dispatch(pair.writer, "new guidance", now=True))
        self.assertEqual(self.registry.reply(1), (pair.writer, "finished"))

    def test_old_turn_can_finish_before_cli_accepts_send_now(self):
        pair = choose(self.registry.sessions(), ["B1", "B3"])
        self.registry.attach(pair)
        self.send("B3", "UserPromptSubmit", "work", prompt="build")
        self.send("B1", "UserPromptSubmit", "review", prompt="new note")
        self.send("B1", "Stop", "review", last_assistant_message="new guidance")
        self.assertFalse(self.registry.dispatch(pair.writer, "obsolete", now=True))
        self.assertTrue(self.registry.dispatch(pair.writer, "new guidance", now=True))
        self.assertFalse(self.registry.dispatch(pair.writer, "new guidance", now=True))
        self.send("B3", "Stop", "work", last_assistant_message="first report")
        self.send("B3", "UserPromptSubmit", "next", prompt="new guidance")
        self.send("B3", "Stop", "next", last_assistant_message="follow up")
        self.assertEqual(self.registry.reply(1), (pair.writer, "first report\n\nfollow up"))

    def test_private_question_during_dispatch_keeps_the_original_report(self):
        pair = choose(self.registry.sessions(), ["A1", "B1"])
        self.registry.attach(pair)
        self.send("B1", "UserPromptSubmit", "work", prompt="start")
        self.send("B1", "Stop", "work", last_assistant_message="report")
        sender, body = self.registry.reply(1)
        self.send("A1", "UserPromptSubmit", "review", prompt="one more thing")
        self.assertFalse(self.registry.pause(sender, body))
        self.assertFalse(self.registry.dispatch(pair.reviewer, body))
        self.send("A1", "Stop", "review", last_assistant_message="a correction")
        self.assertEqual(self.registry.reply(1), (pair.writer, "report"))
        self.registry.detach()
        self.registry.attach(pair)
        self.send("B1", "UserPromptSubmit", "fresh", prompt="start fresh")
        self.send("B1", "Stop", "fresh", last_assistant_message="new")
        self.assertEqual(self.registry.reply(1), (pair.writer, "new"))

    def test_private_pause_never_leaks_into_the_review(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        self.registry.attach(pair)
        self.send("A1", "UserPromptSubmit", "work", prompt="start")
        self.send("B1", "UserPromptSubmit", "one", prompt="follow up")
        self.send("B1", "Stop", "one", last_assistant_message="private\nRELAY_PAUSE")
        self.send("B1", "UserPromptSubmit", "two", prompt="another")
        self.send("B1", "Stop", "two", last_assistant_message="also private")
        self.send("A1", "Stop", "work", last_assistant_message="report")
        sender, reply = self.registry.reply(1)
        self.assertEqual((sender, reply), (pair.writer, "report"))
        self.assertIsNone(self.registry.latest_guidance())

    def test_first_prompt_stays_local_and_does_not_change_tool_permissions(self):
        sessions = self.registry.sessions()
        self.registry.attach(Selection(sessions["A1"], sessions["B2"]))
        self.assertEqual(self.send("B2", "UserPromptSubmit", prompt="start here"), {})
        for name in ("B2", "A1"):
            self.assertEqual(self.send(name, "PreToolUse"), {})
        self.send("B2", "Stop", last_assistant_message="just my reply")
        self.assertEqual(self.registry.reply(1), (sessions["B2"], "just my reply"))

    def test_unexpected_prompt_stays_local_and_the_pair_can_resume(self):
        sessions = self.registry.sessions()
        pair = Selection(sessions["B2"], sessions["A1"])
        self.registry.attach(pair)
        self.send("A1", "UserPromptSubmit", prompt="plan")
        self.send("A1", "Stop", last_assistant_message="private")
        self.registry.dispatch(pair.writer, "private")
        self.assertEqual(self.send("B2", "UserPromptSubmit", prompt="unrelated"), {})
        self.assert_link_held()
        self.send("B2", "Stop", last_assistant_message="private response")
        self.assert_link_held()
        self.send("B2", "UserPromptSubmit", "new", prompt="continue")
        self.send("B2", "Stop", "new", last_assistant_message="new report")
        self.assertEqual(self.registry.reply(1), (pair.writer, "new report"))

    def test_interrupting_a_private_question_does_not_drop_the_report(self):
        pair = choose(self.registry.sessions(), ["A1", "B1"])
        self.registry.attach(pair)
        self.send("B1", "UserPromptSubmit", "work", prompt="implement")
        self.send("A1", "UserPromptSubmit", "private", prompt="my question")
        self.send("B1", "Stop", "work", last_assistant_message="report")
        self.send("A1", "Interrupt", "private")
        self.assertEqual(self.registry.reply(1), (pair.writer, "report"))

    def test_notification_cannot_initiate_a_conversation(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        self.registry.attach(pair)
        self.assertEqual(self.send("A1", "UserPromptSubmit", prompt="<task-notification>"), {})
        self.assert_link_held()

    def test_duplicate_session_start_keeps_the_same_chat_and_request(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        self.registry.attach(pair)
        for member in pair.members:
            self.send(member.label, "UserPromptSubmit", "current", prompt="work")
            self.send(member.label, "SessionStart", source="resume")
            self.send(member.label, "Stop", "current", last_assistant_message="finished")
            self.assertEqual(self.registry.reply(1), (member, "finished"))
            self.assertTrue(self.registry.pause(member, "finished"))

    def test_claude_background_notifications_preserve_the_active_turn(self):
        for reviewer in ("codex", "claude"):
            with self.subTest(reviewer=reviewer):
                pair = choose(
                    self.registry.sessions(), ["B1", "A1"] if reviewer == "codex" else ["A1", "B1"]
                )
                self.registry.attach(pair)
                self.send("A1", "UserPromptSubmit", "work", prompt="check the fixes")
                self.send("A1", "SessionStart", source="compact")
                for task in range(3):
                    notice = f"<task-notification>\n<task-id>{task}</task-id>\n</task-notification>"
                    self.send("A1", "UserPromptSubmit", "work", prompt=notice)
                with self.assertRaisesRegex(Stop, "Timed out"):
                    self.registry.reply(0.01)
                self.send("A1", "Stop", "work", last_assistant_message="verified")
                sender, reply = self.registry.reply(1)
                self.assertEqual((sender.label, reply), ("A1", "verified"))
                self.registry.detach()

    def test_claude_notice_with_updated_prompt_id_preserves_active_turn(self):
        notice = "<task-notification>\n<task-id>job1</task-id>\n</task-notification>"
        for ids in (["B1", "A1"], ["A1", "B1"]):
            for final_id in ("initial", "updated"):
                with self.subTest(ids=ids, final_id=final_id):
                    pair = choose(self.registry.sessions(), ids)
                    self.registry.attach(pair)
                    self.send("A1", "UserPromptSubmit", "initial", prompt="work")
                    if pair.writer.label == "A1":
                        self.send("B1", "UserPromptSubmit", "q", prompt="question")
                        self.send("B1", "Stop", "q", last_assistant_message="private")
                    self.send("A1", "UserPromptSubmit", "updated", prompt=notice)
                    self.send("A1", "Stop", "stale", last_assistant_message="ignored")
                    self.send("A1", "Stop", final_id, last_assistant_message="report")
                    self.send("A1", "Stop", "updated", last_assistant_message="duplicate")
                    sender, text = self.registry.reply(1)
                    self.assertEqual((sender.label, text), ("A1", "report"))
                    self.assertIsNone(self.registry.latest_guidance())
                    self.registry.detach()

    def test_claude_rejoins_only_the_background_task_reported_by_stop(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        self.registry.attach(pair)
        self.send("A1", "UserPromptSubmit", "work", prompt="run tests")
        self.send(
            "A1",
            "Stop",
            "work",
            last_assistant_message="still testing",
            background_tasks=[{"id": "job1", "status": "running"}],
        )
        self.send("A1", "Stop", "work", last_assistant_message="duplicate")
        with self.assertRaisesRegex(Stop, "Timed out"):
            self.registry.reply(0.01)
        notice = "<task-notification>\n<task-id>job1</task-id>\n</task-notification>"
        self.send("A1", "UserPromptSubmit", "next", prompt=notice)
        self.send("A1", "Stop", "work", last_assistant_message="stale")
        self.send("A1", "Stop", "next", last_assistant_message="tests passed")
        self.assertEqual(self.registry.reply(1), (pair.writer, "tests passed"))
        self.send("A1", "UserPromptSubmit", "replay", prompt=notice)
        self.assert_link_held()

    def test_an_unrelated_background_notification_cannot_take_over_a_turn(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        self.registry.attach(pair)
        self.send("A1", "UserPromptSubmit", "work", prompt="run tests")
        self.send("A1", "Stop", "work", background_tasks=[{"id": "job1", "status": "running"}])
        notice = "<task-notification>\n<task-id>job2</task-id>\n</task-notification>"
        self.send("A1", "UserPromptSubmit", "other", prompt=notice)
        self.send("A1", "Stop", "other", last_assistant_message="unrelated reply")
        self.assert_link_held()

    def test_successful_stop_without_text_pauses_and_accepts_a_new_prompt(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        self.registry.attach(pair)
        for i, data in enumerate(
            [
                {},
                {"last_assistant_message": None},
                {"last_assistant_message": ""},
                {"last_assistant_message": " \n"},
            ]
        ):
            with self.subTest(data=data):
                self.send("B1", "UserPromptSubmit", f"r{i}", prompt="👍")
                self.send("B1", "Stop", f"r{i}", **data)
                sender, reply = self.registry.reply(1)
                self.assertIsNone(reply)
                self.assertTrue(self.registry.pause(sender, reply))
        self.send("A1", "UserPromptSubmit", "new", prompt="continue")
        self.send("A1", "Stop", "new", last_assistant_message="ready for review")
        self.assertEqual(self.registry.reply(1), (pair.writer, "ready for review"))

    def test_incomplete_turns_never_cross_the_link(self):
        pair = choose(self.registry.sessions(), ["B1", "A1"])
        for kind, data in [
            ("Interrupt", {}),
            ("StopFailure", {}),
            ("Stop", {"last_assistant_message": ["invalid"]}),
            ("Stop", {"last_assistant_message": "still working", "background_tasks": ["job"]}),
        ]:
            with self.subTest(kind=kind, data=data):
                self.registry.attach(pair)
                self.send("A1", "UserPromptSubmit", prompt="start")
                self.assertEqual(self.send("A1", kind, **data), {})
                self.assert_link_held()
                self.registry.detach()

    def test_handoff_cannot_target_an_unselected_session(self):
        sessions = self.registry.sessions()
        writer, reviewer = sessions["A1"], sessions["B2"]
        self.registry.attach(Selection(writer, reviewer))
        self.assertEqual(self.send(writer.label, "UserPromptSubmit", prompt="first task"), {})
        self.send("A1", "Stop", last_assistant_message="ready")
        with self.assertRaises(Stop):
            self.registry.dispatch(sessions["B3"], "private review")
        self.registry.dispatch(reviewer, "private review")

    def test_cli_message_reserves_the_first_turn_for_the_reviewer(self):
        sessions = self.registry.sessions()
        writer, reviewer = sessions["A1"], sessions["B2"]
        self.registry.attach(Selection(writer, reviewer), native_prompt=False)
        with self.assertRaises(Stop):
            self.registry.dispatch(writer, "private review")
        self.registry.dispatch(reviewer, "private review")

    def test_session_that_loads_hooks_late_can_be_selected_when_idle(self):
        msg = self.send("A3", "UserPromptSubmit", prompt="earlier conversation")
        self.assertIn("A3", msg["systemMessage"])
        self.assertEqual(self.registry.sessions()["A3"].state, "working")
        self.send("A3", "Stop", last_assistant_message="earlier output")
        pair = choose(self.registry.sessions(), ["B3", "A3"])
        self.assertEqual(pair.writer.state, "idle")

    def test_picker_rejects_session_that_began_work_after_selection(self):
        sessions = self.registry.sessions()
        self.send("A1", "UserPromptSubmit", prompt="different task")
        with self.assertRaisesRegex(Stop, "changed during selection"):
            self.registry.attach(Selection(sessions["A1"], sessions["B2"]))
