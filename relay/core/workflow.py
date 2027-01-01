"""Own one job and pass finished messages between two independent sessions."""

from pathlib import Path

from .model import TERMINAL, Job, RunOptions, Stop
from .prompts import Conversation
from .protocol import Signal, parse_reply
from .recovery import recover


class Coordinator:
    def __init__(self, db, state: Job, options: RunOptions, workspace, observe):
        self.db, self.state, self.options = db, state, options
        self.workspace, self.observe = workspace, observe
        self.conversation = Conversation()
        self.passed = None

    def save(self, kind, note, **values):
        self.db.change(self.state, kind, note, **values)
        self.observe(note)

    def begin(self, action, note, **changes):
        token = self.db.begin(self.state, action, note, **changes)
        self.observe(note)
        return token

    def inspect(self, expected=True):
        key, patch = self.workspace.snapshot(self.state["base"])
        if expected and key != self.state["patch"]:
            raise Stop(
                "Files changed outside the executor turn. Inspect the checkout before continuing."
            )
        return key, patch

    def check(self):
        s = self.state
        token = self.begin("check", f"Checking with {Path(s['check'][0]).name}")
        code, tail, log = self.workspace.check(s["check"], s["round"], token, self.options.timeout)
        self.inspect()
        self.passed = None if code else s["patch"]
        self.save(
            "failed" if code else "checked",
            f"Check FAILED   ·   exit {code}   ·   {log}" if code else "Check PASSED",
            phase="review",
            finish=token,
            evidence={"exit_code": code, "output_tail": tail, "patch": s["patch"]},
        )

    def turn(self, pair, role, patch):
        s = self.state
        name = s[role]
        writer = role == "executor"
        n = s["round"] + int(writer)
        messages = self.db.messages(s, after=self.conversation.cursor(role))
        prompt = self.conversation.prompt(role, s, patch, messages)
        token = self.begin(s["phase"], f"\n{name}   ·   {role}   ·   round {n}", round=n)
        text, receipt = pair.send(name, prompt)
        reply = parse_reply(role, text)
        key, current = self.inspect(expected=not writer)
        details = dict(finish=token, result=reply, receipt=receipt, patch=key)
        message = reply["message"]
        if reply["signal"] == Signal.BLOCKED:
            self.save(
                "blocked",
                message,
                phase="blocked",
                question=message,
                blocked_role=role,
                paused=True,
                **details,
            )
            raise Stop('A decision is required. Use relay resume --answer "your decision".')
        if reply["signal"] == Signal.FAILED:
            self.save("failed", message, reason=message, paused=True, **details)
            raise Stop(f"{name} reported a failure. No handoff.")

        if reply["signal"] == Signal.APPROVED:
            if not current:
                raise Stop("No patch to approve. No approval recorded.")
            if not s["check"] or s["evidence"]["exit_code"] == 0:
                return current, details
            # A failed user check gates acceptance, never the discussion.
            reply["signal"] = Signal.HANDOFF
            message = "Approval withheld because the check failed.\n" + message

        phase = "execute"
        if writer:
            if key != s["patch"]:
                self.passed = None
            needs_check = current and s["check"] and self.passed != key
            phase = "check" if needs_check else "review"
            if self.passed != key:
                details["evidence"] = None
        self.save("handoff", message, phase=phase, handoffs=s["handoffs"] + 1, **details)
        return current, None

    def drive(self, pair):
        s = self.state
        until = s["round"] + self.options.rounds
        _, patch = self.inspect()
        while True:
            match s["phase"]:
                case "check":
                    self.check()
                    continue
                case "execute":
                    if s["round"] >= until:
                        raise Stop("Round limit reached. Use relay resume to continue this task.")
                    role = "executor"
                case "review":
                    ev = s.get("evidence")
                    if patch and s["check"] and (not ev or ev["patch"] != s["patch"]):
                        raise Stop("Required check evidence is missing or stale.")
                    role = "reviewer"
                case _:
                    raise Stop("Unexpected checkpoint. No turn dispatched.")
            # The verified output of this turn is the input to the next.
            patch, approval = self.turn(pair, role, patch)
            if approval:
                return approval

    def run(self, pair):
        s = self.state
        try:
            if self.options.action == "resume":
                recover(s, self.options, self.inspect, self.save)
            with pair:
                self.save("connected", f"{s['executor']} executes   ·   {s['reviewer']} reviews")
                approval = self.drive(pair)
            self.inspect()
            message = approval["result"]["message"]
            self.save("approved", message or "Approved", phase="done", reason=message, **approval)
        except (Exception, KeyboardInterrupt) as exc:
            if s["phase"] not in TERMINAL and not s["paused"]:
                reason = str(exc) or "Interrupted"
                self.save("paused", reason, paused=True, reason=reason)
            raise
