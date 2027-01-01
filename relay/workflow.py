"""Run one job. Publish a transition only after the journal commits it."""

import logging
import subprocess
import time
from typing import Protocol, Self

from .conversation import Conversation, Signal, parse_reply
from .model import TERMINAL, Job, Receipt, Stop, elapsed_ms

log = logging.getLogger(__name__)


class AgentPair(Protocol):
    """The coordinator uses the same interface for managed and linked terminals."""

    sessions: list[dict]
    native_prompt: bool

    def __enter__(self) -> Self: ...
    def __exit__(self, kind, exc, tb) -> None: ...
    def send(self, name: str, prompt: str) -> tuple[str, Receipt]: ...
    def failure_details(self, action: str | None) -> dict: ...


def failure_message(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return "Command timed out."
    if isinstance(exc, KeyboardInterrupt):
        return "Interrupted. No automatic continuation."
    return str(exc) or type(exc).__name__


def failure_code(exc, job):
    if isinstance(exc, KeyboardInterrupt):
        return "interrupted"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "check_timeout" if job.outstanding == "check" else "git_timeout"
    if isinstance(exc, Stop):
        return exc.category or ("invalid_reply" if job.pending else "stopped")
    return "io_error" if isinstance(exc, OSError) else "internal_error"


class Coordinator:
    def __init__(self, db, job: Job, workspace, emit):
        self.db, self.job = db, job
        self.workspace, self.emit = workspace, emit
        self.conversation = Conversation(db.messages)
        self.duration_ms: float | None = None
        self.started: float | None = None

    def timed(self, operation, *args):
        start = time.monotonic()
        try:
            return operation(*args)
        finally:
            # Capture failures too, before provider cleanup or a later resume can skew the timing.
            self.duration_ms = elapsed_ms(start)

    def save(self, job, kind, note, *, receipt=None, result=None, **trace):
        # Dispatch creates the attempt and completion clears it. Both events need its ID.
        attempt = job.pending or self.job.pending
        if self.duration_ms is not None:
            trace["duration_ms"] = self.duration_ms
        if self.started is not None and kind in ("approved", "blocked", "failed", "paused"):
            trace["run_ms"] = elapsed_ms(self.started)
        self.job = self.db.save(
            job, kind, note, attempt=attempt, receipt=receipt, result=result, trace=trace
        )
        self.duration_ms = None
        log.debug(
            "job=%s rev=%s event=%s attempt=%s error=%s",
            job.id,
            self.job.rev,
            kind,
            attempt.id if attempt else "-",
            trace.get("error") or "-",
        )
        if kind != "paused":  # The CLI reports the original exception once.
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
        code, tail, filename = self.timed(self.workspace.check, job.check, job.round, token, timeout)
        self.inspect()
        self.save(
            job.checked(token, code, tail),
            "check_failed" if code else "checked",
            f"Check FAILED   ·   exit {code}   ·   {filename}" if code else "Check PASSED",
            exit_code=code,
            error="check_failed" if code else None,
        )

    def turn(self, pair: AgentPair, patch):
        job = self.job.begin()
        role = job.role
        name = job.agent
        # The initiator already has the user's original message in its own terminal.
        prompt = self.conversation.prompt(self.job, patch, include_task=not pair.native_prompt)
        # Persist the attempt before sending so recovery can detect a crash during an edit.
        job = self.save(job, "dispatch", f"\n{name}   ·   {role}   ·   round {job.round}")
        token = job.pending.id
        text, receipt = self.timed(pair.send, name, prompt)
        reply = parse_reply(role, text)
        key, current = self.workspace.snapshot(job.base)
        message = reply["message"]
        event = dict(result=reply, receipt=receipt)

        if reply["signal"] == Signal.BLOCKED:
            self.save(job.block(token, message, key), "blocked", message, **event)
            raise Stop("A decision is required.")
        if reply["signal"] == Signal.FAILED:
            self.save(job.fail(token, message, key), "failed", message, error="agent_failure", **event)
            raise Stop(f"{name} reported a failure. No handoff.")
        if reply["signal"] == Signal.APPROVED:
            if job.check_result in (None, 0):
                return current, (job.approve(token, message, key), event)
            event["error"] = "approval_withheld"
            reply["signal"] = Signal.HANDOFF
            message = "Approval withheld because the check failed.\n" + message

        self.save(job.handoff(token, key), "handoff", message, **event)
        return current, None

    def run(self, pair: AgentPair, *, rounds, timeout):
        limit = self.job.round + rounds
        self.started = time.monotonic()
        try:
            with pair:
                self.save(
                    self.job,
                    "connected",
                    f"{self.job.executor} executes   ·   {self.job.reviewer} reviews",
                    sessions=pair.sessions,
                )
                patch = self.inspect()
                while True:
                    if self.job.phase == "execute" and self.job.round >= limit:
                        raise Stop("Round limit reached.", category="round_limit")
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
            if self.job.phase in TERMINAL or self.job.paused:
                raise
            reason = failure_message(exc)
            try:
                self.save(
                    self.job.pause(reason),
                    "paused",
                    reason,
                    error=failure_code(exc, self.job),
                    exit_code=getattr(exc, "exit_code", None),
                    **pair.failure_details(self.job.outstanding),
                )
            except Exception as secondary:
                exc.add_note(f"Warning   Could not save the pause ({failure_message(secondary)}).")
            raise
