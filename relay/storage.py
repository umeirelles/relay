"""Single-checkout state. Persist dispatch first, then accept one result per attempt."""

import json
import sqlite3
import time
from dataclasses import asdict, replace

from relay.model import Attempt, Evidence, Job, Message, Models, Stop, reference

# The constant key in one_active gives all unfinished jobs a single slot per checkout.
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, rev INTEGER NOT NULL, phase TEXT NOT NULL, state TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON jobs ((1))
    WHERE phase NOT IN ('done','abandoned');
CREATE TABLE IF NOT EXISTS events (
    job TEXT NOT NULL REFERENCES jobs(id), rev INTEGER NOT NULL,
    kind TEXT NOT NULL, at REAL NOT NULL, round INTEGER NOT NULL,
    note TEXT NOT NULL, attempt TEXT, patch TEXT NOT NULL,
    sender TEXT, signal TEXT, message TEXT, session TEXT, request TEXT, pid INTEGER, trace TEXT,
    PRIMARY KEY(job,rev)
) WITHOUT ROWID;
CREATE UNIQUE INDEX IF NOT EXISTS one_reply ON events(job,sender,session,request)
    WHERE request IS NOT NULL;
"""


def prepare(db, readonly):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not version and not readonly:
        db.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA}\nPRAGMA user_version=1;\nCOMMIT;")
    elif version != 1:
        raise Stop("Unsupported journal version. Open it with the matching Relay version.")
    # The optional column keeps 0.5 readers and writers compatible. A log query never migrates.
    if not any(row[1] == "trace" for row in db.execute("PRAGMA table_info(events)")):
        if readonly:
            return False
        db.execute("ALTER TABLE events ADD COLUMN trace TEXT")
    return True


def serialize(job: Job):
    data = asdict(job)
    for key in ("blocked_role", "question", "evidence"):
        if data[key] is None:
            del data[key]
    return json.dumps(data)


def deserialize(raw):
    data = json.loads(raw)
    data["base"] = tuple(data["base"])
    if data["check"]:
        data["check"] = tuple(data["check"])
    data["models"] = Models(**data["models"])
    if data["pending"]:
        data["pending"] = Attempt(**data["pending"])
    if data.get("evidence"):
        data["evidence"] = Evidence(**data["evidence"])
    return Job(**data)


class Journal:
    def __init__(self, root, readonly=False):
        path = root / "runs.sqlite3"
        if readonly and not path.is_file():
            raise Stop("No saved task in this checkout.")
        self.db = sqlite3.connect(
            path.as_uri() + "?mode=ro" if readonly else str(path),
            uri=readonly,
            timeout=4,
            isolation_level="IMMEDIATE",
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if not readonly:
            self.db.execute("PRAGMA synchronous=FULL")
        try:
            self.has_trace = prepare(self.db, readonly)
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def current(self, required=True):
        row = self.db.execute("SELECT state FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
        if row is None and required:
            raise Stop("No saved task in this checkout.")
        return deserialize(row[0]) if row else None

    def events(self, state, *, after=-1):
        rows = self.db.execute(
            "SELECT rev, at, round, kind, note FROM events WHERE job=? AND rev>? AND rev<=? ORDER BY rev",
            (state.id, after, state.rev),
        )
        return [dict(row) for row in rows]

    def timeline(self, job):
        """Keep conversation text, free-form errors and command output out of shareable logs."""
        trace = "trace" if self.has_trace else "NULL AS trace"
        rows = self.db.execute(
            f"""SELECT rev,at,round,kind,attempt,patch,sender,session,request,pid,{trace}
                FROM events WHERE job=? AND rev<=? ORDER BY rev""",
            (job.id, job.rev),
        )
        for row in rows:
            event = dict(row)
            metadata = json.loads(event.pop("trace") or "{}")
            sender = event.pop("sender")
            if sender:
                event["provider"] = sender
            for key in ("session", "request"):
                event[key] = reference(event[key])
            event.update(metadata)
            yield {k: v for k, v in event.items() if v is not None}

    def messages(self, state, *, after=-1) -> list[Message]:
        """A revision cursor avoids rescanning the conversation on every live turn."""
        rows = self.db.execute(
            """SELECT rev, sender, signal, message FROM events
               WHERE job=? AND rev>? AND rev<=? AND message IS NOT NULL ORDER BY rev""",
            (state.id, after, state.rev),
        )
        return [
            Message(rev=r["rev"], sender=r["sender"], message=r["message"], signal=r["signal"])
            for r in rows
        ]

    def create(self, job: Job):
        with self.db:
            self.db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?)",
                (job.id, job.rev, job.phase, serialize(job)),
            )
            self._event(job, "created", "Task recorded")
        return job

    def save(self, job: Job, kind, note, *, attempt=None, receipt=None, result=None, trace=None) -> Job:
        """A stale revision or duplicate provider reply rolls back the entire transition."""
        saved = replace(job, rev=job.rev + 1, updated=time.time())
        with self.db:
            # Matching the revision here prevents a stale snapshot from overwriting a newer one.
            row = self.db.execute(
                "UPDATE jobs SET rev=?,phase=?,state=? WHERE id=? AND rev=?",
                (saved.rev, saved.phase, serialize(saved), job.id, job.rev),
            )
            if row.rowcount != 1:
                raise Stop("Stale job revision. Reload the current task.")
            self._event(saved, kind, note, attempt, receipt, result, trace)
        return saved

    def _event(self, job, kind, note, attempt=None, receipt=None, result=None, trace=None):
        receipt = receipt or {}
        result = result or {}
        if attempt:
            trace = dict(trace or {}, action=attempt.action)
        try:
            self.db.execute(
                """INSERT INTO events(job,rev,kind,at,round,note,attempt,patch,
                   sender,signal,message,session,request,pid,trace)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job.id,
                    job.rev,
                    kind,
                    job.updated,
                    job.round,
                    note if len(note) <= 240 else note[:239] + "…",
                    attempt.id if attempt else None,
                    job.patch,
                    receipt.get("provider"),
                    result.get("signal"),
                    result.get("message"),
                    receipt.get("session"),
                    receipt.get("request"),
                    receipt.get("pid"),
                    json.dumps(trace) if trace else None,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if receipt.get("request") and exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise Stop("Duplicate provider result. The pending turn was not advanced.") from exc
            raise
