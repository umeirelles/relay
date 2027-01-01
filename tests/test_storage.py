"""A result can advance its originating attempt once, even across connections."""

import sqlite3
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from relay.core.model import EMPTY, Stop
from relay.storage.journal import Journal


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Journal(self.root)
        self.addCleanup(self.store.close)
        self.seed = dict(id="one", phase="execute", round=0, patch=EMPTY)
        self.job = self.store.create(self.seed)

    def test_stale_revision_cannot_commit(self):
        second = Journal(self.root)
        self.addCleanup(second.close)
        old = second.current()
        self.store.begin(self.job, "execute", "pending", round=1)
        with self.assertRaisesRegex(Stop, "Stale job"):
            second.begin(old, "execute", "pending", round=1)
        self.assertEqual(self.store.current(), self.job)
        self.assertEqual(len(second.events(self.job)), 2)

    def test_same_result_id_cannot_be_consumed_twice(self):
        receipt = dict(provider="codex", session="s1", request="r1")
        first = self.store.begin(self.job, "execute", "pending", round=1)
        self.store.change(
            self.job, "blocked", "decision", finish=first, receipt=receipt, phase="blocked"
        )
        with self.assertRaisesRegex(Stop, "duplicate result"):
            self.store.change(self.job, "blocked", "decision", finish=first, receipt=receipt)
        self.store.change(self.job, "answered", "retry", phase="execute")
        second = self.store.begin(self.job, "execute", "new turn", round=2)
        before = deepcopy(self.job)
        with self.assertRaisesRegex(Stop, "Duplicate provider"):
            self.store.change(
                self.job, "ready", "late reply", finish=second, receipt=receipt, phase="check"
            )
        self.assertEqual(before, self.store.current())
        self.assertEqual(before, self.job)
        self.store.change(
            self.job,
            "ready",
            "current reply",
            finish=second,
            receipt={**receipt, "request": "r2"},
            phase="check",
        )
        self.assertEqual(self.store.current()["phase"], "check")

    def test_failure_halfway_rolls_back_whole_transition(self):
        token = self.store.begin(self.job, "execute", "start", round=1)
        before = deepcopy(self.job)
        self.store.db.execute("""CREATE TRIGGER test_failure BEFORE INSERT ON events
                               BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.change(self.job, "ready", "saved", finish=token, phase="check")
        self.assertEqual(self.store.current(), before)
        self.assertEqual(self.job, before)
        self.assertEqual(self.store.current()["pending"]["id"], token)
        self.assertEqual(len(self.store.events(self.job)), 2)

    def test_unfinished_job_reserves_checkout(self):
        self.store.change(self.job, "paused", "interrupted", paused=True)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create({**self.seed, "id": "another"})
        self.assertEqual(self.store.current()["id"], "one")

    def test_terminal_job_rejects_late_writes(self):
        self.store.change(self.job, "abandoned", "stopped", phase="abandoned")
        with self.assertRaisesRegex(Stop, "already ended"):
            self.store.change(self.job, "resumed", "late", phase="execute")

    def test_unknown_schema_refused(self):
        self.store.db.execute("PRAGMA user_version=200")
        with self.assertRaisesRegex(Stop, "Unsupported journal"):
            Journal(self.root)
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone()[0], 200)

    def test_newest_message_is_an_indexed_range_read(self):
        """A scan over 10k old rows would exceed this generous SQLite instruction budget."""
        db = self.store.db
        with db:
            db.executemany(
                """INSERT INTO events(job,rev,kind,at,round,note,patch,sender,signal,message)
                VALUES('one',?,'handoff',0,1,'note','patch','claude','HANDOFF','text')""",
                ((n,) for n in range(1, 10001)),
            )
        view = dict(self.job, rev=10000)
        self.assertEqual(len(self.store.messages(view)), 10000)
        db.set_progress_handler(lambda: 1, 1000)
        try:
            self.assertEqual([m["rev"] for m in self.store.messages(view, after=9999)], [10000])
            self.assertEqual([e["rev"] for e in self.store.events(view, after=9999)], [10000])
            self.assertFalse(self.store.messages(view, after=10000))
            self.assertFalse(self.store.events(view, after=10000))
        finally:
            db.set_progress_handler(None, 0)

    def test_cursor_is_scoped_to_job_and_committed_revision(self):
        body = "First question\n" + "abc" * 200
        self.store.change(self.job, "answered", body)
        snapshot = deepcopy(self.job)
        self.store.change(self.job, "answered", "Two")
        self.assertEqual([m["message"] for m in self.store.messages(snapshot)], [body])
        self.assertEqual(
            [m["message"] for m in self.store.messages(self.job, after=snapshot["rev"])], ["Two"]
        )
        self.store.change(self.job, "abandoned", "done", phase="abandoned")
        other = self.store.create({**self.seed, "id": "two"})
        self.store.change(other, "answered", "Other job")
        self.assertEqual([m["message"] for m in self.store.messages(other)], ["Other job"])
        self.assertLess(len(self.store.events(self.job)[1]["note"]), len(body))

    def test_message_write_failure_rolls_back_attempt_and_event(self):
        token = self.store.begin(self.job, "execute", "sending", round=1)
        snapshot = deepcopy(self.job)
        self.store.db.execute("""CREATE TRIGGER refuse_message BEFORE INSERT ON events WHEN NEW.message IS NOT NULL
                              BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.change(
                self.job,
                "handoff",
                "hello",
                phase="review",
                finish=token,
                result={"message": "hello", "signal": "HANDOFF"},
                receipt={"provider": "codex", "session": "s", "request": "r"},
            )
        self.assertEqual(self.job, snapshot)
        self.assertEqual(self.store.current(), snapshot)
        self.assertEqual(self.store.current()["pending"]["id"], token)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM events").fetchone()[0], 2)
        self.assertEqual(self.store.messages(self.job), [])
