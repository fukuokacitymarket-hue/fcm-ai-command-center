"""Persistent task queue with leases, retries, dependencies and handoffs."""

import json
import time

from . import audit
from .redact import redact

LEASE_SECONDS = 30 * 60


def add(conn, title, body="", task_class="general", priority=50, risk="L0",
        parent_id=None, depends_on=None, idempotency_key=None, actor="human"):
    now = time.time()
    if idempotency_key:
        row = conn.execute("SELECT id FROM tasks WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        if row:
            return row["id"]
    cur = conn.execute(
        "INSERT INTO tasks(title, body, task_class, priority, risk, parent_id, depends_on, "
        "idempotency_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (redact(title), redact(body), task_class, priority, risk, parent_id,
         json.dumps(depends_on or []), idempotency_key, now, now),
    )
    tid = cur.lastrowid
    audit.log(conn, actor, "task.add", "task #%d added: %s" % (tid, title), task_id=tid,
              detail={"class": task_class, "risk": risk, "priority": priority})
    return tid


def _deps_done(conn, depends_on):
    ids = json.loads(depends_on or "[]")
    if not ids:
        return True
    q = "SELECT COUNT(*) FROM tasks WHERE status='done' AND id IN (%s)" % ",".join("?" * len(ids))
    return conn.execute(q, ids).fetchone()[0] == len(ids)


def claim(conn, worker, task_classes=None, lease_seconds=LEASE_SECONDS, risks=None):
    """Atomically lease the highest-priority runnable task. Returns row or None."""
    requeue_expired(conn)
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status='queued' ORDER BY priority DESC, id LIMIT 50"
        ).fetchall()
        for r in rows:
            if task_classes and r["task_class"] not in task_classes:
                continue
            if risks and r["risk"] not in risks:
                continue
            if not _deps_done(conn, r["depends_on"]):
                continue
            conn.execute(
                "UPDATE tasks SET status='claimed', claimed_by=?, lease_until=?, attempts=attempts+1, "
                "updated_at=? WHERE id=? AND status='queued'",
                (worker, now + lease_seconds, now, r["id"]),
            )
            conn.execute("COMMIT")
            audit.log(conn, worker, "task.claim", "task #%d claimed" % r["id"], task_id=r["id"])
            return get(conn, r["id"])
        conn.execute("COMMIT")
        return None
    except Exception:
        conn.execute("ROLLBACK")
        raise


def release(conn, task_id, worker, reason=""):
    """Give a claimed task back without counting the attempt (quota, login, dry run)."""
    conn.execute("UPDATE tasks SET status='queued', claimed_by=NULL, lease_until=NULL, "
                 "attempts=max(attempts-1, 0), updated_at=? WHERE id=? AND status='claimed'", (time.time(), task_id))
    audit.log(conn, worker, "task.release", "task #%d released: %s" % (task_id, reason), task_id=task_id)


def heartbeat(conn, task_id, worker, lease_seconds=LEASE_SECONDS):
    conn.execute("UPDATE tasks SET lease_until=?, updated_at=? WHERE id=? AND claimed_by=?",
                 (time.time() + lease_seconds, time.time(), task_id, worker))


