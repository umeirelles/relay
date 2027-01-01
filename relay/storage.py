"""Single-checkout state. Persist dispatch first, then accept one result per attempt."""

import json
import sqlite3
import time
import uuid

from relay.model import TERMINAL, Message, Stop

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
    sender TEXT, signal TEXT, message TEXT, session TEXT, request TEXT, pid INTEGER,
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
            prepare(self.db, readonly)
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def current(self, required=True):
        row = self.db.execute("SELECT state FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
        if row is None and required:
            raise Stop("No saved task in this checkout.")
        return json.loads(row[0]) if row else None

    def events(self, state, *, after=-1):
        rows = self.db.execute(
            "SELECT rev, at, round, kind, note FROM events WHERE job=? AND rev>? AND rev<=? ORDER BY rev",
            (state["id"], after, state["rev"]),
        )
        return [dict(row) for row in rows]

    def messages(self, state, *, after=-1) -> list[Message]:
        """A revision cursor avoids rescanning the conversation on every live turn."""
        rows = self.db.execute(
            """SELECT rev, sender, signal, message FROM events
               WHERE job=? AND rev>? AND rev<=? AND message IS NOT NULL ORDER BY rev""",
            (state["id"], after, state["rev"]),
        )
        return [Message(**row) for row in rows]

    def create(self, initial):
        now = time.time()
        state = dict(initial, rev=0, created=now, updated=now, pending=None, paused=False)
        with self.db:
            self.db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?)",
                (state["id"], 0, state["phase"], json.dumps(state)),
            )
            self._event(state, "created", "Task recorded", None)
        return state

    def _event(self, state, kind, note, token, receipt=None, result=None):
        r = receipt or {}
        body = result or {}
        if kind == "answered":
            r = {"provider": "user"}
            body = {"signal": "ANSWER", "message": note}
        event = dict(
            job=state["id"],
            rev=state["rev"],
            at=state["updated"],
            round=state["round"],
            kind=kind,
            patch=state["patch"],
            attempt=token,
            note=note if len(note) <= 240 else note[:239] + "…",
            sender=r.get("provider"),
            session=r.get("session"),
            request=r.get("request"),
            pid=r.get("pid"),
            signal=body.get("signal"),
            message=body.get("message"),
        )
        try:
            self.db.execute(
                """INSERT INTO events(job,rev,kind,at,round,note,attempt,patch,
                   sender,signal,message,session,request,pid)
                   VALUES(:job,:rev,:kind,:at,:round,:note,:attempt,:patch,
                   :sender,:signal,:message,:session,:request,:pid)""",
                event,
            )
        except sqlite3.IntegrityError as exc:
            if receipt and exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise Stop("Duplicate provider result. The pending turn was not advanced.") from exc
            raise

    def begin(self, state, action, note, **changes):
        if action != state["phase"] or state["pending"] or action not in {"execute", "check", "review"}:
            raise Stop("There is no free turn for this action.")
        attempt = dict(id=uuid.uuid4().hex, action=action, started=time.time())
        self.change(state, "dispatch", note, dispatch=attempt, **changes)
        return attempt["id"]

    def change(
        self, state, kind, note, *, dispatch=None, finish=None, result=None, receipt=None, **changes
    ):
        """Compare against the durable revision. No post-commit notification can reapply a result."""
        if state["phase"] in TERMINAL:
            raise Stop("This task has already ended.")
        current = state["pending"]
        if (finish and dispatch) or "pending" in changes:
            raise Stop("Invalid transition.")
        if finish is not None and (not current or current["id"] != finish):
            raise Stop("Stale or duplicate result. Nothing changed.")
        if current and not finish and kind != "paused":
            raise Stop("Still waiting for the preceding attempt.")
        next_state = dict(state, **changes)
        # Keep the 0.5 checkpoint format, deriving its pause flag in one place.
        next_state.update(
            rev=state["rev"] + 1,
            updated=time.time(),
            paused=kind in ("paused", "blocked", "failed"),
        )
        if next_state["phase"] != "blocked":
            next_state.pop("blocked_role", None)
        if dispatch:
            next_state["pending"] = dispatch
        if finish:
            next_state["pending"] = None
        token = (dispatch or current or {}).get("id")
        with self.db:
            row = self.db.execute(
                "UPDATE jobs SET rev=?,phase=?,state=? WHERE id=? AND rev=?",
                (
                    next_state["rev"],
                    next_state["phase"],
                    json.dumps(next_state),
                    state["id"],
                    state["rev"],
                ),
            )
            if row.rowcount != 1:
                raise Stop("Stale job revision. Reload the current task.")
            self._event(next_state, kind, note, token, receipt, result)
        state.clear()
        state.update(next_state)
