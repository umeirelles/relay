"""One immutable job snapshot. Each transition produces the next candidate for storage."""

import time
import uuid
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Literal, TypedDict

TERMINAL = frozenset(("done", "abandoned"))
PEER = {"codex": "claude", "claude": "codex"}
EMPTY = sha256(b"").hexdigest()
Phase = Literal["execute", "check", "review", "blocked", "done", "abandoned"]


class Stop(Exception):
    """A controlled stop leaves the working files and durable job available."""

    def __init__(self, message, *, category=None, exit_code=None):
        super().__init__(message)
        self.category = category
        self.exit_code = exit_code


def elapsed_ms(start):
    return round((time.monotonic() - start) * 1000, 2)


def reference(value):
    """Provider identifiers are external input. Export only a stable, short fingerprint."""
    return sha256(value.encode(errors="replace")).hexdigest()[:16] if value else None


class Receipt(TypedDict):
    provider: str
    session: str
    request: str
    pid: int


class Message(TypedDict):
    rev: int
    sender: str
    message: str
    signal: str


@dataclass(frozen=True, slots=True)
class Models:
    codex: str | None = None
    claude: str | None = None


@dataclass(frozen=True, slots=True)
class Attempt:
    action: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class Evidence:
    patch: str
    exit_code: int
    output_tail: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Job:
    """Transitions return new snapshots so a failed save leaves the last committed job intact."""

    task: str
    base: tuple[str, str]
    executor: str
    reviewer: str
    models: Models = Models()
    check: tuple[str, ...] | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:20])
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    rev: int = 0
    round: int = 0
    handoffs: int = 0
    phase: Phase = "execute"
    patch: str = EMPTY
    pending: Attempt | None = None
    evidence: Evidence | None = None
    paused: bool = False
    reason: str = ""
    question: str | None = None
    blocked_role: str | None = None

    def __post_init__(self):
        if self.executor not in PEER or self.reviewer != PEER[self.executor]:
            raise Stop("The executor and reviewer must be different providers.")

    @classmethod
    def start(
        cls,
        *,
        task: str,
        base: tuple[str, str],
        executor: str,
        initiator: str | None = None,
        patch: str = EMPTY,
        check: tuple[str, ...] | None = None,
        models: Models = Models(),
    ):
        """The first speaker determines the first turn, never who may edit or approve."""
        if executor not in PEER or (initiator is not None and initiator not in PEER):
            raise Stop("Unknown provider for this task.")
        if not task.strip():
            raise Stop("Provide one non-empty task.")
        job = cls(
            task=task,
            base=base,
            executor=executor,
            reviewer=PEER[executor],
            patch=patch,
            check=check,
            models=models,
        )
        if initiator == job.reviewer:
            return replace(job, phase=job._before_review(patch))
        return job

    def _before_review(self, patch: str) -> Phase:
        return "check" if self.check and patch != EMPTY else "review"

    @property
    def role(self):
        if self.phase not in ("execute", "review"):
            raise Stop("No agent turn is available.")
        return "executor" if self.phase == "execute" else "reviewer"

    @property
    def agent(self):
        return self.executor if self.role == "executor" else self.reviewer

    @property
    def outstanding(self):
        return self.pending.action if self.pending else None

    @property
    def check_result(self) -> int | None:
        if self.evidence and self.evidence.patch == self.patch:
            return self.evidence.exit_code
        return None

    def verify_patch(self, patch):
        if patch != self.patch:
            raise Stop(
                "Files changed outside the executor turn.",
                category="checkout_changed",
            )

    def begin(self):
        if self.pending or self.paused or self.phase not in ("execute", "check", "review"):
            raise Stop("There is no free turn for this action.")
        if self.phase == "review" and self.check and self.patch != EMPTY and self.check_result is None:
            raise Stop("Required check evidence is missing or stale.")
        return replace(self, pending=Attempt(self.phase), round=self.round + (self.phase == "execute"))

    def _finish(self, token, **changes):
        # Each retry gets a new token so a late reply cannot finish the new attempt.
        if (
            not self.pending
            or self.pending.id != token
            or self.pending.action != self.phase
            or self.paused
        ):
            raise Stop("Stale or duplicate result. Nothing changed.")
        if self.phase != "execute" and "patch" in changes:
            self.verify_patch(changes["patch"])
        return replace(self, pending=None, **changes)

    def handoff(self, token, patch):
        if self.role == "reviewer":
            return self._finish(token, phase="execute", patch=patch, handoffs=self.handoffs + 1)
        reuse = patch == self.patch and self.check_result == 0
        phase = "review" if reuse else self._before_review(patch)
        return self._finish(
            token,
            phase=phase,
            patch=patch,
            handoffs=self.handoffs + 1,
            evidence=self.evidence if reuse else None,
        )

    def checked(self, token, code, tail):
        if self.phase != "check":
            raise Stop("No check is pending.")
        return self._finish(token, phase="review", evidence=Evidence(self.patch, code, tail))

    def block(self, token, question, patch):
        return self._finish(
            token, phase="blocked", paused=True, question=question, blocked_role=self.role, patch=patch
        )

    def fail(self, token, reason, patch):
        return self._finish(token, paused=True, reason=reason, patch=patch)

    def approve(self, token, message, patch):
        if self.phase != "review":
            raise Stop("Only the reviewer may approve.")
        if self.patch == EMPTY:
            raise Stop("No patch to approve. No approval recorded.")
        if self.check and self.check_result != 0:
            raise Stop("The required check has not passed.")
        return self._finish(token, phase="done", reason=message, patch=patch)

    def pause(self, reason):
        """Keep an uncertain attempt pending until the user chooses how to continue."""
        if self.phase in TERMINAL or self.paused:
            raise Stop("This task is already stopped.")
        return replace(self, paused=True, reason=reason)

    def resume(self, patch, *, answer=None, retry=False, keep_edits=False):
        if self.phase in TERMINAL:
            raise Stop("This task has already ended.")
        writer = self.outstanding == "execute"
        if not writer:
            self.verify_patch(patch)
        phase = self.phase
        if phase == "blocked":
            if not (answer or "").strip():
                raise Stop(self.question or "A decision is required.")
            if self.blocked_role not in ("reviewer", "executor"):
                raise Stop("Missing question owner. No turn dispatched.")
            phase = "review" if self.blocked_role == "reviewer" else "execute"
        elif answer is not None:
            raise Stop("This task has no pending question.")
        # Only a read-only review can be retried automatically against the same patch.
        if self.outstanding in ("execute", "check"):
            if not retry:
                raise Stop("An unfinished action may have had side effects.")
        elif retry or keep_edits:
            raise Stop("There is no interrupted writer or check to retry.")
        if keep_edits and not writer:
            raise Stop("Only an interrupted writer can use --keep-edits.")
        if writer and patch != self.patch and not keep_edits:
            raise Stop("Edits found after interruption. They have been left untouched.")

        # The environment can change between runs even when Git sees the same patch.
        if phase == "review":
            phase = self._before_review(patch)
        # Keep a failure for the returning writer, never a pass from a previous run.
        keep_failure = phase == "execute" and patch == self.patch and self.check_result not in (None, 0)
        return replace(
            self,
            phase=phase,
            patch=patch,
            evidence=self.evidence if keep_failure else None,
            pending=None,
            paused=False,
            question="",
            blocked_role=None,
            reason="",
        )

    def abandon(self):
        if self.phase in TERMINAL:
            raise Stop("This task has already ended.")
        return replace(
            self,
            phase="abandoned",
            pending=None,
            paused=False,
            question="",
            blocked_role=None,
            reason="Stopped by user. Files retained.",
        )
