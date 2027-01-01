"""Advance a single job. The only writer is the executor."""

from .conversation import Conversation, Signal, parse_reply
from .model import TERMINAL, Job, Stop, check_passed

ROLES = {"execute": "executor", "review": "reviewer"}


class Coordinator:
    def __init__(self, db, job: Job, workspace, emit):
        self.db, self.job = db, job
        self.workspace, self.emit = workspace, emit
        self.conversation = Conversation(db.messages)
        self.checked_patch = None  # Only reuse a successful check from this run.

    def save(self, kind, note, **changes):
        self.db.change(self.job, kind, note, **changes)
        self.emit(note)

    def begin(self, note, **changes):
        token = self.db.begin(self.job, self.job["phase"], note, **changes)
        self.emit(note)
        return token

    def inspect(self, *, writing=False):
        key, patch = self.workspace.snapshot(self.job["base"])
        if not writing and key != self.job["patch"]:
            raise Stop(
                "Files changed outside the executor turn. Inspect the checkout before continuing."
            )
        return key, patch

    def resume(self, *, answer=None, retry=False, keep_edits=False):
        """Resolve an interruption before launching either provider."""
        job = self.job
        pending = job["pending"]
        action = pending["action"] if pending else None
        if job["phase"] == "blocked":
            if not (answer or "").strip():
                raise Stop(job["question"] + '  Use relay resume --answer "your decision".')
        elif answer is not None:
            raise Stop("This task has no pending question.")
        if action in ("execute", "check") and not retry:
            raise Stop(
                "An unfinished action may have had side effects. Inspect it before relay resume --retry."
            )
        if (retry or keep_edits) and action not in ("execute", "check"):
            raise Stop("There is no interrupted writer or check to retry.")
        if keep_edits and action != "execute":
            raise Stop("Only an interrupted writer can use --keep-edits.")

        key, _ = self.inspect(writing=retry)
        if key != job["patch"] and not keep_edits:
            raise Stop(
                "Edits found after interruption. Only a writer can resume with --retry --keep-edits."
            )
        if answer is not None:
            phase = "review" if job["blocked_role"] == "reviewer" else "execute"
            self.save("answered", answer.strip(), phase=phase, question="", reason="")
            return
        note = "Restoring the task in new sessions"
        if pending:
            note = "Previous read-only review interrupted" if action == "review" else "Retry authorized"
        self.save("resumed", note, finish=pending["id"] if pending else None, patch=key, reason="")

    def check(self, timeout):
        job = self.job
        token = self.begin("Running check")
        code, tail, log = self.workspace.check(job["check"], job["round"], token, timeout)
        self.inspect()
        self.checked_patch = None if code else job["patch"]
        self.save(
            "check_failed" if code else "checked",
            f"Check FAILED   ·   exit {code}   ·   {log}" if code else "Check PASSED",
            phase="review",
            finish=token,
            evidence={"exit_code": code, "output_tail": tail, "patch": job["patch"]},
        )

    def turn(self, pair, patch):
        job = self.job
        role = ROLES[job["phase"]]
        writer = role == "executor"
        name = job[role]
        number = job["round"] + int(writer)
        prompt = self.conversation.prompt(role, job, patch)
        token = self.begin(f"\n{name}   ·   {role}   ·   round {number}", round=number)
        text, receipt = pair.send(name, prompt)
        reply = parse_reply(role, text)
        key, current = self.inspect(writing=writer)
        completed = dict(finish=token, result=reply, receipt=receipt, patch=key)
        message = reply["message"]

        if reply["signal"] == Signal.BLOCKED:
            self.save(
                "blocked", message, phase="blocked", question=message, blocked_role=role, **completed
            )
            raise Stop('A decision is required. Use relay resume --answer "your decision".')
        if reply["signal"] == Signal.FAILED:
            self.save("failed", message, reason=message, **completed)
            raise Stop(f"{name} reported a failure. No handoff.")
        if reply["signal"] == Signal.APPROVED:
            if not current:
                raise Stop("No patch to approve. No approval recorded.")
            if not job["check"] or check_passed(job):
                return current, completed
            reply["signal"] = Signal.HANDOFF
            message = "Approval withheld because the check failed.\n" + message

        phase = "execute"
        if writer:
            phase = "review"
            if key != self.checked_patch:
                self.checked_patch = None
                completed["evidence"] = None
                if current and job["check"]:
                    phase = "check"
        self.save("handoff", message, phase=phase, handoffs=job["handoffs"] + 1, **completed)
        return current, None

    def run(self, pair, *, rounds, timeout):
        job = self.job
        limit = job["round"] + rounds
        try:
            with pair:
                self.save("connected", f"{job['executor']} executes   ·   {job['reviewer']} reviews")
                _, patch = self.inspect()
                while True:
                    phase = job["phase"]
                    if phase == "execute" and job["round"] >= limit:
                        raise Stop("Round limit reached. Use relay resume to continue this task.")
                    if phase == "check":
                        self.check(timeout)
                        continue
                    if phase not in ROLES:
                        raise Stop("Unexpected checkpoint. No turn dispatched.")
                    if phase == "review" and patch and job["check"]:
                        if (job.get("evidence") or {}).get("patch") != job["patch"]:
                            raise Stop("Required check evidence is missing or stale.")
                    patch, approval = self.turn(pair, patch)
                    if approval:
                        break
            # A process may still write while shutting down.
            self.inspect()
            message = approval["result"]["message"]
            self.save("approved", message or "Approved", phase="done", reason=message, **approval)
        except (Exception, KeyboardInterrupt) as exc:
            if job["phase"] not in TERMINAL and not job["paused"]:
                reason = str(exc) or "Interrupted"
                self.save("paused", reason, reason=reason)
            raise
