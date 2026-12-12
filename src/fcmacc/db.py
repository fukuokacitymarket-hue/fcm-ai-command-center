"""SQLite runtime store: schema, migrations, connection and online backup."""

import os
import sqlite3
import time
from pathlib import Path

from . import paths

SCHEMA_VERSION = 8

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Durable task queue. A claim is a lease: if the worker dies, the lease
-- expires and the task is re-queued (see tasks.requeue_expired).
CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    body          TEXT NOT NULL DEFAULT '',
    task_class    TEXT NOT NULL DEFAULT 'general',
    status        TEXT NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued','claimed','review','blocked_approval','done','failed','cancelled')),
    priority      INTEGER NOT NULL DEFAULT 50,
    risk          TEXT NOT NULL DEFAULT 'L0' CHECK (risk IN ('L0','L1','L2')),
    parent_id     INTEGER REFERENCES tasks(id),
    depends_on    TEXT NOT NULL DEFAULT '[]',
    idempotency_key TEXT UNIQUE,
    claimed_by    TEXT,
    lease_until   REAL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    max_attempts  INTEGER NOT NULL DEFAULT 3,
    reviewer      TEXT,
    result        TEXT,
    handoff       TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, priority DESC, id);

-- Interactive AI sessions (docs/14-autopilot.md). A session with no row has no role:
-- it is treated as a consultation and the autopilot never steers it.
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,
    role           TEXT NOT NULL CHECK (role IN ('orchestrator','worker','auditor','consult','research')),
    goal_text      TEXT,
    goal_tasks     TEXT NOT NULL DEFAULT '[]',
    goal_set_at    REAL,
    stop_requested INTEGER NOT NULL DEFAULT 0,
    state          TEXT NOT NULL DEFAULT '{}',
    created_at     REAL NOT NULL,
    heartbeat_at   REAL NOT NULL
);

-- Append-only audit log with a hash chain (tamper evidence).
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    actor     TEXT NOT NULL,
    kind      TEXT NOT NULL,
    task_id   INTEGER,
    summary   TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    hash      TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;

