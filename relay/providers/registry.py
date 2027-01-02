"""Checkout-local terminal identities and atomic delivery to a single pair."""

import os
import sqlite3
import time
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Literal, NamedTuple

from relay import Stop, diagnostics

# One handoff at a time. A reviewer can also answer the user while the writer works.
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    label TEXT PRIMARY KEY, provider TEXT, native TEXT, pid INTEGER, started REAL,
    busy TEXT, UNIQUE(provider, native)
);
CREATE TABLE IF NOT EXISTS inboxes (
    label TEXT PRIMARY KEY, started REAL, path TEXT, confirmed INTEGER DEFAULT 0, ignored TEXT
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
    inbox: str | None = field(default=None, repr=False)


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

    def __init__(self, home: Path, *, inbox: str | None = None):
        self._inbox = inbox
        self._db = sqlite3.connect(home / "sessions.sqlite3", timeout=4)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA + diagnostics.SCHEMA)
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
            db.execute("DELETE FROM inboxes")
            db.execute("DELETE FROM diagnostics")

    def sessions(self) -> dict[str, TerminalSession]:
        link = self._db.execute("SELECT owner,writer,reviewer FROM link").fetchone()
        linked = (link["writer"], link["reviewer"]) if link and alive(link["owner"]) else ()
        rows = self._db.execute(
            """SELECT sessions.*,path FROM sessions LEFT JOIN inboxes USING(label,started)
               WHERE busy IS NOT NULL ORDER BY started"""
        )
        result = {}
        for row in rows:
            if alive(row["pid"]):
                label = row["label"]
                state: SessionState = (
                    "linked" if label in linked else "working" if row["busy"] else "idle"
                )
                result[label] = TerminalSession(
                    label,
                    row["provider"],
                    row["native"],
                    row["pid"],
                    row["started"],
                    state,
                    row["path"],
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
            diagnostics.record(
                db,
                f"Linked · reviewer {selection.reviewer.label} · implementer {selection.writer.label}",
            )
        self._attached = selection

    def detach(self):
        self.cancel_unconfirmed()
        with self._db as db:
            if db.execute("DELETE FROM link WHERE owner=?", (os.getpid(),)).rowcount:
                diagnostics.record(db, "Disconnected")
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
                diagnostics.record(db, f"{sender.label} · Forwarding paused · reply kept local")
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

    def _dispatching(self, member: TerminalSession, now: bool):
        # NULL marks an outstanding native delivery. A 0.5 sender never sets it.
        route = "Codex queue"
        if member.provider == "claude":
            self._db.execute("UPDATE inboxes SET confirmed=NULL WHERE label=?", (member.label,))
            route = "Claude inbox"
        kind = "Send now" if now else "Dispatch"
        diagnostics.record(self._db, f"{member.label} · {kind} · {route}")

    def dispatch(self, member: TerminalSession, message: str, *, now=False) -> bool:
        if not self._attached or member not in self._attached.members:
            raise Stop("Cannot dispatch to an unselected session.")
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            # /clear can reuse both the process and its socket for another chat.
            if self.sessions().get(member.label) != replace(member, state="linked"):
                raise Stop(f"{member.label} changed before delivery.")
            if now:
                # The implementer may finish while we check the destination.
                # Claim only the same private reply, and only on explicit send.
                if member != self._attached.writer or self.latest_guidance() != message:
                    return False
                self._dispatching(member, now)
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
                self._dispatching(member, now)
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
                    row["target"],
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
        # A peer message may still arrive after the link pauses or disconnects.
        row = self._db.execute(
            """SELECT target,body FROM link WHERE phase IN ('sent','steering')
               AND ? IN (writer,reviewer)""",
            (label,),
        ).fetchone()
        if row:
            self._db.execute(
                "UPDATE inboxes SET ignored=? WHERE label=?", (reference(row["body"]), row["target"])
            )
        # Keep the two identities. Unmatched input and its eventual reply stay local.
        changed = self._db.execute(
            """UPDATE link SET phase='paused',target=NULL,request=NULL,body=?
               WHERE ? IN (writer,reviewer) AND phase!='stopped'""",
            (f"{label} · {reason}", label),
        )
        if changed.rowcount:
            diagnostics.record(self._db, f"{label} · Forwarding paused · {reason}")

    def hold_unsent(self, member: TerminalSession, message: str) -> bool:
        """Only a reply known to be unsent can be retried."""
        with self._db as db:
            changed = db.execute(
                """UPDATE link SET phase='held' WHERE owner=? AND phase='done'
                   AND target!=? AND body=?""",
                (os.getpid(), member.label, message),
            )
            if changed.rowcount:
                diagnostics.record(db, f"{member.label} · Reply held before delivery")
            return bool(changed.rowcount)

    def confirmed(self, member: TerminalSession) -> bool:
        return bool(
            self._db.execute(
                "SELECT 1 FROM inboxes WHERE label=? AND started=? AND confirmed=1",
                (member.label, member.started),
            ).fetchone()
        )

    def cancel_unconfirmed(self, reason="Receipt unconfirmed. Check the receiving chat") -> bool:
        """Cancel forwarding only. Claude may still deliver the original message later."""
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT target FROM link WHERE owner=? AND phase IN ('sent','steering')",
                (os.getpid(),),
            ).fetchone()
            if not row:
                return False
            self._suspend(row["target"], reason)
            return True

    def retry_held(self):
        with self._db as db:
            if db.execute(
                "UPDATE link SET phase='done' WHERE owner=? AND phase='held'", (os.getpid(),)
            ).rowcount:
                diagnostics.record(db, "Retry requested")

    def discard_held(self):
        with self._db as db:
            if db.execute(
                """UPDATE link SET phase='waiting',target=NULL,request=NULL,body=NULL
                   WHERE owner=? AND phase='held'""",
                (os.getpid(),),
            ).rowcount:
                diagnostics.record(db, "Unsent reply discarded")

    def _busy(self, label, request):
        self._db.execute("UPDATE sessions SET busy=? WHERE label=?", (reference(request) or "?", label))

    def _record_inbox(self, label: str):
        # Keep the sessions table compatible with hooks from earlier checkouts.
        if self._inbox:
            self._db.execute(
                """INSERT OR REPLACE INTO inboxes(label,started,path)
                   SELECT label,started,? FROM sessions WHERE label=? AND provider='claude'""",
                (self._inbox, label),
            )

    def _register(self, key: SessionKey) -> str:
        count = self._db.execute(
            "SELECT count(*) FROM sessions WHERE provider=?", (key.provider,)
        ).fetchone()[0]
        label = PREFIX[key.provider] + str(count + 1)
        self._db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,'')", (label, *key, time.time()))
        self._record_inbox(label)
        return label

    def register(self, key: SessionKey, compact=False) -> str:
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT label,pid,path FROM sessions LEFT JOIN inboxes USING(label,started)
                   WHERE provider=? AND native=?""",
                key[:2],
            ).fetchone()
            if not row:
                return self._register(key)
            label = row["label"]
            # Repeated start hooks for the same linked process do not end its turn.
            if (
                row["pid"] == key.pid
                and row["path"] == self._inbox
                and (
                    compact
                    or db.execute(
                        "SELECT 1 FROM link WHERE ? IN (writer,reviewer)", (label,)
                    ).fetchone()
                )
            ):
                return label
            db.execute("UPDATE link SET phase='stopped' WHERE ? IN (writer,reviewer)", (label,))
            db.execute(
                "UPDATE sessions SET pid=?,busy='',started=? WHERE label=?",
                (key.pid, time.time(), label),
            )
            self._record_inbox(label)
            return label

    def submit(
        self,
        key: SessionKey,
        request: str | None,
        prompt: str,
        *,
        notification: str | None = None,
        pasted: str | None = None,
    ) -> str | None:
        """Match a prompt without steering it. Return a label only on late registration."""
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT label,pid,busy,path,ignored,confirmed FROM sessions LEFT JOIN inboxes USING(label,started)
                   WHERE provider=? AND native=?""",
                key[:2],
            ).fetchone()
            if not row and request and notification is None:
                label = self._register(key)
                self._busy(label, request)
                return label
            if not row or row["busy"] is None or row["pid"] != key.pid:
                return None
            label = row["label"]
            if row["path"] != self._inbox:
                # An older registration may be learning its first address. Never
                # redirect an active link from one known address to another.
                if row["path"]:
                    db.execute("UPDATE link SET phase='stopped' WHERE ? IN (writer,reviewer)", (label,))
                    db.execute("DELETE FROM inboxes WHERE label=?", (label,))
                self._record_inbox(label)
            link = db.execute("SELECT * FROM link WHERE ? IN (writer,reviewer)", (label,)).fetchone()
            in_flight = bool(link and link["phase"] in ("sent", "steering"))
            addressed = in_flight and link["target"] == label
            expected = addressed and link["body"] == prompt
            # Keep native receipts byte-for-byte exact. Older links typed into
            # Claude's composer, which wrapped pastes and normalized line ends.
            legacy = (
                addressed
                and key.provider == "claude"
                and (not row["path"] or row["confirmed"] is not None)
            )
            if legacy and not expected:
                text = pasted if pasted is not None else prompt
                expected = text.rstrip() == link["body"].replace("\r\n", "\n").rstrip()
            if row["ignored"] and row["ignored"] == reference(prompt) and not expected:
                db.execute("UPDATE inboxes SET ignored=NULL WHERE label=?", (label,))
                self._busy(label, request)
                self._suspend(label, "Late delivery kept local")
                return None
            # A native notification can reuse the ongoing prompt ID. A real inbox
            # message can too, including while the implementer is using a tool.
            if not expected and notification is not None:
                if row["busy"] == reference(request):
                    return None
                # Claude may fold an extra user prompt into ongoing tool work.
                # Its next task notice then carries that newer prompt ID. Keep
                # the original request on the link until a matching Stop.
                if (
                    notification
                    and request
                    and key.provider == "claude"
                    and row["busy"] not in ("", "background")
                    and link
                    and link["phase"] == "running"
                    and link["target"] == label
                ):
                    self._busy(label, request)
                    diagnostics.record(
                        db, f"{label} · Task notification during active turn · prompt changed"
                    )
                    return None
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
            if follow_up and not expected and link["target"] == link["writer"]:
                # Owner questions never take the implementer's turn. Hold a completed
                # report if the reviewer began typing just before its dispatch.
                db.execute("DELETE FROM pending WHERE sender=?", (label,))
                if phase in ("done", "held"):
                    self._hold(link["writer"], link["request"], link["body"] or "")
                    db.execute("UPDATE link SET phase='running',body=NULL")
                return None
            if follow_up and in_flight and not expected:
                # A human prompt can arrive before the expected queue or inbox item.
                return None
            if not (
                request
                and (first or expected or (follow_up and phase in ("running", "done", "held")))
                and (not row["busy"] or follow_up or phase == "steering")
            ):
                if addressed and not expected:
                    shape = "wrapped paste" if pasted is not None else "plain input"
                    diagnostics.record(
                        db,
                        f"{label} · {phase} · {shape} · expected {len(link['body'])} chars, received {len(prompt)}",
                    )
                if not request:
                    reason = "Missing turn ID"
                elif notification is not None:
                    reason = "Unmatched task notification"
                elif expected and row["busy"]:
                    reason = "Previous turn still active"
                else:
                    reason = "Input didn't match the current turn"
                self._suspend(label, reason)
                return None
            if expected:
                db.execute("UPDATE inboxes SET confirmed=1 WHERE label=?", (label,))
                match = "legacy paste" if legacy and pasted is not None else "exact text"
                diagnostics.record(db, f"{label} · Receipt matched · {match}")
            elif first:
                action = "Forwarding resumed" if phase == "paused" else "Turn started"
                diagnostics.record(db, f"{label} · {action}")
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
            diagnostics.record(db, f"{ready['sender']} · Turn complete")
            db.execute("DELETE FROM pending")
            db.execute(
                "UPDATE link SET phase='done',request=?,body=?",
                (ready["request"], ready["body"]),
            )

    def finish(self, key: SessionKey, request, reply=None, *, background=(), closed=False):
        """Ignore stale results and pause on interrupted or incomplete turns."""
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT label,busy FROM sessions WHERE provider=? AND native=? AND pid=? AND busy IS NOT NULL",
                key,
            ).fetchone()
            if not row:
                # Hooks can load mid-turn. Register a new idle chat, never its earlier reply.
                if (
                    request
                    and isinstance(reply, str)
                    and not closed
                    and not background
                    and not db.execute(
                        "SELECT 1 FROM sessions WHERE provider=? AND native=?", key[:2]
                    ).fetchone()
                ):
                    return self._register(key)
                return None
            label = row["label"]
            if not closed and request:
                matches = row["busy"] == reference(request)
                if key.provider == "claude" and row["busy"] not in ("", "background"):
                    turn = db.execute(
                        "SELECT request FROM link WHERE phase='running' AND target=?", (label,)
                    ).fetchone()
                    # Only the original or latest hook ID may finish this turn.
                    if turn and (matches or request == turn["request"]):
                        request = turn["request"]
                        matches = True
                if not matches:
                    return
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
                if db.execute(
                    "UPDATE link SET phase='stopped' WHERE ? IN (writer,reviewer)", (label,)
                ).rowcount:
                    diagnostics.record(db, f"{label} · Session closed")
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
