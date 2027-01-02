"""Bounded, checkout-local delivery history. Never record prompts or provider data."""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import __version__

SCHEMA = """
CREATE TABLE IF NOT EXISTS diagnostics (
    id INTEGER PRIMARY KEY, at TEXT, version TEXT, event TEXT
);
"""


def record(db: sqlite3.Connection, event: str):
    """Write alongside the state transition that produced this event."""
    when = datetime.now().astimezone().isoformat(timespec="milliseconds")
    db.execute("INSERT INTO diagnostics(at,version,event) VALUES(?,?,?)", (when, __version__, event))
    db.execute("DELETE FROM diagnostics WHERE id <= last_insert_rowid() - 200")


def history(home: Path) -> list[str]:
    """Do not take the link lock or create a database just to read the log."""
    path = home / "sessions.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostics'"
        ).fetchone():
            return []
        return [
            f"{at}  {version}  {event}"
            for at, version, event in db.execute("SELECT at,version,event FROM diagnostics ORDER BY id")
        ]
