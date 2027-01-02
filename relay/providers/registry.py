"""Checkout-local terminal identities and atomic delivery to a single pair."""

import os
import sqlite3
import time
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Literal, NamedTuple

from relay import Stop

# One handoff at a time. A reviewer can also answer the user while the writer works.
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    label TEXT PRIMARY KEY, provider TEXT, native TEXT, pid INTEGER, started REAL,
    busy TEXT, UNIQUE(provider, native)
);
CREATE TABLE IF NOT EXISTS link (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner INTEGER,
    writer TEXT, reviewer TEXT, target TEXT, phase TEXT,
    request TEXT, body TEXT
);
CREATE TABLE IF NOT EXISTS pending (
    sender TEXT PRIMARY KEY, request TEXT, body TEXT
);
CREATE TRIGGER IF NOT EXISTS clear_pending AFTER DELETE ON link
BEGIN DELETE FROM pending; END;
CREATE TABLE IF NOT EXISTS background_tasks (
    sender TEXT, task TEXT, PRIMARY KEY(sender,task)
);
CREATE TRIGGER IF NOT EXISTS clear_tasks AFTER DELETE ON link
BEGIN DELETE FROM background_tasks; END;
"""
PREFIX = {"claude": "A", "codex": "B"}
PAUSE_WORD = "RELAY_PAUSE"
SessionState = Literal["idle", "working", "linked"]


def reference(value: str | None) -> str | None:
    return sha256(value.encode(errors="replace")).hexdigest()[:16] if value else None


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


@dataclass(frozen=True, slots=True)
class TerminalSession:
    """Immutable picker snapshot. No message text or request IDs are needed here."""

    label: str
    provider: str
    native: str = field(repr=False)
    pid: int
    started: float
    state: SessionState


@dataclass(frozen=True, slots=True)
class Selection:
    writer: TerminalSession
    reviewer: TerminalSession

    def __post_init__(self):
        if self.writer.label == self.reviewer.label or (
            self.writer.provider == self.reviewer.provider
            and self.writer.native == self.reviewer.native
        ):
            raise Stop("Choose two different sessions.")
        for member in self.members:
            if member.state != "idle":
                raise Stop(f"{member.label} is {member.state}. Choose idle sessions.")

    @property
    def members(self):
        return self.writer, self.reviewer

    def peer(self, sender: TerminalSession) -> TerminalSession:
        if sender == self.writer:
            return self.reviewer
        if sender == self.reviewer:
            return self.writer
        raise Stop("Unknown sender for this link.")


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

    def reset(self):
        """A new hook installation must rediscover sessions, even if a CLI daemon survived."""
        with self._db as db:
            db.execute("DELETE FROM link")
            db.execute("DELETE FROM sessions")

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
                raise Stop("Session changed during selection. Run relay to choose again.")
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

    def detach(self):
        with self._db as db:
            db.execute("DELETE FROM link WHERE owner=?", (os.getpid(),))
        self._attached = None

    def pause(self, sender: TerminalSession, reply: str | None) -> bool:
        with self._db as db:
            changed = db.execute(
                """UPDATE link SET phase='waiting',target=NULL,request=NULL,body=NULL
                   WHERE owner=? AND phase='done' AND target=? AND body IS ?""",
                (os.getpid(), sender.label, reply),
            )
            if changed.rowcount:
                db.execute("DELETE FROM pending")
            return bool(changed.rowcount)

    def latest_guidance(self) -> str | None:
        row = self._db.execute(
            """SELECT pending.body FROM link
               JOIN pending ON pending.sender=link.reviewer
               JOIN sessions ON sessions.label=link.writer
               WHERE link.owner=? AND link.phase='running' AND link.target=link.writer AND sessions.busy!=''""",
            (os.getpid(),),
        ).fetchone()
        return row["body"] if row else None

    def dispatch(self, member: TerminalSession, message: str, *, now=False) -> bool:
        if not self._attached or member not in self._attached.members:
            raise Stop("Cannot dispatch to an unselected session.")
        with self._db as db:
            if now:
                # The implementer may finish while we check the destination.
                # Claim only the same private reply, and only on explicit send.
                db.execute("BEGIN IMMEDIATE")
                if member != self._attached.writer or self.latest_guidance() != message:
                    return False
                db.execute("DELETE FROM pending WHERE sender=?", (self._attached.reviewer.label,))
                db.execute(
                    "UPDATE link SET phase='steering',target=writer,request=NULL,body=?",
                    (message,),
                )
                return True
            changed = db.execute(
                """UPDATE link SET phase='sent',target=:label,request=NULL,body=:body
                   WHERE owner=:owner AND :label IN (writer,reviewer) AND (
                       (phase='opening' AND :label=reviewer) OR
                       (phase='done' AND target!=:label AND body=:body)
                   )""",
                dict(label=member.label, body=message, owner=os.getpid()),
            )
            if changed.rowcount:
                return True
            # A new instruction may have reached the reviewer since reply().
            if db.execute(
                "SELECT 1 FROM link WHERE owner=? AND phase IN ('running','done','paused','held')",
                (os.getpid(),),
            ).fetchone():
                return False
            raise Stop("Selected sessions changed. No handoff.")

    def reply(self, timeout: float | None, on_wait=None) -> tuple[TerminalSession, str | None]:
        end = None if timeout is None else time.monotonic() + timeout
        last_queued = last_pause = None
        while end is None or time.monotonic() < end:
            row = self._db.execute(
                """SELECT link.*, (
                       SELECT pending.request FROM pending, sessions
                       WHERE pending.sender=link.reviewer AND pending.body IS NOT NULL
                         AND sessions.label=link.writer AND sessions.busy!=''
                   ) AS queued FROM link WHERE owner=?""",
                (os.getpid(),),
            ).fetchone()
            if (
                not self._attached
                or not row
                or row["phase"] == "stopped"
                or not all(alive(s.pid) for s in self._attached.members)
            ):
                raise Stop("One of the selected sessions closed or changed. Disconnected.")
            if on_wait:
                queued = row["queued"]
                issue = row["body"] if row["phase"] == "paused" else None
                on_wait(
                    row["phase"],
                    queued is not None and queued != last_queued,
                    issue if issue != last_pause else None,
                )
                last_queued, last_pause = queued, issue
            if row["phase"] == "done":
                for member in self._attached.members:
                    if row["target"] == member.label and row["request"]:
                        return member, row["body"]
                raise Stop("Mismatched handoff. No reply accepted.")
            time.sleep(0.08)
        raise Stop("Timed out waiting for a session hook. Disconnected without retrying.")

    def _suspend(self, label, reason):
        # Keep the two identities. Unmatched input and its eventual reply stay local.
        self._db.execute(
            """UPDATE link SET phase='paused',target=NULL,request=NULL,body=?
               WHERE ? IN (writer,reviewer) AND phase!='stopped'""",
            (f"{label} · {reason}", label),
        )

    def delivery_failed(self, member, message, *, submitted):
        """Only a reply known to be unsent can be retried."""
        with self._db as db:
            if submitted:
                db.execute(
                    """UPDATE link SET phase='paused',body='Check delivery in the receiving pane.',
                       target=NULL,request=NULL WHERE owner=? AND phase IN ('sent','steering')
                       AND target=? AND body=?""",
                    (os.getpid(), member.label, message),
                )
            else:
                db.execute(
                    """UPDATE link SET phase='held' WHERE owner=? AND phase='done'
                       AND target!=? AND body=?""",
                    (os.getpid(), member.label, message),
                )

    def retry_held(self):
        with self._db as db:
            db.execute("UPDATE link SET phase='done' WHERE owner=? AND phase='held'", (os.getpid(),))

    def discard_held(self):
        with self._db as db:
            db.execute(
                """UPDATE link SET phase='waiting',target=NULL,request=NULL,body=NULL
                   WHERE owner=? AND phase='held'""",
                (os.getpid(),),
            )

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
            # Repeated start hooks for the same linked process do not end its turn.
            if row["pid"] == key.pid and (
                compact
                or db.execute("SELECT 1 FROM link WHERE ? IN (writer,reviewer)", (label,)).fetchone()
            ):
                return label
            db.execute("UPDATE link SET phase='stopped' WHERE ? IN (writer,reviewer)", (label,))
            db.execute(
                "UPDATE sessions SET pid=?,busy='',started=? WHERE label=?",
                (key.pid, time.time(), label),
            )
            return label

    def submit(
        self, key: SessionKey, request: str | None, prompt: str, *, notification: str | None = None
    ) -> str | None:
        """Match a prompt without steering it. Return a label only on late registration."""
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT label,pid,busy FROM sessions WHERE provider=? AND native=?", key[:2]
            ).fetchone()
            if not row and request and notification is None:
                label = self._register(key)
                self._busy(label, request)
                return label
            if not row or row["busy"] is None or row["pid"] != key.pid:
                return None
            # A task that finishes mid-turn reuses Claude's current prompt ID.
            if notification is not None and row["busy"] == reference(request):
                return None
            label = row["label"]
            self._busy(label, request)
            # After a Stop with jobs still running, Claude starts a fresh prompt.
            # Only a job named by that Stop can continue the same handoff.
            if row["busy"] == "background":
                known = db.execute(
                    "SELECT 1 FROM background_tasks WHERE sender=? AND task=?",
                    (label, reference(notification)),
                ).fetchone()
                db.execute("DELETE FROM background_tasks WHERE sender=?", (label,))
                if request and known:
                    db.execute(
                        "UPDATE link SET request=? WHERE phase='running' AND target=?", (request, label)
                    )
                    return None
            link = db.execute("SELECT * FROM link WHERE ? IN (writer,reviewer)", (label,)).fetchone()
            if not link or not alive(link["owner"]):
                return None
            manual = bool(request and notification is None and prompt.strip())
            phase = link["phase"]
            if phase == "stopped":
                return None
            if phase == "paused":
                # Wait for both old turns to drain before either chat starts a fresh exchange.
                other = link["writer"] if label == link["reviewer"] else link["reviewer"]
                if (
                    not manual
                    or row["busy"]
                    or db.execute(
                        "SELECT 1 FROM sessions WHERE label=? AND busy!=''", (other,)
                    ).fetchone()
                ):
                    return None
                db.execute("DELETE FROM pending")
            first = manual and phase in ("waiting", "paused")
            follow_up = manual and label == link["reviewer"]
            expected = False
            in_flight = phase in ("sent", "steering")
            if in_flight and label == link["target"]:
                body = link["body"]
                # Claude's composer drops trailing spaces and normalizes pasted line endings.
                expected = prompt == body or (
                    key.provider == "claude" and prompt.rstrip() == body.replace("\r\n", "\n").rstrip()
                )
            if follow_up and not expected and link["target"] == link["writer"]:
                # Owner questions never take the implementer's turn. Hold a completed
                # report if the reviewer began typing just before its dispatch.
                db.execute("DELETE FROM pending WHERE sender=?", (label,))
                if phase in ("done", "held"):
                    self._hold(link["writer"], link["request"], link["body"] or "")
                    db.execute("UPDATE link SET phase='running',body=NULL")
                return None
            if follow_up and in_flight and not expected and key.provider == "codex":
                # A typed prompt can precede the expected Codex queue item.
                return None
            if not (
                request
                and (first or expected or (follow_up and phase in ("running", "done", "held")))
                and (not row["busy"] or follow_up or phase == "steering")
            ):
                self._suspend(
                    label,
                    "Unmatched task notification" if notification is not None else "Unexpected input",
                )
                return None
            db.execute("UPDATE link SET phase='running',target=?,request=?,body=NULL", (label, request))
        return None

    def _hold(self, label, request, reply):
        # Batch consecutive reports from the implementer. SQL concatenation
        # preserves NULL, so a pause or an empty turn keeps the batch local.
        if reply.rstrip().rsplit("\n", 1)[-1].strip() in ("", PAUSE_WORD):
            reply = None
        self._db.execute(
            """INSERT INTO pending VALUES(?,?,?) ON CONFLICT(sender) DO UPDATE SET
               request=excluded.request, body=pending.body || ? || excluded.body""",
            (label, request, reply, "\n\n"),
        )

    def _complete(self, label, request, reply):
        db = self._db
        link = db.execute(
            "SELECT * FROM link WHERE phase IN ('sent','running','steering') AND ? IN (writer,reviewer)",
            (label,),
        ).fetchone()
        if not link or not alive(link["owner"]):
            return
        if label == link["reviewer"] and link["target"] == link["writer"]:
            # Only s + Enter may read this slot for delivery. It expires with the writer's turn.
            if reply and reply.rstrip().rsplit("\n", 1)[-1].strip() not in ("", PAUSE_WORD):
                db.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?)", (label, request, reply))
        elif link["phase"] in ("sent", "steering"):
            if link["phase"] == "steering":
                self._hold(label, request, reply)
            return
        elif label == link["target"] and request == link["request"]:
            self._hold(label, request, reply)
        else:
            return
        if (
            link["phase"] != "running"
            or db.execute(
                "SELECT 1 FROM sessions WHERE label IN (?,?) AND busy!=''",
                (link["writer"], link["reviewer"]),
            ).fetchone()
        ):
            return
        # Only the agent with the active turn can hand off automatically.
        ready = db.execute("SELECT * FROM pending WHERE sender=?", (link["target"],)).fetchone()
        if ready:
            db.execute("DELETE FROM pending")
            db.execute(
                "UPDATE link SET phase='done',request=?,body=?",
                (ready["request"], ready["body"]),
            )

    def finish(self, key: SessionKey, request, reply=None, *, background=(), closed=False):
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
            if background:
                # Retire the previous prompt ID before a later notification starts a new one.
                db.execute("UPDATE sessions SET busy='background' WHERE label=?", (label,))
                db.executemany(
                    """INSERT OR IGNORE INTO background_tasks
                       SELECT ?,? FROM link WHERE ? IN (writer,reviewer)""",
                    [(label, reference(task), label) for task in background],
                )
                return
            db.execute("UPDATE sessions SET busy=? WHERE label=?", (None if closed else "", label))
            if isinstance(reply, str) and request:
                self._complete(label, request, reply)
            elif closed:
                db.execute("UPDATE link SET phase='stopped' WHERE ? IN (writer,reviewer)", (label,))
            elif (
                request
                and db.execute(
                    "SELECT 1 FROM link WHERE reviewer=? AND target=writer AND phase='running'",
                    (label,),
                ).fetchone()
            ):
                # Cancelling a private question must not cancel the implementer's handoff.
                self._complete(label, request, "")
            else:
                self._suspend(label, "Turn interrupted or incomplete")
