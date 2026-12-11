"""Append-only, hash-chained audit log of every important action.

Each event stores sha256(prev_hash + canonical payload). `verify()` walks the
chain; any edit to a past row (even by bypassing the triggers) breaks it.
Events are also mirrored to records/events/YYYY-MM-DD.jsonl so that humans
and other AIs can read history from git without the database.
"""

import hashlib
import json
import time

from . import paths
from .redact import redact

GENESIS = "0" * 64


def _payload(ts, actor, kind, task_id, summary, detail):
    return json.dumps(
        {"ts": round(ts, 6), "actor": actor, "kind": kind, "task_id": task_id,
         "summary": summary, "detail": detail},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def log(conn, actor, kind, summary, task_id=None, detail=None, mirror=True):
    detail_s = redact(json.dumps(detail or {}, ensure_ascii=False, sort_keys=True))
    summary = redact(summary)
    ts = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
        prev = row[0] if row else GENESIS
        h = hashlib.sha256((prev + _payload(ts, actor, kind, task_id, summary, detail_s)).encode()).hexdigest()
        cur = conn.execute(
            "INSERT INTO events(ts, actor, kind, task_id, summary, detail, prev_hash, hash) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (ts, actor, kind, task_id, summary, detail_s, prev, h),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    if mirror:
        _mirror(ts, actor, kind, task_id, summary, detail_s, h)
    return cur.lastrowid


def _mirror(ts, actor, kind, task_id, summary, detail_s, h):
    d = paths.RECORDS_DIR / "events"
    try:
        d.mkdir(parents=True, exist_ok=True)
        with open(d / (time.strftime("%Y-%m-%d", time.localtime(ts)) + ".jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)),
                                "actor": actor, "kind": kind, "task_id": task_id,
                                "summary": summary, "detail": json.loads(detail_s), "hash": h[:16]},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass  # the DB is authoritative; mirroring is best-effort


def verify(conn):
    prev = GENESIS
    n = 0
    for r in conn.execute("SELECT * FROM events ORDER BY id"):
        expect = hashlib.sha256(
            (prev + _payload(r["ts"], r["actor"], r["kind"], r["task_id"], r["summary"], r["detail"])).encode()
        ).hexdigest()
        if r["prev_hash"] != prev or r["hash"] != expect:
            return False, "chain broken at event id=%d" % r["id"]
        prev = r["hash"]
        n += 1
    return True, "%d events verified" % n


def tail(conn, n=20):
    return list(conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (n,)))[::-1]
