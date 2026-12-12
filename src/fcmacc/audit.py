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
    if mirror and not _mirror(ts, actor, kind, task_id, summary, detail_s, h):
        _count_mirror_failure(conn, ts)
    return cur.lastrowid


MIRROR_FAILED = "audit:mirror_failed"


def _count_mirror_failure(conn, ts):
    """#40: an event missing from the mirror is also missing from the git anchor: count it for the report."""
    try:
        st = mirror_failures(conn)
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (MIRROR_FAILED, json.dumps({"count": st["count"] + 1, "last": ts})))
    except Exception:  # noqa: BLE001 - never let the count break the logging itself
        pass


def mirror_failures(conn):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (MIRROR_FAILED,)).fetchone()
    try:
        return json.loads(row[0]) if row else {"count": 0, "last": 0}
    except ValueError:
        return {"count": 0, "last": 0}


def _mirror(ts, actor, kind, task_id, summary, detail_s, h):
    d = paths.RECORDS_DIR / "events"
    try:
        d.mkdir(parents=True, exist_ok=True)
        with open(d / (time.strftime("%Y-%m-%d", time.localtime(ts)) + ".jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)),
                                "actor": actor, "kind": kind, "task_id": task_id,
                                "summary": summary, "detail": json.loads(detail_s), "hash": h[:16]},
                               ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False  # the DB is authoritative; mirroring is best-effort, failures are counted (#40)


def verify(conn):
    prev = GENESIS
    n = 0
    for r in conn.execute("SELECT * FROM events ORDER BY id"):
        expect = hashlib.sha256(
            (prev + _payload(r["ts"], r["actor"], r["kind"], r["task_id"], r["summary"], r["detail"])).encode()
        ).hexdigest()
        if r["prev_hash"] != prev or r["hash"] != expect:
            return False, "事象 id=%d で連鎖が切れています" % r["id"]
        prev = r["hash"]
        n += 1
    return True, "%d 件を検証しました" % n


def _git_out(args, root):
    import subprocess
    p = subprocess.run(["git"] + args, cwd=str(root), capture_output=True, text=True, timeout=60)
    return p.stdout if p.returncode == 0 else None


def verify_mirror(conn, ref=None, root=None):
    """#40: compare the DB with the mirror as committed to git (pushed to GitHub: outside this Mac's DB).

    verify() only shows that the chain is consistent; someone who can write the DB can rebuild a whole
    consistent chain. The mirror lines committed earlier carry each event's hash prefix, so every one of them
    must still be in the DB. Only that direction is checked: events not committed yet, or logged without a
    mirror, are not in git, so events added to the DB (even back-dated) are only caught once the mirror is
    committed. The anchor is as fresh as origin/main (HEAD when there is no remote). The committed version is read (`git show`), not the working copy, so editing the
    local mirror file does not hide anything. Returns (ok, message); ok is None when there is nothing to
    compare (not a git checkout, or no mirror committed).
    """
    root = root or paths.ROOT
    refs = [ref] if ref else ["origin/main", "HEAD"]
    ref = next((r for r in refs if _git_out(["rev-parse", "--verify", "-q", r + "^{commit}"], root)), None)
    if not ref:
        return None, "git の記録が見つからない"
    files = [f for f in (_git_out(["ls-tree", "--name-only", ref, "records/events/"], root) or "").split()
             if f.endswith(".jsonl")]
    if not files:
        return None, "git に写しが無い（%s）" % ref
    have = {h[:16] for (h,) in conn.execute("SELECT hash FROM events")}
    n, missing = 0, []
    for f in sorted(files):
        for line in (_git_out(["show", "%s:%s" % (ref, f)], root) or "").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            h = rec.get("hash") if isinstance(rec, dict) else None
            if not h:
                continue
            n += 1
            if h not in have:
                missing.append(rec)
    if missing:
        first = missing[0]
        return False, "git の写し（%s）の %d 件中 %d 件が DB に無い（最初：%s %s %s）。DB の書き換え・削除・古い控えからの復元の疑い" % (
            ref, n, len(missing), first.get("ts"), first.get("kind"), str(first.get("summary"))[:80])
    return True, "git の写し（%s）の %d 件がすべて DB にある" % (ref, n)


def mirror_applies():
    """The mirror is written into this checkout (not a test's temporary folder)."""
    try:
        paths.RECORDS_DIR.resolve().relative_to(paths.ROOT.resolve())
        return True
    except ValueError:
        return False


def tail(conn, n=20):
    return list(conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (n,)))[::-1]
