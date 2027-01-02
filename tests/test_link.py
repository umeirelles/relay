"""Native hook requests are scripted. No credentials, models or terminal emulator required."""

import contextlib
import json
import os
import pty
import queue
import select
import signal
import socketserver
import sqlite3
import subprocess as sp
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

from relay.hook_config import FILES
from relay.providers.registry import Selection, SessionKey, SessionRegistry

CLI = str(Path(__file__).resolve().parents[1])


class LinkTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "toy project"
        self.repo.mkdir()
        self.env = dict(
            os.environ,
            PATH=f"{root}:{os.environ['PATH']}",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            PYTHONDONTWRITEBYTECODE="1",
        )
        for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
            self.env.pop(name, None)
        self.git("init", "-q")
        self.home = self.repo / ".git/relay-05"
        self.env.pop("CLAUDE_CODE_MESSAGING_SOCKET", None)
        self.parents = {}
        self.labels = ("A1", "A2", "B1", "B2", "B3")
        self.deliveries = queue.Queue()
        self.paths = {label: str(root / label) for label in ("A1", "A2")}
        owner = self

        class Inbox(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                if line:
                    owner.deliveries.put((self.server.server_address, json.loads(line)))

        for path in self.paths.values():
            server = self.enterContext(socketserver.UnixStreamServer(path, Inbox))
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
        self.install()
        self.commands = {
            p: json.loads((self.repo / file).read_text())["hooks"] for p, file in FILES.items()
        }
        # Exercise the same installed shell commands that both providers run.
        self.options = dict(cwd=self.repo, env=self.env, text=True)
        codex = root / "codex"
        codex.write_text("""#!/usr/bin/env python3
import sys,json
from pathlib import Path
assert sys.argv[1:] == ["app-server", "--stdio"]
init = json.loads(sys.stdin.readline())
assert init["method"] == "initialize"
print(json.dumps(dict(id=init["id"], result={})), flush=True)
assert json.loads(sys.stdin.readline())["method"] == "initialized"
request = json.loads(sys.stdin.readline())
assert request["method"] == "thread/queue/add"
params = request["params"]
if Path(".git/empty").exists():
    error = dict(code=-32603, message="no rollout found for thread id " + params["threadId"])
    print(json.dumps(dict(id=2, error=error)), flush=True)
    sys.exit()
p=Path(".git/queued")
p.with_suffix(".tmp").write_text(json.dumps(params))
p.with_suffix(".tmp").replace(p)
print(json.dumps(dict(id=request["id"], result=dict(queuedSubmission=params))), flush=True)
""")

        codex.chmod(0o700)

    def linked(self):
        with SessionRegistry(self.home) as registry:
            return sum(s.state == "linked" for s in registry.sessions().values())

    def picker(self, *args):
        keyboard, terminal = pty.openpty()
        self.addCleanup(os.close, keyboard)
        self.addCleanup(os.close, terminal)
        saved = termios.tcgetattr(terminal)
        proc = sp.Popen(
            [sys.executable, "-B", CLI, *args],
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
            cwd=self.repo,
            env=self.env,
        )

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=6)
            self.assertEqual(termios.tcgetattr(terminal), saved)

        self.addCleanup(cleanup)

        def see(expected, keys=b""):
            if keys:
                os.write(keyboard, keys)
            output = b""
            stop = time.monotonic() + 6
            while expected.encode() not in output:
                if select.select([keyboard], [], [], 0.2)[0]:
                    output += os.read(keyboard, 8192)
                elif proc.poll() is not None or time.monotonic() > stop:
                    self.fail(f"Missing {expected} in {output!r}")
            self.assertNotIn(b"native-", output)
            return output

        return proc, see

    def install(self):
        proc, see = self.picker()
        see("Configure this checkout?")
        see("Choose reviewer", b"y\n")
        see("\033[?1049l", b"q")
        self.assertEqual(proc.wait(timeout=5), 0)

    def git(self, *args):
        return sp.check_output(["git", *args], cwd=self.repo, text=True, env=self.env).strip()

    def relay(self, *args, code=0):
        command = [sys.executable, "-B", CLI, *args]
        p = sp.run(
            command,
            cwd=self.repo,
            text=True,
            capture_output=True,
            env=self.env,
            timeout=25,
        )
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return p.stdout

    def hook(self, label, kind, req="r0", *, parent=None, **extra):
        provider = "claude" if label.startswith("A") else "codex"
        data = dict(hook_event_name=kind, session_id="native-" + label, cwd=str(self.repo), **extra)
        data["prompt_id" if provider == "claude" else "turn_id"] = req
        command = self.commands[provider][kind][-1]["hooks"][0]["command"]
        if provider == "codex":
            # Give each simulated CLI its own long-lived parent for hook identity.
            name = parent or label
            if name not in self.parents:
                process = sp.Popen(["sh"], stdin=sp.PIPE, stdout=sp.PIPE, **self.options)
                self.addCleanup(process.communicate, timeout=5)
                self.parents[name] = process
            process = self.parents[name]
            process.stdin.write(f"({command}) <<'END'\n{json.dumps(data)}\nEND\n")
            process.stdin.flush()
            self.assertTrue(select.select([process.stdout], [], [], 8)[0])
            return json.loads(process.stdout.readline())
        env = self.env.copy()
        if label in self.paths:
            env["CLAUDE_CODE_MESSAGING_SOCKET"] = self.paths[label]
        p = sp.run(
            command,
            shell=True,
            input=json.dumps(data),
            capture_output=True,
            timeout=12,
            cwd=self.repo,
            env=env,
            text=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def start(self, reviewer, implementer, *, message=None, rounds=1, stdin=sp.DEVNULL):
        for name in self.labels:
            self.assertIn(name, self.hook(name, "SessionStart")["systemMessage"])
        proc = sp.Popen(
            [
                sys.executable,
                CLI,
                reviewer,
                implementer,
                *(["--message", message] if message is not None else []),
                *(["--timeout", "15", "--rounds", str(rounds)] if rounds is not None else []),
            ],
            stdin=stdin,
            stdout=sp.PIPE,
            stderr=sp.STDOUT,
            **self.options,
        )

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=6)

        self.addCleanup(cleanup)
        with SessionRegistry(self.home) as registry:
            until = time.monotonic() + 10
            while not any(s.state == "linked" for s in registry.sessions().values()):
                if proc.poll() is not None or time.monotonic() > until:
                    self.fail(proc.communicate(timeout=1)[0])
                time.sleep(0.05)
        return proc

    def codex(self, req, label="B3"):
        path = self.repo / ".git/queued"
        deadline = time.monotonic() + 10
        while not path.exists():
            if time.monotonic() > deadline:
                self.fail("Codex received no dispatch")
            time.sleep(0.05)
        params = json.loads(path.read_text())
        path.unlink()
        self.assertEqual(params["threadId"], "native-" + label)
        (item,) = params["input"]
        self.assertEqual(item["type"], "text")
        message = item["text"]
        self.assertEqual(self.hook(label, "UserPromptSubmit", req, prompt=message), {})
        return message

    def claude(self, req, label="A2"):
        path, frame = self.deliveries.get(timeout=8)
        self.assertEqual(path, self.paths[label])
        text = frame["message"]["content"]
        self.assertEqual(frame, {"type": "user", "message": {"role": "user", "content": text}})
        self.assertEqual(self.hook(label, "UserPromptSubmit", req, prompt=text), {})
        return text

    def finish_link(self, proc):
        out = proc.communicate(timeout=10)[0]
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Round limit reached", out)
        self.assertTrue(self.deliveries.empty())
        self.assertNotIn("native-", out)
        self.assertNotIn("NEVER-FORWARD", out)
        self.assertEqual(self.linked(), 0)
        self.assertFalse((self.repo / ".git/queued").exists())
        return out

    def assert_paused(self):
        with contextlib.closing(sqlite3.connect(self.home / "sessions.sqlite3")) as db:
            until = time.monotonic() + 4
            while db.execute("SELECT phase FROM link").fetchone() != ("waiting",):
                if time.monotonic() > until:
                    self.fail("Link did not return to waiting")
                time.sleep(0.03)
            self.assertEqual(db.execute("SELECT count(*) FROM pending").fetchone()[0], 0)
        self.assertEqual(self.linked(), 2)
        self.assertTrue(self.deliveries.empty())
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_pause_line_from_either_agent_and_resume_in_same_pair(self):
        proc = self.start("B3", "A2", rounds=None)
        self.hook("B3", "UserPromptSubmit", "first", prompt="review")
        self.hook("B3", "Stop", "first", last_assistant_message="Private verdict.\r\nRELAY_PAUSE\r\n")
        self.assert_paused()
        self.hook("B3", "UserPromptSubmit", "next", prompt="follow up")
        message = "RELAY_PAUSE\nExplain RELAY_PAUSE in a sentence."
        self.hook("B3", "Stop", "next", last_assistant_message=message)
        self.assertEqual(self.claude("work"), message)
        self.hook("A2", "Stop", "work", last_assistant_message="RELAY_PAUSE")
        self.assert_paused()
        self.hook("A2", "UserPromptSubmit", "restart", prompt="continue")
        self.hook("A2", "Stop", "restart", last_assistant_message="ready for review")
        self.assertEqual(self.codex("resume"), "ready for review")
        proc.terminate()
        out = proc.communicate(timeout=6)[0]
        self.assertNotIn("Private verdict", out)
        self.assertEqual(out.count("Forwarding paused ·"), 2)
        self.assertEqual(out.count("Forwarding resumed ·"), 2)

    def test_enter_in_relay_terminal_pauses_without_interrupting_the_active_turn(self):
        keyboard, terminal = pty.openpty()
        self.addCleanup(os.close, keyboard)
        self.addCleanup(os.close, terminal)
        self.start("B3", "A2", message="review", rounds=None, stdin=terminal)
        self.assertEqual(self.codex("opening"), "review")
        os.write(keyboard, b"\n")
        self.hook("B3", "Stop", "opening", last_assistant_message="You too!")
        self.assert_paused()
        self.hook("B3", "UserPromptSubmit", "next", prompt="new work")
        self.hook("B3", "Stop", "next", last_assistant_message="check the layout")
        self.assertEqual(self.claude("work"), "check the layout")

    def test_send_now_in_all_role_combinations(self):
        def pickup(label, req):
            return (self.claude if label.startswith("A") else self.codex)(req, label)

        for review, work in [("B3", "A2"), ("A2", "B3"), ("A1", "A2"), ("B2", "B3")]:
            with self.subTest(reviewer=review, implementer=work):
                keyboard, terminal = pty.openpty()
                self.addCleanup(os.close, keyboard)
                self.addCleanup(os.close, terminal)
                proc = self.start(review, work, message="plan", rounds=None, stdin=terminal)
                self.assertEqual(pickup(review, "plan"), "plan")
                self.hook(review, "Stop", "plan", last_assistant_message="first task")
                self.assertEqual(pickup(work, "build"), "first task")
                self.hook(review, "UserPromptSubmit", "earlier", prompt="side question")
                self.hook(review, "Stop", "earlier", last_assistant_message="never send this")
                self.hook(review, "UserPromptSubmit", "more", prompt="private clarification")
                self.hook(review, "Stop", "more", last_assistant_message="add a diagram")
                os.write(keyboard, b"s\n")
                self.assertEqual(pickup(work, "update"), "add a diagram")
                self.hook(work, "Stop", "build", last_assistant_message="stale")
                self.hook(work, "Stop", "update", last_assistant_message="done")
                self.assertEqual(pickup(review, "check"), "done")
                self.hook(review, "Stop", "check", last_assistant_message="RELAY_PAUSE")
                self.assert_paused()
                proc.terminate()
                out = proc.communicate(timeout=6)[0]
                self.assertEqual(out.count("Submitted to the active session"), 1)
                self.assertNotIn("private clarification", out)
                self.assertNotIn("add a diagram", out)

    def test_claude_handback_and_private_followups_do_not_break_a_review(self):
        proc = self.start("B3", "A2", rounds=None)
        self.hook("A2", "UserPromptSubmit", "work", prompt="implement")
        for i in range(3):
            self.hook("B3", "UserPromptSubmit", str(i), prompt="side question")
            self.hook("B3", "Stop", str(i), last_assistant_message=f"private {i}")
        self.hook(
            "A2",
            "Stop",
            "work",
            last_assistant_message="still working",
            background_tasks=[
                {"id": "a123", "type": "agent", "status": "running"},
                {"id": "shell", "type": "shell", "status": "running"},
            ],
        )
        self.hook(
            "A2",
            "UserPromptSubmit",
            "return",
            prompt=(
                'Another Claude session sent a message:\n<agent-message from="a123">\n'
                "[Subagent hand-back] internal result\n</agent-message>"
            ),
        )
        self.hook(
            "A2",
            "UserPromptSubmit",
            "return",
            prompt="<task-notification>\n<task-id>a123</task-id>\n</task-notification>",
        )
        self.hook("A2", "Stop", "return", last_assistant_message="implementation report")
        self.assertEqual(self.codex("review"), "implementation report")
        self.assertTrue(self.deliveries.empty())
        self.hook("B3", "Stop", "review", last_assistant_message="one correction")
        self.assertEqual(self.claude("next"), "one correction")
        self.assertIsNone(proc.poll())

    def test_default_link_continues_past_five_round_trips_until_interrupted(self):
        proc = self.start("B3", "A2", message="simple CSS", rounds=None)
        self.assertEqual(self.codex("review-0"), "simple CSS")
        for i in range(6):
            self.hook("B3", "Stop", f"review-{i}", last_assistant_message="APPROVED")
            self.assertEqual(self.claude(f"work-{i}"), "APPROVED")
            self.hook("A2", "Stop", f"work-{i}", last_assistant_message=f"reply {i}")
            self.assertEqual(self.codex(f"review-{i + 1}"), f"reply {i}")
        self.assertEqual(self.linked(), 2)
        proc.send_signal(signal.SIGINT)
        out = proc.communicate(timeout=6)[0]
        self.assertEqual(proc.returncode, 130, out)
        self.assertNotIn("Round limit", out)
        self.assertEqual(self.linked(), 0)

    def test_five_sessions_only_selected_pair_trades_verbatim_replies(self):
        proc = self.start("B3", "A2", rounds=2)
        self.assertIn("Another Relay run", self.relay("A1", "B1", code=2))
        self.assertEqual(self.linked(), 2)
        for other in ["A1", "B1", "B2"]:
            self.assertEqual(self.hook(other, "UserPromptSubmit", prompt="NEVER-FORWARD"), {})
            self.hook(other, "Stop", last_assistant_message="NEVER-FORWARD")

        prompt = '\n<pasted_content id="ab34">\nNEVER-FORWARD\n</pasted_content id="ab34">\n'
        self.assertEqual(self.hook("A2", "UserPromptSubmit", prompt=prompt), {})
        self.hook("A2", "Stop", "stale", last_assistant_message="NEVER-FORWARD")
        text = "  Olá!\r\n\r\n```python\n    print('hi')\n```\nAPPROVED\n"
        self.hook("A2", "Stop", last_assistant_message=text)
        self.assertEqual(self.codex("turn-1"), text)
        self.hook("B3", "Stop", "turn-1", last_assistant_message="  Please check.\nI need help.")
        self.assertEqual(self.claude("second"), "  Please check.\nI need help.")
        long_reply = "résultat 力\n" * 20_000 + "Please review."
        self.hook("A2", "Stop", "second", last_assistant_message=long_reply)
        self.assertEqual(self.codex("turn-2"), long_reply)
        self.hook("B3", "Stop", "turn-1", last_assistant_message="NEVER-FORWARD")
        self.hook("B3", "Stop", "turn-2", last_assistant_message="Tests failed.")
        self.assertEqual(self.claude("third"), "Tests failed.")
        self.hook("A2", "Stop", "third", last_assistant_message="NEVER-FORWARD")
        out = self.finish_link(proc)
        self.assertEqual(out.count("A2 → B3"), 2)
        self.assertEqual(out.count("B3 → A2"), 2)
        with contextlib.closing(sqlite3.connect(self.home / "sessions.sqlite3")) as db:
            self.assertNotIn("NEVER-FORWARD", " ".join(db.iterdump()))
            self.assertEqual(db.execute("SELECT count(*) FROM link").fetchone()[0], 0)

    def test_unsaved_codex_chat_can_start_manually_on_the_same_link(self):
        self.hook("B1", "SessionStart")
        self.hook("A1", "SessionStart")
        (self.repo / ".git/empty").touch()
        proc, see = self.picker("B1", "A1", "--message", "private opening")
        notice = see("Message not queued")
        self.assertNotIn(b"private opening", notice)
        self.assertEqual(self.linked(), 2)
        self.hook("B1", "UserPromptSubmit", prompt="plan")
        self.hook("B1", "Stop", last_assistant_message="assignment")
        self.assertEqual(self.claude("work", "A1"), "assignment")
        self.assertIsNone(proc.poll())

    def test_manual_start_in_codex_adds_no_prompt_or_tool_hooks(self):
        proc = self.start("B3", "A2")
        for hooks in self.commands.values():
            self.assertNotIn("PreToolUse", hooks)
            for groups in hooks.values():
                (handler,) = groups[-1]["hooks"]
                self.assertEqual(set(handler), {"type", "command"})
        self.assertEqual(self.hook("B3", "UserPromptSubmit", prompt="NEVER-FORWARD"), {})
        self.round_trip_from_codex(proc, "r0")

    def test_ordered_ids_message_only_the_reviewer(self):
        opening = "  Review the current work.\nKeep the scope.\n"
        proc = self.start("B3", "A2", message=opening)
        self.assertEqual(self.codex("opening"), opening)
        self.round_trip_from_codex(proc, "opening")

    def round_trip_from_codex(self, proc, request):
        self.hook("B3", "Stop", request, last_assistant_message="Return zero for empty input.")
        self.assertEqual(self.claude("impl"), "Return zero for empty input.")
        self.hook("A2", "Stop", "impl", last_assistant_message="Ready.")
        self.assertEqual(self.codex("last"), "Ready.")
        self.hook("B3", "Stop", "last", last_assistant_message="NEVER-FORWARD")
        out = self.finish_link(proc)
        self.assertIn("B3 codex (reviewer) ↔ A2 claude (implementer)", out)

    def test_picker_waits_for_hooks_and_only_sends_after_both_choices(self):
        self.relay("remove")
        proc, see = self.picker("--message", "Plan the feature")
        see("Configure this checkout?")
        see("Waiting for hooks", b"y\n")
        for label in self.labels:
            self.hook(label, "SessionStart")
        see("B3 ")
        see("Choose implementer", b"\x1b[A\r")
        see("Choose reviewer", b"\x1b[D")
        see("Choose implementer", b"\r")
        output = see("Connect these sessions?", b"\x1b[B\r")
        self.assertIn(b"Reviewer     B3", output)
        self.assertIn(b"Implementer  A2", output)
        self.assertEqual(self.linked(), 0)
        self.assertFalse((self.repo / ".git/queued").exists())
        see("Opening message", b"y")
        self.assertEqual(self.codex("opening"), "Plan the feature")
        self.assertEqual(self.linked(), 2)
        self.assertTrue(self.deliveries.empty())
        proc.terminate()
        self.assertEqual(proc.wait(timeout=5), 130)

    def test_arrows_reach_working_chat_and_keep_focus_when_ready(self):
        self.hook("A1", "SessionStart")
        self.hook("B1", "UserPromptSubmit", prompt="busy")
        proc, see = self.picker()
        see("› A1")
        see("B1 is working", b"\x1b[B")
        see("› A1", b"\r\x1bOA")
        see("› B1", b"\x1bOB")
        self.hook("B1", "Stop", last_assistant_message="local")
        see("Enter Select")
        see("Reviewer     B1", b"\r")
        see("Implementer  A1", b"\r")
        self.assertEqual(self.linked(), 0)
        see("\033[?1049l", b"q")
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_hook_loaded_mid_turn_registers_idle_without_forwarding_history(self):
        for label in ("A1", "B1"):
            self.assertEqual(self.hook(label, "Interrupt"), {})
            result = self.hook(label, "Stop", last_assistant_message="old content")
            self.assertIn(label, result["systemMessage"])
            self.hook(label, "SessionEnd")
            self.assertEqual(self.hook(label, "Stop", last_assistant_message="stale"), {})
        with SessionRegistry(self.home) as registry:
            self.assertEqual(registry.sessions(), {})
            self.assertNotIn("old content", " ".join(registry._db.iterdump()))
        self.assertTrue(self.deliveries.empty())
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_picker_cancels_without_linking_or_writing_hooks_without_consent(self):
        self.relay("remove")
        proc, see = self.picker()
        see("Configure this checkout?")
        see("n", b"n\n")
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertFalse((self.home / "hooks.json").exists())
        for file in FILES.values():
            self.assertFalse((self.repo / file).exists())
        self.assertIn("terminal", self.relay(code=2))

    def test_first_run_without_an_integration_and_late_hook_registration(self):
        self.relay("remove")
        del self.paths["A1"]
        proc, see = self.picker()
        setup = see("Configure this checkout?")
        waiting = see("q Cancel", b"y\n")
        self.assertIn(b"local", setup)
        self.assertIn(b"/hooks", waiting)
        self.assertIn(b"claude --resume", waiting)
        self.assertIn(b"codex resume", waiting)
        self.assertNotIn(b"Joined", waiting)
        self.hook("B1", "UserPromptSubmit", prompt="hello")
        see("working")
        self.hook("B1", "Stop", last_assistant_message="hi")
        see("ready")
        self.hook("A1", "SessionStart")
        see("no inbox")
        see("\033[?1049l", b"q")
        self.assertEqual(proc.wait(timeout=5), 0)
        out = self.relay("B1", "A1", "--message", "private", code=2)
        self.assertIn("No Claude inbox", out)
        self.assertNotIn("private", out)
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertEqual(self.linked(), 0)

    def test_codex_pair_can_receive_messages_without_any_terminal_integration(self):
        self.hook("B1", "SessionStart")
        self.hook("B2", "SessionStart")
        proc, see = self.picker("--reviewer", "B1", "--message", "plan")
        see("B2 ")
        see("Choose implementer", b"\r")
        see("Connect these sessions?", b"\r")
        see("Opening message", b"y")
        self.assertEqual(self.codex("one", "B1"), "plan")
        self.hook("B1", "Stop", "one", last_assistant_message="build")
        self.assertEqual(self.codex("two", "B2"), "build")
        self.hook("B2", "Stop", "two", last_assistant_message="report")
        self.assertEqual(self.codex("three", "B1"), "report")
        self.assertTrue(self.deliveries.empty())
        proc.terminate()
        self.assertEqual(proc.wait(timeout=5), 130)

    def test_direct_delivery_refuses_ambiguous_codex_process(self):
        for label in ("B1", "B2"):
            self.hook(label, "SessionStart", parent="shared")
        out = self.relay("B1", "B2", "--message", "private", code=2)
        self.assertIn("--no-daemon", out)
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_native_handoffs_stop_when_another_codex_thread_shares_the_process(self):
        self.hook("A1", "SessionStart")
        self.hook("B1", "SessionStart")
        proc, see = self.picker("--reviewer", "codex", "--message", "plan")
        see("B1 ")
        see("Choose implementer", b"\r")
        see("Connect these sessions?", b"\r")
        see("Opening message", b"y")
        self.assertEqual(self.codex("opening", "B1"), "plan")
        self.hook("B1", "Stop", "opening", last_assistant_message="build")
        self.assertEqual(self.claude("work", "A1"), "build")
        self.hook("A1", "Stop", "work", last_assistant_message="report")
        self.assertEqual(self.codex("review", "B1"), "report")
        self.hook("B1", "Stop", "review", last_assistant_message="revise")
        self.assertEqual(self.claude("revision", "A1"), "revise")
        # A second thread on the same process invalidates direct delivery.
        self.hook("B2", "SessionStart", parent="B1")
        self.hook("A1", "Stop", "revision", last_assistant_message="private report")
        self.wait_for_phase(proc, "held")
        self.assertFalse((self.repo / ".git/queued").exists())
        proc.terminate()
        self.assertEqual(proc.wait(timeout=5), 130)

    def test_picker_ignores_foreign_sessions_and_filters_busy_chats(self):
        command = self.commands["claude"]["SessionStart"][-1]["hooks"][0]["command"]
        sp.run(
            command,
            shell=True,
            check=True,
            capture_output=True,
            input=json.dumps(dict(hook_event_name="SessionStart", session_id="foreign", cwd="/")),
            **self.options,
        )
        for label in self.labels:
            self.hook(label, "SessionStart")
        self.hook("B2", "UserPromptSubmit", prompt="busy")
        proc, see = self.picker("--reviewer", "claude")
        screen = see("q Cancel")
        self.assertNotIn(b"A3 ", screen)
        self.assertIn(b"working", screen)
        self.assertIn(b"filtered", screen)
        see("Choose implementer", b"\x1b[B\r")
        screen = see("Connect these sessions?", b"\r")
        self.assertIn(b"Reviewer     A2", screen)
        self.assertIn(b"Implementer  A1", screen)
        see("\033[?1049l", b"q")
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(self.linked(), 0)
        self.assertTrue(self.deliveries.empty())

    def test_claude_spare_is_hidden_and_cannot_receive_a_direct_message(self):
        config = self.repo / ".test-claude"
        self.env["CLAUDE_CONFIG_DIR"] = str(config)
        record = config / "sessions" / f"{os.getpid()}.json"
        record.parent.mkdir(parents=True)
        for label in ("A1", "A2", "B1"):
            self.hook(label, "SessionStart")
        # Both simulated Claude hooks have the same parent. Only A2 is a spare.
        info = dict(sessionId="native-A2", kind="bg", spare=True)
        record.write_text(json.dumps(info))
        proc, see = self.picker()
        screen = see("q Cancel")
        self.assertIn(b"A1 ", screen)
        self.assertIn(b"B1 ", screen)
        self.assertNotIn(b"A2 ", screen)
        del info["spare"]
        record.write_text(json.dumps(info))
        see("A2 ")
        see("\033[?1049l", b"q")
        self.assertEqual(proc.wait(timeout=5), 0)
        record.write_text(json.dumps(dict(info, spare=True)))
        self.relay("A2", "B1", "--message", "private", code=2)
        self.assertTrue(self.deliveries.empty())

    def test_empty_message_is_rejected_before_linking(self):
        for label in ("A1", "B1"):
            self.hook(label, "SessionStart")
        result = self.relay("A1", "B1", "--message", "  ", code=2)
        self.assertIn("non-empty", result)
        self.assertEqual(self.linked(), 0)
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_claude_first_ignores_existing_edits_and_commits_during_link(self):
        (self.repo / "example.py").write_text("version = 3\n")
        self.git("add", "example.py")
        binary = self.repo / "private.pdf"
        binary.write_bytes(b"NEVER-FORWARD\x00")
        proc = self.start("A2", "B3", message="Review the last commit.")
        self.assertEqual(self.claude("opening"), "Review the last commit.")
        self.hook("A2", "Stop", "opening", last_assistant_message="Please check the file.")
        self.assertEqual(self.codex("check"), "Please check the file.")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "v3")
        self.hook("B3", "Stop", "check", last_assistant_message="APPROVED")
        self.assertEqual(self.claude("final"), "APPROVED")
        self.hook("A2", "Stop", "final", last_assistant_message="Done.")
        out = self.finish_link(proc)
        self.assertIn("A2 claude (reviewer) ↔ B3 codex (implementer)", out)
        self.assertEqual(binary.read_bytes(), b"NEVER-FORWARD\x00")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "v3")

    def wait_for_phase(self, proc, phase):
        with contextlib.closing(sqlite3.connect(self.home / "sessions.sqlite3")) as db:
            until = time.monotonic() + 6
            while db.execute("select phase from link").fetchone() != (phase,):
                if proc.poll() is not None or time.monotonic() > until:
                    self.fail(f"Expected a live link in {phase}")
                time.sleep(0.05)

    def test_blocked_handoff_waits_for_explicit_retry_on_the_same_link(self):
        keyboard, terminal = pty.openpty()
        self.addCleanup(os.close, keyboard)
        self.addCleanup(os.close, terminal)
        proc = self.start("B3", "A2", rounds=None, stdin=terminal)
        self.hook("B3", "UserPromptSubmit", prompt="plan")
        path = Path(self.paths["A2"])
        moved = path.with_suffix(".offline")
        path.rename(moved)
        self.hook("B3", "Stop", last_assistant_message="assignment")
        self.wait_for_phase(proc, "held")
        self.assertTrue(self.deliveries.empty())
        moved.rename(path)
        os.write(keyboard, b"s\n")
        self.assertEqual(self.claude("work"), "assignment")
        self.hook("A2", "Stop", "work", last_assistant_message="report")
        self.assertEqual(self.codex("review"), "report")
        self.assertTrue(self.deliveries.empty())

    def test_duplicate_inbox_is_not_a_delivery_address(self):
        self.paths["A2"] = self.paths["A1"]
        for label in ["A1", "A2", "B1"]:
            self.hook(label, "SessionStart")
        out = self.relay("B1", "A1", "--message", "private", code=2)
        self.assertIn("share", out)
        self.assertNotIn("private", out)
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_inbox_owner_must_match_before_sending_to_either_chat(self):
        # A stale path can refer to a different listener belonging to this user.
        self.hook("B1", "SessionStart")
        with SessionRegistry(self.home, inbox=self.paths["A1"]) as registry:
            registry.register(SessionKey("claude", "native-A1", self.parents["B1"].pid))
        out = self.relay("B1", "A1", "--message", "private", code=2)
        self.assertIn("different process", out)
        self.assertNotIn(self.paths["A1"], out)
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertTrue(self.deliveries.empty())
        self.assertEqual(self.linked(), 0)

    def test_clear_cannot_redirect_a_message_to_the_replacement_session(self):
        proc = self.start("B3", "A2")
        self.hook("B3", "UserPromptSubmit", prompt="plan")
        self.hook("A2", "SessionEnd")
        self.paths["A3"] = self.paths["A2"]
        self.hook("A3", "SessionStart")
        self.hook("B3", "Stop", last_assistant_message="private report")
        out = proc.communicate(timeout=5)[0]
        self.assertIn("closed or changed", out)
        self.assertNotIn("private", out)
        self.assertTrue(self.deliveries.empty())

    def test_human_question_does_not_confirm_a_pending_reviewer_message(self):
        proc = self.start("A2", "B3", message="plan")
        self.wait_for_phase(proc, "sent")
        self.hook("A2", "UserPromptSubmit", "q", prompt="plan ")
        self.hook("A2", "Stop", "q", last_assistant_message="private answer")
        self.wait_for_phase(proc, "sent")
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertEqual(self.claude("receipt"), "plan")
        self.hook("A2", "Stop", "receipt", last_assistant_message="assignment")
        self.assertEqual(self.codex("work"), "assignment")

    def test_steering_in_claude_can_reuse_the_active_prompt_id(self):
        keyboard, terminal = pty.openpty()
        self.addCleanup(os.close, keyboard)
        self.addCleanup(os.close, terminal)
        proc = self.start("B3", "A2", stdin=terminal)
        self.hook("A2", "UserPromptSubmit", "work", prompt="build")
        self.hook("B3", "UserPromptSubmit", "q", prompt="question")
        self.hook("B3", "Stop", "q", last_assistant_message="follow up")
        os.write(keyboard, b"s\n")
        self.assertEqual(self.claude("work"), "follow up")
        self.hook("A2", "Stop", "work", last_assistant_message="combined report")
        self.assertEqual(self.codex("review"), "combined report")
        self.assertIsNone(proc.poll())

    def test_existing_claude_registration_can_learn_its_inbox_on_the_next_prompt(self):
        address = self.paths.pop("A1")
        self.hook("A1", "SessionStart")
        self.paths["A1"] = address
        self.hook("A1", "UserPromptSubmit", prompt="regular question")
        self.hook("A1", "Stop", last_assistant_message="local answer")
        with SessionRegistry(self.home) as registry:
            a = registry.sessions()["A1"]
            self.assertEqual(a.inbox, address)
            self.assertNotIn(address, repr(a))
            self.assertEqual(a.state, "idle")

    def test_claude_ack_requires_exact_hook_and_cancellation_does_not_resend(self):
        self.hook("A1", "SessionStart")
        self.hook("B1", "SessionStart")
        proc, see = self.picker("A1", "B1", "--message", "private")
        awaiting = see("Awaiting receipt")
        self.assertNotIn(b"Opening message", awaiting)
        self.deliveries.get(timeout=4)
        notice = see("When both chats are idle", b"\n")
        self.assertIn(b"Forwarding paused", notice)
        self.assertIn(b"Receipt unconfirmed", notice)
        self.hook("A1", "UserPromptSubmit", prompt="private")
        self.hook("A1", "Stop", last_assistant_message="late")
        self.wait_for_phase(proc, "paused")
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertTrue(self.deliveries.empty())
        self.hook("B1", "UserPromptSubmit", "new", prompt="start")
        see("Forwarding resumed · Active chat B1")
        text = "  Test\r\nOlá 力\n  "
        self.hook("B1", "Stop", "new", last_assistant_message=text)
        see("Awaiting receipt")
        self.assertEqual(self.claude("fresh", "A1"), text)
        see("B1 → A1")
        proc.terminate()
        self.assertEqual(proc.wait(timeout=5), 130)

    def test_late_receipt_after_disconnect_cannot_start_the_next_link(self):
        self.hook("A1", "SessionStart")
        self.hook("B1", "SessionStart")
        self.hook("B2", "SessionStart")
        proc, see = self.picker("A1", "B1", "--message", "first review")
        see("Awaiting receipt")
        self.deliveries.get(timeout=4)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=5), 130)
        proc, see = self.picker("A1", "B2")
        see("Type in either terminal")
        self.hook("A1", "UserPromptSubmit", prompt="first review")
        self.hook("A1", "Stop", last_assistant_message="private answer")
        see("Late delivery kept local")
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertEqual(self.linked(), 2)

    def test_oversized_inbox_message_stays_unsent(self):
        proc = self.start("B3", "A2")
        self.hook("B3", "UserPromptSubmit", prompt="plan")
        # Use a local registry call to avoid hitting the shell's command size limit.
        with SessionRegistry(self.home) as registry:
            source = registry.sessions()["B3"]
            registry.finish(
                SessionKey(source.provider, source.native, source.pid), "r0", "x" * 1_000_000
            )
        self.wait_for_phase(proc, "held")
        self.assertTrue(self.deliveries.empty())
        self.assertEqual(self.linked(), 2)

    def test_old_sender_and_updated_hooks_recognize_only_the_matching_paste(self):
        self.hook("B1", "SessionStart")
        self.hook("A1", "SessionStart")
        report = "review " + "x" * 3089
        wrapped = '<pasted_content id="abc12345">\n' + report + '\n</pasted_content id="abc12345">'
        with SessionRegistry(self.home) as registry:
            sessions = registry.sessions()
            pair = Selection(sessions["A1"], sessions["B1"])
            registry.attach(pair)
            # The old sender records the message without claiming the native inbox.
            for n in (1, 2):
                with registry._db as db:
                    db.execute(
                        "UPDATE link SET phase='sent',target='A1',request=NULL,body=?", (report,)
                    )
                self.hook("A1", "UserPromptSubmit", str(n), prompt=wrapped)
                self.hook("A1", "Stop", str(n), last_assistant_message="reply")
                self.assertEqual(registry.reply(1), (pair.writer, "reply"))
            with registry._db as db:
                db.execute("UPDATE link SET phase='sent',target='A1',request=NULL,body=?", (report,))
            self.hook("A1", "UserPromptSubmit", "3", prompt=wrapped.replace("review", "secret"))
            self.hook("A1", "Stop", "3", last_assistant_message="private answer")
            log = self.relay("log")
            self.assertEqual(log.count("Receipt matched · legacy paste"), 2)
            self.assertIn("wrapped paste · expected 3096 chars", log)
            self.assertIn("Forwarding paused", log)
            for sensitive in (
                report,
                "secret",
                "private answer",
                self.paths["A1"],
                "native-",
                "abc12345",
            ):
                self.assertNotIn(sensitive, log)

    def test_native_delivery_never_accepts_a_manual_paste_in_place_of_the_receipt(self):
        proc = self.start("B3", "A2")
        self.hook("B3", "UserPromptSubmit", prompt="plan")
        self.hook("B3", "Stop", last_assistant_message="assignment")
        self.deliveries.get(timeout=4)
        self.hook(
            "A2",
            "UserPromptSubmit",
            prompt='<pasted_content id="12">\nassignment\n</pasted_content id="12">',
        )
        self.wait_for_phase(proc, "paused")
        log = self.relay("log")
        self.assertIn("Dispatch · Claude inbox", log)
        self.assertNotIn("Receipt matched", log)
        self.assertNotIn("assignment", log)

    def test_log_is_read_only_without_setup_and_excludes_private_turns(self):
        self.relay("remove")
        (self.home / "sessions.sqlite3").unlink()
        self.assertIn("No Relay events", self.relay("log"))
        self.assertFalse((self.home / "sessions.sqlite3").exists())
        self.assertFalse((self.home / "hooks.json").exists())
        self.install()
        proc = self.start("B3", "A2")
        self.hook("A2", "UserPromptSubmit", prompt="build")
        before = self.relay("log")
        self.hook("B3", "UserPromptSubmit", prompt="private prompt")
        self.hook("B3", "Stop", last_assistant_message="private reply")
        self.assertEqual(self.relay("log"), before)
        self.hook("A2", "Stop", last_assistant_message="private report")
        self.assertEqual(self.codex("check"), "private report")
        log = self.relay("log")
        self.assertIn("reviewer B3 · implementer A2", log)
        self.assertIn("Dispatch · Codex queue", log)
        self.assertIn("B3 · Receipt matched", log)
        self.assertNotIn("private", log)
        self.assertIsNone(proc.poll())

    def test_peer_text_is_sent_as_one_message_without_terminal_interpretation(self):
        text = '/example\n!command\n<pasted_content id="12">\nraw text\n</pasted_content id="12">'
        proc = self.start("A2", "B3", message=text)
        self.assertEqual(self.claude("opening"), text)
        self.hook("A2", "Stop", "opening", last_assistant_message="work")
        self.assertEqual(self.codex("work"), "work")
        self.assertEqual(self.linked(), 2)
        self.assertIsNone(proc.poll())

    def test_disconnect_leaves_no_link_or_late_delivery(self):
        proc = self.start("B3", "A2")
        self.assertEqual(self.hook("A2", "UserPromptSubmit", prompt="Keep working."), {})
        proc.terminate()
        out = proc.communicate(timeout=6)[0]
        self.assertEqual(proc.returncode, 130, out)
        self.assertEqual(self.linked(), 0)
        self.hook("A2", "Stop", last_assistant_message="late")
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertEqual({p.name for p in self.home.iterdir()}, {"hooks.json", "sessions.sqlite3"})

    def test_reinstall_discards_old_sessions_even_when_the_daemon_is_alive(self):
        self.hook("B1", "SessionStart")
        self.relay("remove")
        self.install()
        with SessionRegistry(self.home) as registry:
            self.assertEqual(registry.sessions(), {})
        self.assertIn("B1", self.hook("B1", "SessionStart")["systemMessage"])

    def test_queue_error_pauses_without_printing_the_private_reply(self):
        self.hook("A1", "SessionStart")
        self.hook("B1", "SessionStart")
        proc, see = self.picker("B1", "A1")
        see("Type in either terminal")
        (self.repo.parent / "codex").write_text(
            """#!/usr/bin/env python3
import json,sys
for line in sys.stdin:
    req = json.loads(line)
    if req["method"] == "thread/queue/add":
        print(json.dumps(dict(id=req["id"], error=req["params"])), flush=True)
        break
"""
        )
        self.hook("A1", "UserPromptSubmit", prompt="start")
        self.hook("A1", "Stop", last_assistant_message="private reply")
        out = see("could not queue")
        self.assertNotIn(b"private reply", out)
        self.assertEqual(self.linked(), 2)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=5), 130)
        self.assertEqual(self.linked(), 0)

    def test_removal_restores_ignored_local_config_and_excludes(self):
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.relay("remove")
        f = self.repo / FILES["claude"]
        f.write_bytes(b'{"permissions": {"deny": ["Bash"]}}\r\n')
        exc = self.repo / ".git/info/exclude"
        with exc.open("a") as file:
            file.write("\n/.claude/\n")
        before = exc.read_bytes(), f.read_bytes()
        self.install()
        self.assertEqual(json.loads(f.read_text())["permissions"], {"deny": ["Bash"]})
        self.relay("remove")
        self.assertEqual((exc.read_bytes(), f.read_bytes()), before)
        self.assertFalse((self.repo / FILES["codex"]).exists())
