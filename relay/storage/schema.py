"""The current job is a checkpoint. Each committed change adds one ordered event."""

from relay.core.model import Stop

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
