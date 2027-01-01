"""Run one job. Publish a transition only after the journal commits it."""

from .conversation import Conversation, Signal, parse_reply
from .model import TERMINAL, Job, Stop


class Coordinator:
    def __init__(self, db, job: Job, workspace, emit):
        self.db, self.job = db, job
        self.workspace, self.emit = workspace, emit
        self.conversation = Conversation(db.messages)
        self.checked_patch = None  # Only reuse a successful check from this run.

    def save(self, job, kind, note, **event):
        # Dispatch creates the attempt and completion clears it. Both events need its ID.
        attempt = job.pending or self.job.pending
        self.job = self.db.save(job, kind, note, attempt=attempt, **event)
        self.emit(note)
        return self.job

    def inspect(self):
        key, patch = self.workspace.snapshot(self.job.base)
        self.job.verify_patch(key)
        return patch

    def resume(self, *, answer=None, retry=False, keep_edits=False):
        key, _ = self.workspace.snapshot(self.job.base)
        job = self.job.resume(key, answer=answer, retry=retry, keep_edits=keep_edits)
        if answer is not None:
            answer = answer.strip()
            self.save(
                job,
                "answered",
                answer,
                receipt={"provider": "user"},
                result={"signal": "ANSWER", "message": answer},
            )
            return
        note = "Restoring the task in new sessions"
        if self.job.pending:
            note = (
                "Previous read-only review interrupted"
                if self.job.outstanding == "review"
                else "Retry authorized"
            )
        self.save(job, "resumed", note)

    def check(self, timeout):
        job = self.save(self.job.begin(), "dispatch", "Running check")
        token = job.pending.id
        code, tail, log = self.workspace.check(job.check, job.round, token, timeout)
        self.inspect()
        self.checked_patch = None if code else job.patch
        self.save(
            job.checked(token, code, tail),
            "check_failed" if code else "checked",
            f"Check FAILED   ·   exit {code}   ·   {log}" if code else "Check PASSED",
        )

    def turn(self, pair, patch):
        job = self.job.begin()
        role = job.role
        name = job.agent
        prompt = self.conversation.prompt(self.job, patch)
        # Persist the attempt before sending so recovery can detect a crash during an edit.
        job = self.save(job, "dispatch", f"\n{name}   ·   {role}   ·   round {job.round}")
        token = job.pending.id
        text, receipt = pair.send(name, prompt)
        reply = parse_reply(role, text)
        key, current = self.workspace.snapshot(job.base)
        message = reply["message"]
        event = dict(result=reply, receipt=receipt)

        if reply["signal"] == Signal.BLOCKED:
            self.save(job.block(token, message, key), "blocked", message, **event)
            raise Stop('A decision is required. Use relay resume --answer "your decision".')
        if reply["signal"] == Signal.FAILED:
            self.save(job.fail(token, message, key), "failed", message, **event)
            raise Stop(f"{name} reported a failure. No handoff.")
        if reply["signal"] == Signal.APPROVED:
            if job.check_result in (None, 0):
                return current, (job.approve(token, message, key), event)
            reply["signal"] = Signal.HANDOFF
            message = "Approval withheld because the check failed.\n" + message

        self.save(
            job.handoff(token, key, checked_patch=self.checked_patch), "handoff", message, **event
        )
        return current, None

    def run(self, pair, *, rounds, timeout):
        limit = self.job.round + rounds
        try:
            with pair:
                self.save(
                    self.job,
                    "connected",
                    f"{self.job.executor} executes   ·   {self.job.reviewer} reviews",
                )
                patch = self.inspect()
                while True:
                    if self.job.phase == "execute" and self.job.round >= limit:
                        raise Stop("Round limit reached. Use relay resume to continue this task.")
                    if self.job.phase == "check":
                        self.check(timeout)
                        continue
                    patch, approval = self.turn(pair, patch)
                    if approval:
                        break
            # A process may still write while shutting down.
            self.inspect()
            approved, event = approval
            self.save(approved, "approved", approved.reason or "Approved", **event)
        except (Exception, KeyboardInterrupt) as exc:
            if self.job.phase not in TERMINAL and not self.job.paused:
                reason = str(exc) or "Interrupted"
                self.save(self.job.pause(reason), "paused", reason)
            raise
