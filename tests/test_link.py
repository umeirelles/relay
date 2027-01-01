"""Native hook requests are scripted. No credentials, models or terminal emulator required."""

import contextlib
import json
import os
import sqlite3
import subprocess as sp
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from support import CLI, Sandbox, check

from relay.hook_config import FILES
from relay.link import choose
from relay.model import Stop
from relay.providers.hooks import event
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

    def claim_first(self, member, task):
        key = SessionKey(member.provider, member.native, member.pid)
        self.assertEqual(self.registry.submit(key, "1", task, None, False).kind, "first")

    def test_exact_selection_and_invalid_sets(self):
        for names in (["A1"], ["B1", "A1", "A2"], ["A1", "A2"], ["B1", "B1"], ["A9", "B2"]):
            with self.subTest(names=names), self.assertRaises(Stop):
                choose(self.registry.sessions(), names, "codex")
        members = choose(self.registry.sessions(), ["b2", "a2"], "claude")
        self.assertEqual(members.writer.native, "private-B2")
        self.assertEqual(members.reviewer.native, "private-A2")

    @patch("relay.link.say")
    def test_picker_respects_roles_and_confirmation(self, say):
        with patch("builtins.input", side_effect=["B3", "A2", "y"]):
            result = choose(self.registry.sessions(), [], "claude")
        self.assertEqual(result.writer.label, "B3")
        self.assertEqual(result.reviewer.label, "A2")
        self.assertNotIn("private-", str(say.call_args_list))
        with (
            patch("builtins.input", side_effect=["A1", "B2", "n"]),
            self.assertRaisesRegex(Stop, "cancelled"),
        ):
            choose(self.registry.sessions(), [], "codex")
        self.assertFalse(any(s.state == "linked" for s in self.registry.sessions().values()))

    def test_busy_closed_and_stale_sessions(self):
        self.send("A1", "UserPromptSubmit", prompt="private content")
        self.send("A1", "Stop", "older", last_assistant_message="stale")
        self.send("B1", "SessionEnd")
        self.registry.register(SessionKey("codex", "private-B2", 0))
        for names in (["A1", "B3"], ["A2", "B1"], ["A2", "B2"]):
            with self.assertRaises(Stop):
                choose(self.registry.sessions(), names, "codex")
        self.send("A1", "Stop", last_assistant_message="private reply")
        self.assertEqual(self.registry.sessions()["A1"].state, "idle")

    def test_interrupt_or_out_of_turn_input_closes_pair(self):
        sessions = self.registry.sessions()
        writer, reviewer = sessions["A2"], sessions["B2"]
        self.registry.attach(Selection(writer, reviewer))
        with self.assertRaisesRegex(Stop, "already has a linked pair"):
            self.registry.attach(Selection(sessions["A1"], sessions["B3"]))
        self.claim_first(writer, "first task")
        self.registry.dispatch(writer, "implement", None)
        self.assertEqual(self.send("B2", "UserPromptSubmit", prompt="user input")["decision"], "block")
        with self.assertRaisesRegex(Stop, "interrupted"):
            self.registry.reply(writer, 1)
        self.send("A2", "Stop", last_assistant_message="late")
        self.registry.detach()
        self.registry.attach(Selection(writer, reviewer))
        self.send("A1", "SessionEnd")
        self.assertEqual(self.registry.sessions()["A2"].state, "linked")
        self.send("A2", "SessionEnd")
        with self.assertRaisesRegex(Stop, "interrupted"):
            self.registry.first_prompt(1)

    def test_first_prompt_claims_one_turn(self):
        sessions = self.registry.sessions()
        self.registry.attach(Selection(sessions["A1"], sessions["B2"]))
        self.claim_first(sessions["B2"], "start here")
        other = self.send("A1", "UserPromptSubmit", prompt="second task")
        self.assertEqual(other["decision"], "block")
        initiator, task = self.registry.first_prompt(1)
        self.assertEqual((task, initiator.provider), ("start here", "codex"))

    def test_handoff_cannot_target_an_unselected_session(self):
        sessions = self.registry.sessions()
        writer, reviewer = sessions["A1"], sessions["B2"]
        self.registry.attach(Selection(writer, reviewer))
        self.claim_first(writer, "first task")
        self.registry.dispatch(writer, "implement", None)
        self.send("A1", "Stop", last_assistant_message="ready")
        with self.assertRaises(Stop):
            self.registry.dispatch(sessions["B3"], "private review", "token")
        self.registry.dispatch(reviewer, "private review", "token")

    def test_cli_message_reserves_the_first_turn_for_the_reviewer(self):
        sessions = self.registry.sessions()
        writer, reviewer = sessions["A1"], sessions["B2"]
        self.registry.attach(Selection(writer, reviewer), native_prompt=False)
        with self.assertRaises(Stop):
            self.registry.dispatch(writer, "private review", "token")
        self.registry.dispatch(reviewer, "private review", "token")

    def test_session_that_loads_hooks_late_can_be_selected_when_idle(self):
        msg = self.send("A3", "UserPromptSubmit", prompt="earlier conversation")
        self.assertIn("A3", msg["systemMessage"])
        self.assertEqual(self.registry.sessions()["A3"].state, "working")
        self.send("A3", "Stop", last_assistant_message="earlier output")
        pair = choose(self.registry.sessions(), ["A3", "B3"], "codex")
        self.assertEqual(pair.writer.state, "idle")

    def test_picker_rejects_session_that_began_work_after_selection(self):
        sessions = self.registry.sessions()
        self.send("A1", "UserPromptSubmit", prompt="different task")
        with self.assertRaisesRegex(Stop, "changed during selection"):
            self.registry.attach(Selection(sessions["A1"], sessions["B2"]))


class LinkTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.relay("hooks", "install")
        self.commands = {
            p: json.loads((self.repo / file).read_text())["hooks"] for p, file in FILES.items()
        }
        # Exercise the same installed shell commands that both providers run.
        self.options = dict(cwd=self.repo, env=self.env, text=True)
        (self.repo.parent / "codex").write_text("""#!/usr/bin/env python3
import sys,json
from pathlib import Path
assert sys.argv[1:3] == ["queue", "--thread"] and sys.argv[4]=="--message"
p=Path(".git/queued")
p.with_suffix(".tmp").write_text(json.dumps(sys.argv[1:]))
p.with_suffix(".tmp").replace(p)
""")

    def hook(self, label, kind, req="r0", **extra):
        provider = "claude" if label.startswith("A") else "codex"
        data = dict(hook_event_name=kind, session_id="native-" + label, cwd=str(self.repo), **extra)
        data["prompt_id" if provider == "claude" else "turn_id"] = req
        command = self.commands[provider][kind][-1]["hooks"][0]["command"]
        p = sp.run(
            command, shell=True, input=json.dumps(data), capture_output=True, timeout=12, **self.options
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def start(self, *labels, reviewer="codex", existing=False, check_code="pass", message=None):
        for name in ["A1", "A2", "B1", "B2", "B3"]:
            self.assertIn(name, self.hook(name, "SessionStart")["systemMessage"])
        answers = "" if labels else ("A2\nB3\ny\n" if reviewer == "codex" else "B3\nA2\ny\n")
        if existing:
            answers += "y\n"
        proc = sp.Popen(
            [
                sys.executable,
                CLI,
                "link",
                *labels,
                "--reviewer",
                reviewer,
                *(["--message", message] if message is not None else []),
                "--timeout",
                "15",
                "--check",
                check(check_code),
            ],
            stdin=sp.PIPE if answers else sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.STDOUT,
            **self.options,
        )

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=6)

        self.addCleanup(cleanup)
        if answers:
            proc.stdin.write(answers)
            proc.stdin.flush()
        with SessionRegistry(self.home) as registry:
            until = time.monotonic() + 10
            while not any(s.state == "linked" for s in registry.sessions().values()):
                if proc.poll() is not None or time.monotonic() > until:
                    self.fail(proc.communicate(timeout=1)[0])
                time.sleep(0.05)
        return proc

    def codex(self, req):
        path = self.repo / ".git/queued"
        deadline = time.monotonic() + 10
        while not path.exists():
            if time.monotonic() > deadline:
                self.fail("Codex received no dispatch")
            time.sleep(0.05)
        args = json.loads(path.read_text())
        path.unlink()
        self.assertEqual(args[2], "native-B3")
        self.assertRegex(args[-1], r"^relay-wake-[0-9a-f]{32}$")
        return self.hook("B3", "UserPromptSubmit", req, prompt=args[-1])["hookSpecificOutput"][
            "additionalContext"
        ]

    def claude(self, req):
        command = self.commands["claude"]["Stop"][-1]["hooks"][1]["command"]
        data = dict(session_id="native-A2", cwd=str(self.repo), hook_event_name="Stop")
        p = sp.run(
            command, shell=True, input=json.dumps(data), capture_output=True, timeout=10, **self.options
        )
        self.assertEqual(p.returncode, 2, p.stderr)
        prompt = (
            "<task-notification>Stop hook feedback</task-notification>\n<system-reminder>"
            + p.stderr
            + "</system-reminder>"
        )
        return self.hook("A2", "UserPromptSubmit", req, prompt=prompt)["hookSpecificOutput"][
            "additionalContext"
        ]

    def test_five_sessions_only_selected_pair_trades_turns(self):
        proc = self.start("A2", "B3")
        self.assertIn("Another Relay run", self.relay("link", "A1", "B1", code=2))
        self.assertEqual(self.relay("sessions").count("linked"), 2)
        for other in ["A1", "B1", "B2"]:
            self.assertEqual(self.hook(other, "UserPromptSubmit", prompt="NEVER-FORWARD"), {})
            self.hook(other, "Stop", last_assistant_message="NEVER-FORWARD\nAPPROVED")
        prompt = '\n<pasted_content id="ab34">\nTry a batch.\n</pasted_content id="ab34">\n'
        first = self.hook("A2", "UserPromptSubmit", prompt=prompt)
        self.assertIn("executor", first["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("Try a batch.", first["hookSpecificOutput"]["additionalContext"])
        self.hook("A2", "Stop", "stale", last_assistant_message="NEVER-FORWARD")
        (self.repo / "mean.py").write_text("pass\n")
        self.hook("A2", "Stop", last_assistant_message="Implementation one")
        review = self.codex("turn-1")
        for content in ["Try a batch.", "Implementation one", "User check exited 0", "+pass"]:
            self.assertIn(content, review)
        self.assertNotIn("pasted_content", review)
        self.assertNotIn("NEVER-FORWARD", review)
        self.assertEqual(
            self.hook("B3", "PreToolUse")["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(self.hook("B2", "PreToolUse"), {})
        self.hook("B3", "Stop", "turn-1", last_assistant_message="Please add a comment.")
        self.assertIn("Please add a comment.", self.claude("second"))
        (self.repo / "mean.py").write_text("# comment\npass\n")
        self.hook("A2", "Stop", "second", last_assistant_message="Updated.")
        self.assertIn("+# comment", self.codex("turn-2"))
        self.hook("B3", "Stop", "turn-1", last_assistant_message="NEVER-FORWARD\nAPPROVED")
        self.hook("B3", "Stop", "turn-2", last_assistant_message="Looks good.\nAPPROVED")
        out = proc.communicate(timeout=10)[0]
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(self.state().handoffs, 3)
        self.assertEqual(self.state().phase, "done")
        self.assertNotIn("NEVER-FORWARD", self.relay("chat"))
        self.assertNotIn("native-", self.relay("log", "--json"))
        self.assertEqual(self.relay("sessions").count("linked"), 0)
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertEqual(self.git("diff", "--cached"), "")
        with contextlib.closing(sqlite3.connect(self.home / "sessions.sqlite3")) as db:
            self.assertNotIn("NEVER-FORWARD", " ".join(db.iterdump()))

    def test_reviewer_initiates_a_new_task_then_approves_the_implementation(self):
        proc = self.start("A2", "B3")
        first = self.hook("B3", "UserPromptSubmit", prompt="Handle empty lists in mean")
        instructions = first["hookSpecificOutput"]["additionalContext"]
        self.assertIn("B3 · Reviewer", first["systemMessage"])
        self.assertIn("read-only reviewer", instructions)
        self.assertIn("sending claude a concise implementation plan", instructions)
        self.assertIn("no patch to approve", instructions)
        self.assertNotIn("Handle empty lists in mean", instructions)
        self.finish_new_task(proc, "r0")

    def test_message_starts_new_task_with_codex_after_picking_two_of_five(self):
        proc = self.start(message="Handle empty lists in mean")
        instructions = self.codex("opening")
        self.assertIn("read-only reviewer", instructions)
        self.assertIn("sending claude a concise implementation plan", instructions)
        self.assertIn("no patch to approve", instructions)
        self.assertEqual(instructions.count("Handle empty lists in mean"), 1)
        self.finish_new_task(proc, "opening")

    def finish_new_task(self, proc, request):
        self.hook("B3", "Stop", request, last_assistant_message="Return zero for empty input.")
        handoff = self.claude("impl")
        self.assertEqual(handoff.count("Handle empty lists in mean"), 1)
        self.assertIn("Return zero for empty input.", handoff)
        (self.repo / "mean.py").write_text("def mean(xs): return sum(xs)/len(xs) if xs else 0\n")
        self.hook("A2", "Stop", "impl", last_assistant_message="Ready.")
        final = self.codex("last")
        self.assertIn("if xs else 0", final)
        self.assertNotIn("Handle empty lists in mean", final)
        self.assertNotIn("Start by sending", final)
        self.hook("B3", "Stop", "last", last_assistant_message="APPROVED")
        out = proc.communicate(timeout=10)[0]
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual((self.state().round, self.state().handoffs), (1, 2))
        self.assertEqual(self.state().task, "Handle empty lists in mean")
        self.assertNotIn(self.state().task, self.relay("log", "--json"))

    def test_empty_message_is_rejected_before_linking(self):
        for label in ("A1", "B1"):
            self.hook(label, "SessionStart")
        result = self.relay("link", "A1", "B1", "--message", "  ", code=2)
        self.assertIn("non-empty", result)
        self.assertNotIn("linked", self.relay("sessions"))
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_message_starts_claude_review_after_checking_existing_edits(self):
        (self.repo / "mean.py").write_text("version = 3\n")
        proc = self.start(
            "B3",
            "A2",
            reviewer="claude",
            existing=True,
            check_code="print('preflight')",
            message="Review the changes",
        )
        first = self.claude("opening")
        self.assertEqual(first.count("Review the changes"), 1)
        self.assertIn("Review the existing diff", first)
        self.assertIn("send codex a plan", first)
        for text in ["read-only reviewer", "+version = 3", "User check exited 0", "preflight"]:
            self.assertIn(text, first)
        self.hook("A2", "Stop", "opening", last_assistant_message="APPROVED")
        out = proc.communicate(timeout=10)[0]
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(self.state().phase, "done")
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_reviewer_can_check_and_approve_work_already_in_progress(self):
        (self.repo / "mean.py").write_text("version = 3\n")
        (self.repo / "new.py").write_text("value = 12\n")
        proc = self.start("A2", "B3", reviewer="claude", existing=True, check_code="print('preflight')")
        first = self.hook("A2", "UserPromptSubmit", prompt="Review our current work")
        instructions = first["hookSpecificOutput"]["additionalContext"]
        for text in [
            "read-only reviewer",
            "+version = 3",
            "+value = 12",
            "User check exited 0",
            "preflight",
        ]:
            self.assertIn(text, instructions)
        self.hook("A2", "Stop", last_assistant_message="APPROVED")
        out = proc.communicate(timeout=10)[0]
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(self.state().phase, "done")
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertEqual(self.git("diff", "--cached"), "")

    def test_existing_work_requires_consent(self):
        (self.repo / "mean.py").write_text("private = 10\n")
        for name in ("A2", "B3"):
            self.hook(name, "SessionStart")
        result = sp.run(
            [sys.executable, CLI, "link", "A1", "B1"],
            input="n\n",
            capture_output=True,
            timeout=10,
            **self.options,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("Link cancelled", result.stdout)
        self.assertNotIn("private = 10", result.stdout)
        self.assertEqual((self.repo / "mean.py").read_text(), "private = 10\n")
        with self.assertRaisesRegex(Stop, "No saved task"):
            self.state()

    def test_reverse_pair_cannot_approve_an_external_edit(self):
        proc = self.start("B3", "A2", reviewer="claude")
        self.hook("B3", "UserPromptSubmit", prompt="Change a file.")
        (self.repo / "mean.py").write_text("version = 1\n")
        self.hook("B3", "Stop", last_assistant_message="Ready")
        self.assertIn("read-only reviewer", self.claude("rev"))
        (self.repo / "mean.py").write_text("external edit\n")
        self.hook("A2", "Stop", "rev", last_assistant_message="APPROVED")
        out = proc.communicate(timeout=10)[0]
        self.assertEqual(proc.returncode, 2, out)
        self.assertIn("Files changed", out)
        self.assertTrue(self.state().paused)

    def test_removal_restores_ignored_local_config_and_excludes(self):
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.relay("hooks", "remove")
        f = self.repo / FILES["claude"]
        f.write_bytes(b'{"permissions": {"deny": ["Bash"]}}\r\n')
        exc = self.repo / ".git/info/exclude"
        with exc.open("a") as file:
            file.write("\n/.claude/\n")
        before = exc.read_bytes(), f.read_bytes()
        self.relay("hooks", "install")
        self.assertEqual(json.loads(f.read_text())["permissions"], {"deny": ["Bash"]})
        self.relay("hooks", "remove")
        self.assertEqual((exc.read_bytes(), f.read_bytes()), before)
        self.assertFalse((self.repo / FILES["codex"]).exists())
