"""A result can advance its originating attempt once, even across connections."""

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from relay.model import Job, Stop
from relay.storage import Journal
from relay.workflow import Coordinator


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Journal(self.root)
        self.addCleanup(self.store.close)
        self.seed = Job(
            id="one",
            task="Fix",
            base=("commit", "main"),
            executor="codex",
            reviewer="claude",
            check=("verify",),
        )
        self.job = self.store.create(self.seed)

    def test_stale_revision_cannot_commit(self):
        second = Journal(self.root)
        self.addCleanup(second.close)
        old = second.current()
        self.job = self.store.save(self.job.begin(), "dispatch", "pending")
        with self.assertRaisesRegex(Stop, "Stale job"):
            second.save(old.begin(), "dispatch", "pending")
        self.assertEqual(self.store.current(), self.job)
        self.assertEqual(len(second.events(self.job)), 2)

    def test_same_result_id_cannot_be_consumed_twice(self):
        receipt = dict(provider="codex", session="s1", request="r1", pid=1)
        first = self.store.save(self.job.begin(), "dispatch", "pending")
        blocked = self.store.save(
            first.block(first.pending.id, "decision", first.patch),
            "blocked",
            "decision",
            receipt=receipt,
        )
        resumed = self.store.save(blocked.resume(blocked.patch, answer="retry"), "answered", "retry")
        before = self.store.save(resumed.begin(), "dispatch", "new turn")
        with self.assertRaisesRegex(Stop, "duplicate result"):
            before.handoff(first.pending.id, "patch")
        candidate = before.handoff(before.pending.id, "patch")
        with self.assertRaisesRegex(Stop, "Duplicate provider"):
            self.store.save(candidate, "handoff", "late reply", receipt=receipt)
        self.assertEqual(before, self.store.current())
        self.assertEqual(before.pending.action, "execute")
        self.store.save(candidate, "handoff", "current reply", receipt={**receipt, "request": "r2"})
        self.assertEqual(self.store.current().phase, "check")

    def test_failure_halfway_rolls_back_whole_transition(self):
        before = self.store.save(self.job.begin(), "dispatch", "start")
        token = before.pending.id
        self.store.db.execute("""CREATE TRIGGER test_failure BEFORE INSERT ON events
                               BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
        emitted = []
        coordinator = Coordinator(self.store, before, None, emitted.append)
        with self.assertRaises(sqlite3.IntegrityError):
            coordinator.save(before.handoff(token, "patch"), "handoff", "saved")
        self.assertIs(coordinator.job, before)
        self.assertEqual(emitted, [])
        self.assertEqual(self.store.current(), before)
        self.assertEqual(self.store.current().pending.id, token)
        self.assertEqual(len(self.store.events(before)), 2)

    def test_unfinished_job_reserves_checkout(self):
        self.store.save(self.job.pause("interrupted"), "paused", "interrupted")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create(replace(self.seed, id="another"))
        self.assertEqual(self.store.current().id, "one")

    def test_terminal_job_rejects_late_writes(self):
        ended = self.store.save(self.job.abandon(), "abandoned", "stopped")
        with self.assertRaisesRegex(Stop, "already ended"):
            ended.resume(ended.patch)
        with self.assertRaisesRegex(Stop, "Stale job"):
            self.store.save(self.job.begin(), "dispatch", "late")

    def test_event_label_does_not_decide_if_job_is_paused(self):
        job = self.store.save(self.job.pause("interrupted"), "timeout", "stopped")
        self.assertTrue(self.store.current().paused)
        job = self.store.save(job.resume(job.patch), "resumed", "ready")
        self.assertFalse(self.store.current().paused)

    def test_trace_excludes_free_text_and_raw_provider_ids(self):
        marker = "PRIVATE-CONTENT"
        current = self.store.save(
            self.job,
            "handoff",
            marker,
            receipt=dict(provider="codex", session=marker, request=marker, pid=7),
            result=dict(signal="HANDOFF", message=marker),
        )
        event = list(self.store.timeline(current))[-1]
        self.assertNotIn(marker, str(event))
        self.assertEqual(event["pid"], 7)
        self.assertEqual(len(event["session"]), 16)
        self.assertEqual(len(event["request"]), 16)
        self.assertEqual(self.store.messages(current)[0]["message"], marker)

    def test_legacy_log_is_read_only_until_next_write(self):
        self.store.db.execute("ALTER TABLE events DROP COLUMN trace")
        reader = Journal(self.root, readonly=True)
        self.addCleanup(reader.close)
        self.assertFalse(reader.has_trace)
        self.assertEqual(next(reader.timeline(self.job))["kind"], "created")
        writer = Journal(self.root)
        self.addCleanup(writer.close)
        saved = writer.save(self.job.begin(), "dispatch", "pending", trace={"duration_ms": 10})
        self.assertEqual(list(writer.timeline(saved))[-1]["duration_ms"], 10)
        self.assertEqual(writer.current(), saved)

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
        view = replace(self.job, rev=10000)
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
        def record(job, message):
            return self.store.save(
                job,
                "answered",
                message,
                receipt={"provider": "user"},
                result={"signal": "ANSWER", "message": message},
            )

        body = "First question\n" + "abc" * 200
        snapshot = record(self.job, body)
        current = record(snapshot, "Two")
        self.assertEqual([m["message"] for m in self.store.messages(snapshot)], [body])
        self.assertEqual(
            [m["message"] for m in self.store.messages(current, after=snapshot.rev)], ["Two"]
        )
        self.store.save(current.abandon(), "abandoned", "done")
        other = self.store.create(replace(self.seed, id="two"))
        other = record(other, "Other job")
        self.assertEqual([m["message"] for m in self.store.messages(other)], ["Other job"])
        self.assertLess(len(self.store.events(current)[1]["note"]), len(body))

    def test_message_write_failure_rolls_back_attempt_and_event(self):
        snapshot = self.store.save(self.job.begin(), "dispatch", "sending")
        token = snapshot.pending.id
        self.store.db.execute("""CREATE TRIGGER refuse_message BEFORE INSERT ON events WHEN NEW.message IS NOT NULL
                              BEGIN SELECT RAISE(ABORT,'injected failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save(
                snapshot.handoff(token, "patch"),
                "handoff",
                "hello",
                attempt=snapshot.pending,
                result={"message": "hello", "signal": "HANDOFF"},
                receipt={"provider": "codex", "session": "s", "request": "r", "pid": 1},
            )
        self.assertEqual(self.store.current(), snapshot)
        self.assertEqual(self.store.current().pending.id, token)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM events").fetchone()[0], 2)
        self.assertEqual(self.store.messages(snapshot), [])
