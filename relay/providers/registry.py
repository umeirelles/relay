"""Checkout-local terminal identities and atomic delivery to a single pair."""

import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple

from relay.model import PEER, Receipt, Stop, reference

# The mailbox holds at most one turn. Other sessions only record availability.
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    label TEXT PRIMARY KEY, provider TEXT, native TEXT, pid INTEGER, started REAL,
    busy TEXT, UNIQUE(provider, native)
);
CREATE TABLE IF NOT EXISTS link (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner INTEGER,
    writer TEXT, reviewer TEXT, target TEXT, phase TEXT,
    token TEXT, request TEXT, body TEXT
);
"""
PREFIX = {"claude": "A", "codex": "B"}
SessionState = Literal["idle", "working", "linked"]


def alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class SessionKey(NamedTuple):
    provider: str
    native: str
    pid: int


class Submission(NamedTuple):
    label: str
    kind: Literal["first", "registered", "handoff"]
    message: str = ""


@dataclass(frozen=True, slots=True)
class TerminalSession:
    """Immutable picker snapshot. No message text or request IDs are needed here."""

    label: str
    provider: str
    native: str = field(repr=False)
    pid: int
    started: float
    state: SessionState

    def diagnostics(self):
        return dict(provider=self.provider, pid=self.pid, session=reference(self.native))

    def receipt(self, request: str) -> Receipt:
        return Receipt(provider=self.provider, pid=self.pid, session=self.native, request=request)


@dataclass(frozen=True, slots=True)
class Selection:
    writer: TerminalSession
    reviewer: TerminalSession

    def __post_init__(self):
        if (
            PEER.get(self.writer.provider) != self.reviewer.provider
            or self.writer.label == self.reviewer.label
        ):
            raise Stop("Choose exactly one Claude and one Codex session.")
        for member in self.members:
            if member.state != "idle":
                raise Stop(f"{member.label} is {member.state}. Choose idle sessions.")

    @property
    def members(self):
        return self.writer, self.reviewer

    def for_provider(self, provider: str) -> TerminalSession:
        for member in self.members:
            if member.provider == provider:
                return member
        raise Stop("Unknown provider for this link.")


class SessionRegistry:
    """Keep the existing SQLite layout private. Each state change is one transaction."""

    def __init__(self, home: Path):
        self._db = sqlite3.connect(home / "sessions.sqlite3", timeout=4)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._attached: Selection | None = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        try:
            if self._attached:
                self.detach()
        finally:
            self._db.close()

    def sessions(self) -> dict[str, TerminalSession]:
        link = self._db.execute("SELECT owner,writer,reviewer FROM link").fetchone()
        linked = (link["writer"], link["reviewer"]) if link and alive(link["owner"]) else ()
        rows = self._db.execute("SELECT * FROM sessions WHERE busy IS NOT NULL ORDER BY started")
        result = {}
        for row in rows:
            if alive(row["pid"]):
                label = row["label"]
                state: SessionState = (
                    "linked" if label in linked else "working" if row["busy"] else "idle"
                )
                result[label] = TerminalSession(
                    label, row["provider"], row["native"], row["pid"], row["started"], state
                )
        return result

    def attach(self, selection: Selection, *, native_prompt: bool = True):
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            available = self.sessions()
            if any(s.state == "linked" for s in available.values()):
                raise Stop("This checkout already has a linked pair.")
            if any(available.get(s.label) != s for s in selection.members):
                raise Stop("Session changed during selection. Check relay sessions.")
            db.execute("DELETE FROM link")
            db.execute(
                """INSERT INTO link(singleton,owner,writer,reviewer,phase)
                   VALUES(1,?,?,?,?)""",
                (
                    os.getpid(),
                    selection.writer.label,
                    selection.reviewer.label,
                    "waiting" if native_prompt else "opening",
                ),
            )
        self._attached = selection

    def detach(self) -> bool:
        if self._attached is None:
            return False
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT phase FROM link WHERE owner=?", (os.getpid(),)).fetchone()
            db.execute("DELETE FROM link WHERE owner=?", (os.getpid(),))
        self._attached = None
        return bool(row and row["phase"] == "done")

    def dispatch(self, member: TerminalSession, message: str, token: str | None):
        if not self._attached or member not in self._attached.members:
            raise Stop("Cannot dispatch to an unselected session.")
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            if token is None:
                # The user typed the first prompt. Release it only after the job is journaled.
                changed = db.execute(
                    "UPDATE link SET phase='running',body=? WHERE owner=? AND phase='first' AND target=?",
                    (message, os.getpid(), member.label),
                )
                if changed.rowcount:
                    request = db.execute("SELECT request FROM link").fetchone()[0]
                    self._busy(member.label, request)
            else:
                phase = "sent" if member.provider == "codex" else "ready"
                changed = db.execute(
                    """UPDATE link SET phase=:phase,target=:label,token=:token,request=NULL,body=:body
                       WHERE owner=:owner AND :label IN (writer,reviewer) AND (
                           (phase='opening' AND :label=reviewer) OR
                           (phase='done' AND target!=:label)
                       )""",
                    dict(phase=phase, label=member.label, token=token, body=message, owner=os.getpid()),
                )
            if not changed.rowcount:
                raise Stop("Selected sessions changed. No handoff.")

    def _wait(self, phase: Literal["first", "done"], timeout: float):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            row = self._db.execute("SELECT * FROM link WHERE owner=?", (os.getpid(),)).fetchone()
            if (
                not self._attached
                or not row
                or row["phase"] == "stopped"
                or not all(alive(s.pid) for s in self._attached.members)
            ):
                raise Stop("Session interrupted or received unexpected input. Disconnected.")
            if row["phase"] == phase:
                for member in self._attached.members:
                    if row["target"] == member.label and row["request"]:
                        return member, row["body"], row["request"]
                raise Stop("Mismatched handoff. No reply accepted.")
            time.sleep(0.08)
        raise Stop("Timed out waiting for a session hook. Disconnected without retrying.")

    def first_prompt(self, timeout: float) -> tuple[TerminalSession, str]:
        member, task, _ = self._wait("first", timeout)
        return member, task

    def reply(self, member: TerminalSession, timeout: float) -> tuple[str, Receipt]:
        target, text, request = self._wait("done", timeout)
        if target != member:
            raise Stop("Mismatched handoff. No reply accepted.")
        return text, member.receipt(request)

    def _busy(self, label, request):
        self._db.execute("UPDATE sessions SET busy=? WHERE label=?", (reference(request) or "?", label))

    def _register(self, key: SessionKey) -> str:
        count = self._db.execute(
            "SELECT count(*) FROM sessions WHERE provider=?", (key.provider,)
        ).fetchone()[0]
        label = PREFIX[key.provider] + str(count + 1)
        self._db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,'')", (label, *key, time.time()))
        return label

    def register(self, key: SessionKey, compact=False) -> str:
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT label,pid FROM sessions WHERE provider=? AND native=?", key[:2]
            ).fetchone()
            if not row:
                return self._register(key)
            label = row["label"]
            if not compact or row["pid"] != key.pid:
                db.execute("UPDATE link SET phase='stopped' WHERE ? IN (writer,reviewer)", (label,))
                db.execute(
                    "UPDATE sessions SET pid=?,busy='',started=? WHERE label=?",
                    (key.pid, time.time(), label),
                )
            return label

    def reviewing(self, key: SessionKey) -> bool:
        row = self._db.execute(
            """SELECT owner FROM link JOIN sessions ON reviewer=label
               WHERE provider=? AND native=? AND pid=? AND busy IS NOT NULL""",
            key,
        ).fetchone()
        return bool(row and alive(row["owner"]))

    def submit(
        self, key: SessionKey, request: str | None, prompt: str, wake: str | None, automatic: bool
    ) -> Submission | None:
        """Accept one native submission. Keep unlinked text out of the database."""
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT label,pid,busy FROM sessions WHERE provider=? AND native=?", key[:2]
            ).fetchone()
            if not row and request and not automatic:
                # Hooks loaded after startup. This turn only registers the session.
                label = self._register(key)
                self._busy(label, request)
                return Submission(label, "registered")
            if not row or row["busy"] is None or row["pid"] != key.pid:
                if wake:
                    raise Stop("No active session for this handoff.")
                return None
            label = row["label"]
            link = db.execute("SELECT * FROM link WHERE ? IN (writer,reviewer)", (label,)).fetchone()
            if not link or not alive(link["owner"]):
                if wake:
                    raise Stop("This handoff is no longer active.")
                self._busy(label, request)
                return None
            if request and not row["busy"]:
                if link["phase"] == "waiting" and not automatic and prompt.strip():
                    db.execute(
                        "UPDATE link SET phase='first',target=?,request=?,body=?",
                        (label, request, prompt),
                    )
                    return Submission(label, "first")
                if link["phase"] == "first":
                    raise Stop("The other prompt already started this task.")
                if (
                    link["phase"] == "sent"
                    and label == link["target"]
                    and wake
                    and wake == link["token"]
                ):
                    self._busy(label, request)
                    db.execute("UPDATE link SET phase='running',request=?,body=NULL", (request,))
                    return Submission(label, "handoff", link["body"])
            db.execute("UPDATE link SET phase='stopped'")
        raise Stop("Relay disconnected. Check relay status before continuing.")

    def first_context(self, label, request):
        while True:
            row = self._db.execute(
                "SELECT * FROM link WHERE target=? AND request=?", (label, request)
            ).fetchone()
            if not row or not alive(row["owner"]):
                break
            if row["phase"] == "running":
                return ("Implementer" if label == row["writer"] else "Reviewer"), row["body"]
            if row["phase"] != "first":
                break
            time.sleep(0.1)
        raise Stop("Relay disconnected before the first turn.")

    def finish(self, key: SessionKey, request, reply=None, *, background=False, closed=False):
        """Ignore stale results and terminate a link on cancellation or incomplete output."""
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT label,busy FROM sessions WHERE provider=? AND native=? AND pid=? AND busy IS NOT NULL",
                key,
            ).fetchone()
            if not row or (not closed and request and row["busy"] != reference(request)):
                return
            label = row["label"]
            if not background:
                db.execute("UPDATE sessions SET busy=? WHERE label=?", (None if closed else "", label))
            if not background and isinstance(reply, str) and reply.strip() and request:
                db.execute(
                    """UPDATE link SET phase='done',body=?
                              WHERE phase='running' AND target=? AND request=?""",
                    (reply, label, request),
                )
            else:
                db.execute("UPDATE link SET phase='stopped' WHERE ? IN (writer,reviewer)", (label,))

    def claim_wakeup(self, key: SessionKey) -> str | None:
        row = self._db.execute(
            """SELECT owner,token FROM link JOIN sessions ON target=label
               WHERE provider=? AND native=? AND pid=? AND phase='ready'""",
            key,
        ).fetchone()
        if row and alive(row["owner"]):
            with self._db as db:
                sent = db.execute(
                    "UPDATE link SET phase='sent' WHERE phase='ready' AND token=?", (row["token"],)
                )
            if sent.rowcount:
                return row["token"]
        return None