def requeue_expired(conn):
    """Auto-recovery: expired leases go back to the queue, or fail after max_attempts."""
    now = time.time()
    expired = conn.execute(
        "SELECT id, attempts, max_attempts, claimed_by FROM tasks WHERE status='claimed' AND lease_until < ?",
        (now,),
    ).fetchall()
    for r in expired:
        new = "failed" if r["attempts"] >= r["max_attempts"] else "queued"
        conn.execute("UPDATE tasks SET status=?, claimed_by=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                     (new, now, r["id"]))
        audit.log(conn, "system", "task.lease_expired",
                  "task #%d lease of %s expired -> %s" % (r["id"], r["claimed_by"], new), task_id=r["id"])
    return len(expired)


def submit_for_review(conn, task_id, worker, result, handoff, reviewer):
    """Work done; an independent reviewer (different agent) must accept it."""
    if reviewer == worker:
        raise ValueError("reviewer must differ from the worker (independent review)")
    conn.execute(
        "UPDATE tasks SET status='review', result=?, handoff=?, reviewer=?, lease_until=NULL, updated_at=? WHERE id=?",
        (redact(result), redact(handoff), reviewer, time.time(), task_id),
    )
    audit.log(conn, worker, "task.review_requested", "task #%d -> review by %s" % (task_id, reviewer),
              task_id=task_id)


VENDORS = {"claude": "anthropic", "anthropic": "anthropic", "codex": "openai", "chatgpt": "openai", "gpt": "openai",
           "openai": "openai", "gemini": "google", "google": "google", "muse": "meta", "meta": "meta"}


def vendor_of(agent):
    """'claude:session' / 'claude:opus-5.5' / 'claude' -> 'anthropic'; unknown names stand for themselves."""
    name = (agent or "").strip().lower().split(":", 1)[0]
    return VENDORS.get(name, name)


def same_vendor(a, b):
    return bool(a) and bool(b) and vendor_of(a) == vendor_of(b)


def review(conn, task_id, reviewer, accept, notes=""):
    t = get(conn, task_id)
    if t["reviewer"] and t["reviewer"] != reviewer:
        raise ValueError("task #%d is assigned to reviewer %s" % (task_id, t["reviewer"]))
    if same_vendor(t["claimed_by"], reviewer):
        raise ValueError("self-review is not allowed (%s reviewing work by %s)" % (reviewer, t["claimed_by"]))
    status = "done" if accept else "queued"
    conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?", (status, time.time(), task_id))
    audit.log(conn, reviewer, "task.reviewed", "task #%d %s" % (task_id, "accepted" if accept else "rejected"),
              task_id=task_id, detail={"notes": notes, "accept": bool(accept)})


def complete(conn, task_id, worker, result="", handoff=""):
    conn.execute(
        "UPDATE tasks SET status='done', result=?, handoff=?, lease_until=NULL, updated_at=? WHERE id=?",
        (redact(result), redact(handoff), time.time(), task_id),
    )
    audit.log(conn, worker, "task.done", "task #%d done" % task_id, task_id=task_id)


def fail(conn, task_id, worker, error):
    t = get(conn, task_id)
    new = "failed" if t["attempts"] >= t["max_attempts"] else "queued"
    conn.execute("UPDATE tasks SET status=?, result=?, claimed_by=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                 (new, redact(error), time.time(), task_id))
    audit.log(conn, worker, "task.fail", "task #%d failed -> %s" % (task_id, new), task_id=task_id,
              detail={"error": error[:2000]})


def block_for_approval(conn, task_id, actor, action, reason):
    """L2 actions stop here until a human decides (see docs/05-permission-policy.md)."""
    now = time.time()
    cur = conn.execute(
        "INSERT INTO approvals(task_id, action, reason, requested_by, created_at) VALUES (?,?,?,?,?)",
        (task_id, redact(action), redact(reason), actor, now),
    )
    conn.execute("UPDATE tasks SET status='blocked_approval', updated_at=? WHERE id=?", (now, task_id))
    audit.log(conn, actor, "approval.requested", "approval #%d for task #%s: %s" % (cur.lastrowid, task_id, action),
              task_id=task_id, detail={"reason": reason})
    return cur.lastrowid


def decide_approval(conn, approval_id, approve, human):
    if not human.startswith("human:"):
        raise PermissionError("only a human (actor 'human:<name>') may decide approvals")
    a = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    status = "approved" if approve else "rejected"
    conn.execute("UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE id=?",
                 (status, human, time.time(), approval_id))
    if a["task_id"]:
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                     ("queued" if approve else "cancelled", time.time(), a["task_id"]))
    audit.log(conn, human, "approval." + status, "approval #%d %s" % (approval_id, status), task_id=a["task_id"])


def get(conn, task_id):
    return conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def listing(conn, status=None, limit=50):
    if status:
        return conn.execute("SELECT * FROM tasks WHERE status=? ORDER BY priority DESC, id LIMIT ?",
                            (status, limit)).fetchall()
    return conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
