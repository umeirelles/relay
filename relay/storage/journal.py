"""Single-checkout state. Persist dispatch first, then accept one result per attempt."""

import json
import sqlite3
import time
import uuid

from relay.core.model import TERMINAL, Message, Stop

from .schema import prepare


class Journal:
    def __init__(self, root, readonly=False):
        self.root = root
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
            "SELECT * FROM events WHERE job=? AND rev>? AND rev<=? ORDER BY rev",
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
        sender, signal, message = None, None, None
        r = receipt or {}
        if kind == "answered":
            sender, signal, message = "user", "ANSWER", note
        elif receipt:
            sender = receipt["provider"]
            if result:
                signal, message = result["signal"], result["message"]
        try:
            self.db.execute(
                """INSERT INTO events(job,rev,kind,at,round,note,attempt,patch,
                       sender,signal,message,session,request,pid)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    state["id"],
                    state["rev"],
                    kind,
                    state["updated"],
                    state["round"],
                    note if len(note) <= 240 else note[:239] + "…",
                    token,
                    state["patch"],
                    sender,
                    signal,
                    message,
                    r.get("session"),
                    r.get("request"),
                    r.get("pid"),
                ),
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
        next_state.update(rev=state["rev"] + 1, updated=time.time())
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
