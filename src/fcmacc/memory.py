"""Shared memory index (SQLite FTS5, trigram tokenizer so Japanese works).

Canonical, human-readable knowledge stays in Markdown (repo / Drive
"AI共通開発室"). This index makes it searchable by every agent and records
source, date and confidence for each entry, as the existing Drive rules require.
"""

import time

from . import audit
from .redact import redact


def add(conn, title, body, kind="note", source="", author="", confidence="medium", observed_at=""):
    cur = conn.execute(
        "INSERT INTO memory(kind, title, body, source, author, confidence, observed_at, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (kind, redact(title), redact(body), source, author, confidence,
         observed_at or time.strftime("%Y-%m-%d"), time.time()),
    )
    audit.log(conn, author or "unknown", "memory.add", "memory #%d (%s): %s" % (cur.lastrowid, kind, title))
    return cur.lastrowid


def supersede(conn, old_id, new_id, actor):
    conn.execute("UPDATE memory SET superseded_by=? WHERE id=?", (new_id, old_id))
    audit.log(conn, actor, "memory.supersede", "memory #%d superseded by #%d" % (old_id, new_id))


def search(conn, query, limit=10, include_superseded=False):
    q = query.strip()
    if len(q) < 3:  # trigram tokenizer needs >= 3 chars; fall back to LIKE
        sql = "SELECT * FROM memory WHERE (title LIKE ? OR body LIKE ?)"
        args = ["%" + q + "%", "%" + q + "%"]
        if not include_superseded:
            sql += " AND superseded_by IS NULL"
        return conn.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
    phrase = '"' + q.replace('"', '""') + '"'
    sql = ("SELECT m.* FROM memory_fts f JOIN memory m ON m.id=f.rowid WHERE memory_fts MATCH ?"
           + ("" if include_superseded else " AND m.superseded_by IS NULL")
           + " ORDER BY rank LIMIT ?")
    return conn.execute(sql, (phrase, limit)).fetchall()