-- Shared memory: canonical text lives in Markdown in the repo / Drive;
-- this table is the searchable index plus small structured facts.
CREATE TABLE IF NOT EXISTS memory (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL DEFAULT 'note'
               CHECK (kind IN ('decision','fact','lesson','preference','reference','note')),
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT '',
    author     TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'medium' CHECK (confidence IN ('high','medium','low')),
    observed_at TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    superseded_by INTEGER REFERENCES memory(id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    title, body, source, content='memory', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory BEGIN
  INSERT INTO memory_fts(rowid, title, body, source) VALUES (new.id, new.title, new.body, new.source);
END;
CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory BEGIN
  INSERT INTO memory_fts(memory_fts, rowid, title, body, source) VALUES ('delete', old.id, old.title, old.body, old.source);
END;
CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory BEGIN
  INSERT INTO memory_fts(memory_fts, rowid, title, body, source) VALUES ('delete', old.id, old.title, old.body, old.source);
  INSERT INTO memory_fts(rowid, title, body, source) VALUES (new.id, new.title, new.body, new.source);
END;

-- Usage / quota snapshots collected read-only from each provider's local logs.
CREATE TABLE IF NOT EXISTS usage_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    provider    TEXT NOT NULL,
    window      TEXT NOT NULL DEFAULT '',
    used_percent REAL,
    resets_at   REAL,
    credits_balance REAL,
    plan_type   TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_usage_provider_ts ON usage_snapshots(provider, ts);

-- Catalog of past AI conversations to import (docs/07-knowledge-import.md).
-- Metadata only; digests live in data/ingest/ (0600), never in git.
CREATE TABLE IF NOT EXISTS ingest_sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    origin      TEXT NOT NULL,
    ext_id      TEXT NOT NULL,
    path        TEXT NOT NULL DEFAULT '',
    project     TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    created_at  TEXT,
    updated_at  TEXT,
    model       TEXT NOT NULL DEFAULT '',
    effort      TEXT NOT NULL DEFAULT '',
    tokens      INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'cataloged'
                CHECK (status IN ('cataloged','extracted','summarized','skipped')),
    digest_path TEXT,
    digest_chars INTEGER,
    memory_ids  TEXT,
    note        TEXT NOT NULL DEFAULT '',
    cataloged_at REAL NOT NULL,
    UNIQUE (origin, ext_id)
);
CREATE INDEX IF NOT EXISTS idx_ingest_status ON ingest_sources(status, tokens DESC);

-- Receipts (phase 3): local OCR -> masked text -> AI-suggested entry -> human confirms.
-- Images stay on this Mac; only masked OCR text is sent to the AI. Amounts are yen integers.
CREATE TABLE IF NOT EXISTS receipts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256      TEXT NOT NULL UNIQUE,
    file        TEXT NOT NULL,
    ocr_text    TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'new'
                CHECK (status IN ('new','suggested','confirmed','rejected','error')),
    date        TEXT NOT NULL DEFAULT '',
    vendor      TEXT NOT NULL DEFAULT '',
    total       INTEGER,
    tax         INTEGER,
    tax_rate    TEXT NOT NULL DEFAULT '',
    payment     TEXT NOT NULL DEFAULT '',
    account     TEXT NOT NULL DEFAULT '',
    invoice_no  TEXT NOT NULL DEFAULT '',
    memo        TEXT NOT NULL DEFAULT '',
    confidence  TEXT NOT NULL DEFAULT '',
    suggested_by TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipts_status ON receipts(status, date);

-- Bank / card statement rows imported from CSV (local only, never sent to an AI).
-- amount: yen, negative = money out. receipt_id links a matched receipt.
CREATE TABLE IF NOT EXISTS statements (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account     TEXT NOT NULL,
    date        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    amount      INTEGER NOT NULL,
    balance     INTEGER,
    fingerprint TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL DEFAULT 'unmatched' CHECK (status IN ('unmatched','matched','ignored')),
    receipt_id  INTEGER REFERENCES receipts(id),
    source_file TEXT NOT NULL DEFAULT '',
    imported_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_statements_status ON statements(status, date);

-- Mail triage results (summaries only, never full bodies). Drafts live in Gmail, unsent.
CREATE TABLE IF NOT EXISTS mail_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id   TEXT NOT NULL UNIQUE,
    date        TEXT NOT NULL DEFAULT '',
    sender      TEXT NOT NULL DEFAULT '',
    subject     TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    priority    TEXT NOT NULL DEFAULT '',
    summary     TEXT NOT NULL DEFAULT '',
    draft       INTEGER NOT NULL DEFAULT 0,
    due         TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done')),
    processed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mail_status ON mail_items(status, priority);

-- Official-site rule book (public pages, read-only copy with source URL per passage). docs/12.
CREATE TABLE IF NOT EXISTS site_pages (
    url        TEXT PRIMARY KEY,
    title      TEXT NOT NULL DEFAULT '',
    hash       TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    chars      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS site_chunks (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    url     TEXT NOT NULL,
    title   TEXT NOT NULL DEFAULT '',
    heading TEXT NOT NULL DEFAULT '',
    text    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_site_chunks_url ON site_chunks(url);
CREATE VIRTUAL TABLE IF NOT EXISTS site_chunks_fts USING fts5(
    title, heading, text, content='site_chunks', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS site_chunks_ai AFTER INSERT ON site_chunks BEGIN
  INSERT INTO site_chunks_fts(rowid, title, heading, text) VALUES (new.id, new.title, new.heading, new.text);
END;
CREATE TRIGGER IF NOT EXISTS site_chunks_ad AFTER DELETE ON site_chunks BEGIN
  INSERT INTO site_chunks_fts(site_chunks_fts, rowid, title, heading, text) VALUES ('delete', old.id, old.title, old.heading, old.text);
END;

-- Approval requests for L2 actions. Only a human may decide them.
CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER REFERENCES tasks(id),
    action      TEXT NOT NULL,
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','expired')),
    requested_by TEXT NOT NULL,
    decided_by  TEXT,
    created_at  REAL NOT NULL,
    decided_at  REAL
);
"""


SIDE_FILES = ("-wal", "-shm", "-journal")


def owner_only(path):
    """#44: the DB holds memory, conversation summaries and the audit log: readable by its owner only.
    SQLite creates -wal/-shm/-journal with the DB file's mode, so the DB is made 0600 before it is opened;
    side files that already exist are fixed too. Best effort (a file owned by someone else is left)."""
    path = Path(path)
    if not path.exists():
        os.close(os.open(str(path), os.O_CREAT | os.O_WRONLY, 0o600))
    for f in [path] + [Path(str(path) + s) for s in SIDE_FILES]:
        try:
            if f.exists() and f.stat().st_mode & 0o077:
                os.chmod(f, 0o600)
        except OSError:
            pass


class Connection(sqlite3.Connection):
    """sqlite3.Connection that can carry attributes (restore() sets .kept)."""


def connect(db_path=None):
    path = Path(db_path) if db_path else paths.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    if not db_path:                            # the live data folder (DB, backups, reports): owner only (#44)
        try:
            if path.parent.stat().st_mode & 0o077:
                os.chmod(path.parent, 0o700)
        except OSError:
            pass
    owner_only(path)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, factory=Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# Columns added after a table first shipped: (table, column, definition). Applied idempotently.
ADDED_COLUMNS = [
    ("mail_items", "due", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "merged_at", "REAL"),
    ("tasks", "merge_note", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "avoid_agent", "TEXT"),
    ("tasks", "owner_session_id", "TEXT"),
    ("tasks", "claimed_at", "REAL"),
    ("tasks", "heartbeat_at", "REAL"),
    ("tasks", "progress", "TEXT NOT NULL DEFAULT ''"),
]

# Task ownership under the names used in docs/14 (worker_id = claimed_by, lease_expires_at = lease_until,
# retry_count = attempts, dependencies = depends_on).
OWNERSHIP_VIEW = """
CREATE VIEW IF NOT EXISTS task_ownership AS
SELECT id AS task_id, owner_session_id, claimed_by AS worker_id, status, claimed_at, heartbeat_at,
       lease_until AS lease_expires_at, progress, attempts AS retry_count, max_attempts, depends_on AS dependencies
FROM tasks;
"""


def init(conn):
    conn.executescript(SCHEMA)
    for table, col, ddl in ADDED_COLUMNS:
        have = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        if col not in have:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))
    conn.executescript(OWNERSHIP_VIEW)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    return conn


def open_db(db_path=None):
    return init(connect(db_path))


def backup(conn, dest_dir=None, keep=14):
    """Consistent online backup (safe while other processes write)."""
    dest_dir = Path(dest_dir) if dest_dir else paths.BACKUP_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / time.strftime("fcmacc-%Y%m%d-%H%M%S.db")
    out = sqlite3.connect(str(dest))
    with out:
        conn.backup(out)
    out.execute("PRAGMA journal_mode=DELETE")  # a backup is one self-contained file, no -wal/-shm
    out.close()
    os.chmod(dest, 0o600)  # holds memory and conversation summaries
    for side in dest_dir.glob("fcmacc-*.db-*"):
        side.unlink()
    backups = sorted(dest_dir.glob("fcmacc-*.db"))
    for old in backups[:-keep]:
        old.unlink()
    return dest


def restore(src, db_path=None, keep_dir=None):
    """Restore a backup file into the live DB path (caller must stop workers).

    #44: a DB that already has content is first copied aside (prerestore-fcmacc-<time>.db in keep_dir, the
    backup folder by default; a name the daily backup rotation and the drill do not pick up), so a restore of
    the wrong file can be undone. Returns the open restored DB; its .kept attribute names the copy, or None."""
    path = Path(db_path) if db_path else paths.DB_PATH
    kept = None
    if path.exists() and path.stat().st_size > 0:
        keep_dir = Path(keep_dir) if keep_dir else paths.BACKUP_DIR
        keep_dir.mkdir(parents=True, exist_ok=True)
        kept = keep_dir / time.strftime("prerestore-fcmacc-%Y%m%d-%H%M%S.db")
        owner_only(kept)                       # created 0600 before anything is written into it
        cur = connect(path)
        out = sqlite3.connect(str(kept))
        with out:
            cur.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")
        out.close()
        cur.close()
        os.chmod(kept, 0o600)
    src_conn = sqlite3.connect(str(src))
    dst = connect(db_path)
    with dst:
        src_conn.backup(dst)
    src_conn.close()
    owner_only(path)
    dst.kept = kept
    return dst


def drill(src, live_conn=None):
    """Restore drill: restore a backup into a throwaway DB and prove it is usable.

    Checks integrity, the audit hash chain and core table counts. Never touches
    the live DB. Returns (ok, details).
    """
    import tempfile
    from . import audit
    tmp = Path(tempfile.mkdtemp(prefix="fcmacc-drill-")) / "restored.db"
    restore(src, tmp)
    c = connect(tmp)
    try:
        details = {"backup": str(src), "integrity": integrity_check(c)}
        details["audit_ok"], details["audit"] = audit.verify(c)
        details["counts"] = {t: c.execute("SELECT count(*) FROM %s" % t).fetchone()[0]
                             for t in ("tasks", "events", "memory", "ingest_sources")}
        if live_conn is not None:  # a backup may lag the live DB, never lead it
            live = live_conn.execute("SELECT count(*) FROM events").fetchone()[0]
            details["events_not_ahead"] = details["counts"]["events"] <= live
        ok = details["integrity"] == "ok" and details["audit_ok"] and details.get("events_not_ahead", True)
        return ok, details
    finally:
        c.close()
        for f in tmp.parent.glob("*"):
            f.unlink()
        tmp.parent.rmdir()


def integrity_check(conn):
    return conn.execute("PRAGMA integrity_check").fetchone()[0]
