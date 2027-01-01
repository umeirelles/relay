"""Shared job vocabulary. No dependencies on adapters, persistence or UI."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, NotRequired, TypedDict

TERMINAL = frozenset(("done", "abandoned"))
PEER = {"codex": "claude", "claude": "codex"}
EMPTY = sha256(b"").hexdigest()
Phase = Literal["execute", "check", "review", "blocked", "done", "abandoned"]


class Stop(Exception):
    """A controlled stop leaves the working files and durable job available."""


@dataclass(frozen=True, slots=True)
class RunOptions:
    action: str
    timeout: int
    rounds: int
    answer: str | None = None
    retry: bool = False
    keep_edits: bool = False


class Attempt(TypedDict):
    id: str
    action: str
    started: float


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


class Evidence(TypedDict):
    patch: str
    exit_code: int
    output_tail: str


class Job(TypedDict):
    id: str
    rev: int
    created: float
    updated: float
    phase: Phase
    paused: bool
    pending: Attempt | None
    task: str
    round: int
    base: list[str]
    executor: str
    reviewer: str
    models: dict[str, str | None]
    patch: str
    check: list[str] | None
    reason: str
    handoffs: int
    evidence: NotRequired[Evidence | None]
    question: NotRequired[str]
    blocked_role: NotRequired[str]
