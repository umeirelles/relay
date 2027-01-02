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
from relay.providers.registry import SessionRegistry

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
        self.panes = {
            name: dict(
                pane_id="pane-" + name,
                agent="claude" if name.startswith("A") else "codex",
                agent_status="idle",
                cwd=str(self.repo),
                agent_session=dict(kind="id", value="native-" + name),
            )
            for name in ("A1", "A2", "B1", "B2", "B3")
        }
        self.screen = "──────\n❯\n──────\n"
        self.lagging = None
        self.deliveries = queue.Queue()
        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                params = request["params"]
                match request["method"]:
                    case "agent.list":
                        result = dict(agents=list(owner.panes.values()))
                        if owner.lagging:
                            name = owner.lagging
                            owner.panes[name] = owner.panes[name] | {"agent_status": "done"}
                            owner.lagging = None
                    case "agent.read":
                        result = dict(read=dict(text=owner.screen))
                    case "agent.prompt":
                        owner.deliveries.put(params)
                        result = dict(type="agent_prompted")
                    case _:
                        raise AssertionError(request["method"])
                self.wfile.write(json.dumps(dict(id=request["id"], result=result)).encode() + b"\n")

        self.env["HERDR_SOCKET_PATH"] = str(self.repo.parent / "s")
        server = self.enterContext(
            socketserver.UnixStreamServer(self.env["HERDR_SOCKET_PATH"], Handler)
        )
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

    def start(self, reviewer, implementer, *, message=None, rounds=1, stdin=sp.DEVNULL):
        for name in ["A1", "A2", "B1", "B2", "B3"]:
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
        delivery = self.deliveries.get(timeout=8)
        self.assertEqual(delivery["target"], "pane-" + label)
        text = delivery["text"]
        prompt = text
        if "\n" in text:
            prompt = f'\n\n<pasted_content id="9be7">\n{text.rstrip()}\n</pasted_content id="9be7">\n'
        self.assertEqual(self.hook(label, "UserPromptSubmit", req, prompt=prompt), {})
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
        self.assertEqual(out.count("Paused ·"), 2)

    def test_enter_in_relay_pane_pauses_without_interrupting_the_active_turn(self):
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
                self.panes[work]["agent_status"] = "working"
                self.hook(review, "UserPromptSubmit", "earlier", prompt="side question")
                self.hook(review, "Stop", "earlier", last_assistant_message="never send this")
                self.hook(review, "UserPromptSubmit", "more", prompt="private clarification")
                self.hook(review, "Stop", "more", last_assistant_message="add a diagram")
                os.write(keyboard, b"s\n")
                self.assertEqual(pickup(work, "update"), "add a diagram")
                self.hook(work, "Stop", "build", last_assistant_message="stale")
                self.panes[work]["agent_status"] = "idle"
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

    def test_manual_start_in_codex_adds_no_prompt_or_tool_hooks(self):
        self.screen = '──────\r\n❯\xa0\x1b[0m\x1b[2mTry "a suggestion"\x1b[0m\r\n\x1b[0m──────\r\n'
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
        for label in self.panes:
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

    def test_first_run_checks_herdr_before_writing_configuration(self):
        self.relay("remove")
        self.env["HERDR_SOCKET_PATH"] += ".absent"
        proc, see = self.picker()
        see("Check that Herdr is running")
        self.assertEqual(proc.wait(timeout=5), 2)
        self.assertFalse((self.home / "hooks.json").exists())

    def test_same_cli_picker_filters_working_and_foreign_panes(self):
        self.panes["B1"]["cwd"] = "/"
        self.panes["B2"]["agent_status"] = "working"
        for label in self.panes:
            self.hook(label, "SessionStart")
        proc, see = self.picker("--reviewer", "claude")
        screen = see("q Cancel")
        self.assertNotIn(b"B1 ", screen)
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

    def test_switching_a_codex_thread_does_not_queue_a_stale_message(self):
        proc = self.start("B3", "A2")
        self.panes["B3"]["agent_session"]["value"] = "different-thread"
        self.hook("A2", "UserPromptSubmit", prompt="start")
        self.hook("A2", "Stop", last_assistant_message="private")
        self.wait_for_phase(proc, "held")
        proc.terminate()
        out = proc.communicate(timeout=6)[0]
        self.assertIn("unique Herdr pane for B3", out)
        self.assertFalse((self.repo / ".git/queued").exists())
        self.assertNotIn("private", out)

    def test_blocked_handoff_waits_for_explicit_retry_on_the_same_link(self):
        keyboard, terminal = pty.openpty()
        self.addCleanup(os.close, keyboard)
        self.addCleanup(os.close, terminal)
        proc = self.start("B3", "A2", rounds=None, stdin=terminal)
        self.hook("B3", "UserPromptSubmit", prompt="plan")
        self.screen = "──────\n❯ draft\n──────\n"
        self.hook("B3", "Stop", last_assistant_message="assignment")
        self.wait_for_phase(proc, "held")
        self.assertTrue(self.deliveries.empty())
        self.screen = "──────\n❯\n──────\n"
        os.write(keyboard, b"s\n")
        self.assertEqual(self.claude("work"), "assignment")
        self.hook("A2", "Stop", "work", last_assistant_message="report")
        self.assertEqual(self.codex("review"), "report")
        self.assertTrue(self.deliveries.empty())

    def test_shared_codex_daemon_misreporting_the_selected_id_on_another_pane(self):
        for label in ("A1", "B1", "B2"):
            self.hook(label, "SessionStart")
        self.panes["B1"]["agent_session"] = self.panes["B2"].pop("agent_session")
        out = self.relay("A1", "B2", "--message", "private", code=2)
        self.assertIn("--no-daemon", out)
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_missing_duplicate_busy_or_wrong_checkout_never_gets_a_message(self):
        self.hook("A1", "SessionStart")
        self.hook("B1", "SessionStart")
        original = self.panes["A1"]
        self.panes["A2"]["agent_session"] = original["agent_session"]
        for changes in [dict(), dict(agent_status="blocked"), dict(cwd="/"), dict(agent_session=None)]:
            self.panes["A1"] = original | changes
            out = self.relay("A1", "B1", "--message", "private", code=2)
            self.assertNotIn("private", out)
            self.assertNotIn("native-", out)
            self.panes.pop("A2", None)
        self.assertTrue(self.deliveries.empty())
        self.assertFalse((self.repo / ".git/queued").exists())

    def test_draft_or_command_is_never_submitted_to_claude(self):
        self.hook("A1", "SessionStart")
        self.hook("B1", "SessionStart")
        for message in ["/morning", "  !ls", "answer\x1b[201~", "first\rsecond", "plain"]:
            if message == "plain":
                self.screen = "──────\n❯ private draft\x1b[2m suggestion\x1b[0m\n──────\n"
            out = self.relay("A1", "B1", "--message", message, code=2)
            self.assertNotIn("private", out)
            self.assertIn("empty Claude prompt" if message == "plain" else "control character", out)
        self.assertTrue(self.deliveries.empty())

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
        proc = self.start("B3", "A2")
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
        self.hook("A2", "UserPromptSubmit", prompt="start")
        self.hook("A2", "Stop", last_assistant_message="private reply")
        self.wait_for_phase(proc, "paused")
        self.assertEqual(self.linked(), 2)
        proc.terminate()
        out = proc.communicate(timeout=8)[0]
        self.assertIn("could not queue", out)
        self.assertNotIn("private reply", out)
        self.assertNotIn("native-", out)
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
