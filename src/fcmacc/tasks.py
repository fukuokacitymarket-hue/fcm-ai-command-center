"""Persistent task queue with leases, retries, dependencies and handoffs."""

import json
import time

from . import audit
from .redact import redact

LEASE_SECONDS = 30 * 60
SESSION_LEASE_SECONDS = 45 * 60    # renewed by the owning session's hooks (heartbeat); expiry = the session is gone
UNBOUND_LEASE_SECONDS = 6 * 3600   # a claim with no session id cannot send heartbeats


STATUS_JA = {"queued": "待ち行列", "claimed": "作業中", "review": "レビュー待ち", "done": "完了",
             "failed": "失敗", "blocked_approval": "保留・承認待ち"}


def status_ja(status):
    """'review' -> 'レビュー待ち（review）': the Japanese word for people, the raw value for commands."""
    return "%s（%s）" % (STATUS_JA[status], status) if status in STATUS_JA else str(status)


class TaskOwned(Exception):
    """The task is owned by another live session or worker: do not touch it."""


def _require(conn, task_id, allowed, what):
    """#41: a transition only from the states it is meant for. Returns the row."""
    t = get(conn, task_id)
    if not t:
        raise ValueError("タスク #%s はありません" % task_id)
    if t["status"] not in allowed:
        raise ValueError("タスク #%d は%sできません（状態：%s）" % (task_id, what, status_ja(t["status"])))
    return t


def _require_owner(t, session_id, now=None):
    """#41: a session may not act on a task another live session owns (the worker passes no session)."""
    now = time.time() if now is None else now
    if session_id and t["status"] == "claimed" and t["owner_session_id"] and t["owner_session_id"] != session_id \
            and (t["lease_until"] or 0) > now:
        raise TaskOwned("タスク #%d は会話 %s が作業中です" % (t["id"], t["owner_session_id"][:8]))


DEFAULT_RISKS = ("L0", "L1")    # #41: claim never hands out an L2 task unless asked to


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


DEAD_ENDS = ("failed", "cancelled")


def stuck_on_deps(conn):
    """[(task row, reasons)] for queued tasks whose prerequisites can never finish (#46): a prerequisite
    failed, was cancelled, does not exist, or is itself stuck that way. Such a task waits forever."""
    rows = {r["id"]: r for r in conn.execute("SELECT id, title, status, depends_on FROM tasks")}
    stuck = {i: ["前提が循環している"] for i, r in rows.items()   # A waits for B, B waits for A (directly or not)
             if r["status"] == "queued" and _in_cycle(rows, i)}
    changed = True
    while changed:
        changed = False
        for r in rows.values():
            if r["status"] != "queued" or r["id"] in stuck:
                continue
            reasons = []
            for d in json.loads(r["depends_on"] or "[]"):
                dep = rows.get(d)
                if dep is None:
                    reasons.append("#%s は存在しない" % d)
                elif dep["status"] in DEAD_ENDS:
                    reasons.append("#%d は%s" % (d, {"failed": "失敗", "cancelled": "取消"}[dep["status"]]))
                elif d in stuck:
                    reasons.append("#%d も前提待ちで止まっている" % d)
            if reasons:
                stuck[r["id"]] = reasons
                changed = True
    return [(rows[i], stuck[i]) for i in sorted(stuck)]


def _in_cycle(rows, start):
    """True when following not-done prerequisites from start leads back to start."""
    seen, todo = set(), [start]
    while todo:
        cur = rows.get(todo.pop())
        if cur is None:
            continue
        for d in json.loads(cur["depends_on"] or "[]"):
            if d == start:
                return True
            dep = rows.get(d)
            if dep is not None and dep["status"] != "done" and d not in seen:
                seen.add(d)
                todo.append(d)
    return False


def claim(conn, worker, task_classes=None, lease_seconds=LEASE_SECONDS, risks=None):
    """Atomically lease the highest-priority runnable task. Returns row or None.
    risks: the risk levels to hand out; L2 only when the caller names it (#41)."""
    risks = DEFAULT_RISKS if risks is None else risks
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
                "UPDATE tasks SET status='claimed', claimed_by=?, owner_session_id=NULL, lease_until=?, "
                "claimed_at=?, heartbeat_at=?, attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'",
                (worker, now + lease_seconds, now, now, now, r["id"]),
            )
            conn.execute("COMMIT")
            audit.log(conn, worker, "task.claim", "task #%d claimed" % r["id"], task_id=r["id"])
            return get(conn, r["id"])
        conn.execute("COMMIT")
        return None
    except Exception:
        conn.execute("ROLLBACK")
        raise


def claim_for_session(conn, task_id, worker_id, session_id=None, lease_seconds=None, now=None):
    """Exclusively claim one task for an interactive session (docs/14).

    Allowed when the task is queued, already owned by this session, or its lease has expired
    (the previous owner stopped sending heartbeats: take over and keep its worktree). A legacy
    claim with no session id belongs to whoever holds the same worker id until the lease ends.
    Raises TaskOwned when another live owner holds it, ValueError when it cannot run.
    Returns (row, previous_owner or None when nobody else held it).
    """
    now = time.time() if now is None else now
    lease = lease_seconds or (SESSION_LEASE_SECONDS if session_id else UNBOUND_LEASE_SECONDS)
    conn.execute("BEGIN IMMEDIATE")          # one writer at a time: the check and the update are atomic
    try:
        t = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not t:
            raise ValueError("タスク #%s はありません" % task_id)
        if t["status"] not in ("queued", "claimed"):
            raise ValueError("タスク #%d は開いていません（状態：%s）" % (task_id, status_ja(t["status"])))
        if t["risk"] == "L2":
            raise PermissionError("L2 のタスクは人が扱います（docs/05）")
        if not _deps_done(conn, t["depends_on"]):
            raise ValueError("タスク #%d は前提タスク %s の完了待ちです" % (task_id, t["depends_on"]))
        previous = None
        if t["status"] == "claimed":
            alive = (t["lease_until"] or 0) > now
            mine = (session_id and t["owner_session_id"] == session_id) or (
                not t["owner_session_id"] and not session_id and t["claimed_by"] == worker_id)
            if alive and not mine:
                raise TaskOwned("タスク #%d は %s が作業中です（期限 %s）" % (
                    task_id, t["owner_session_id"] or t["claimed_by"],
                    time.strftime("%H:%M", time.localtime(t["lease_until"]))))
            if not mine:
                previous = t["owner_session_id"] or t["claimed_by"]
        fresh = t["status"] == "queued" or previous is not None
        conn.execute(
            "UPDATE tasks SET status='claimed', claimed_by=?, owner_session_id=?, lease_until=?, heartbeat_at=?, "
            "claimed_at=CASE WHEN ? THEN ? ELSE claimed_at END, attempts=attempts+?, updated_at=? WHERE id=?",
            (worker_id, session_id, now + lease, now, fresh, now, 1 if fresh else 0, now, task_id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    if previous:
        audit.log(conn, worker_id, "task.takeover", "task #%d taken over from %s (lease expired)" % (
            task_id, previous), task_id=task_id, detail={"session": session_id, "progress": t["progress"]})
    return get(conn, task_id), previous


def heartbeat_session(conn, session_id, lease_seconds=SESSION_LEASE_SECONDS, now=None):
    """The session is alive: renew the leases of the tasks it owns. Returns the renewed task ids."""
    now = time.time() if now is None else now
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM tasks WHERE status='claimed' AND owner_session_id=?", (session_id,))]
    if ids:
        conn.execute("UPDATE tasks SET lease_until=?, heartbeat_at=? WHERE status='claimed' AND owner_session_id=?",
                     (now + lease_seconds, now, session_id))
    return ids


def set_progress(conn, task_id, text, actor="system", session_id=None):
    t = get(conn, task_id)
    if not t:
        raise ValueError("タスク #%s はありません" % task_id)
    _require_owner(t, session_id)
    conn.execute("UPDATE tasks SET progress=?, heartbeat_at=? WHERE id=?", (redact(text)[:1000], time.time(), task_id))
    audit.log(conn, actor, "task.progress", "task #%d: %s" % (task_id, text[:200]), task_id=task_id)


def release(conn, task_id, worker, reason=""):
    """Give a claimed task back without counting the attempt (quota, login, dry run)."""
    conn.execute("UPDATE tasks SET status='queued', claimed_by=NULL, owner_session_id=NULL, lease_until=NULL, "
                 "attempts=max(attempts-1, 0), updated_at=? WHERE id=? AND status='claimed'", (time.time(), task_id))
    audit.log(conn, worker, "task.release", "task #%d released: %s" % (task_id, reason), task_id=task_id)


def heartbeat(conn, task_id, worker, lease_seconds=LEASE_SECONDS):
    conn.execute("UPDATE tasks SET lease_until=?, heartbeat_at=? WHERE id=? AND claimed_by=?",
                 (time.time() + lease_seconds, time.time(), task_id, worker))


def requeue_expired(conn):
    """Auto-recovery: expired leases go back to the queue, or fail after max_attempts."""
    now = time.time()
    expired = conn.execute(
        "SELECT id, attempts, max_attempts, claimed_by, owner_session_id FROM tasks "
        "WHERE status='claimed' AND lease_until < ?",
        (now,),
    ).fetchall()
    n = 0
    for r in expired:
        new = "failed" if r["attempts"] >= r["max_attempts"] else "queued"
        # guarded: a session that took the task over in between (fresh lease) must keep it
        if not conn.execute("UPDATE tasks SET status=?, claimed_by=NULL, owner_session_id=NULL, lease_until=NULL, "
                            "updated_at=? WHERE id=? AND status='claimed' AND lease_until < ?",
                            (new, now, r["id"], now)).rowcount:
            continue
        n += 1
        audit.log(conn, "system", "task.lease_expired",
                  "task #%d lease of %s expired -> %s (worktree kept for the next owner)" % (
                      r["id"], r["owner_session_id"] or r["claimed_by"], new), task_id=r["id"])
    return n


def submit_for_review(conn, task_id, worker, result, handoff, reviewer, sha=None, session_id=None):
    """Work done; an independent reviewer (different agent) must accept it.
    sha: the branch commit being submitted. The merge takes exactly that commit (#34).
    #41: only a task being worked on (or already in review: a resubmission) can be submitted."""
    t = _require(conn, task_id, ("claimed", "review"), "提出")
    _require_owner(t, session_id)
    if reviewer == worker:
        raise ValueError("レビュー担当は作業者と別にしてください（独立レビュー）")
    conn.execute(
        "UPDATE tasks SET status='review', result=?, handoff=?, reviewer=?, lease_until=NULL, owner_session_id=NULL, "
        "updated_at=? WHERE id=?",
        (redact(result), redact(handoff), reviewer, time.time(), task_id),
    )
    audit.log(conn, worker, "task.review_requested", "task #%d -> review by %s" % (task_id, reviewer),
              task_id=task_id, detail={"sha": sha} if sha else None)


VENDORS = {"claude": "anthropic", "anthropic": "anthropic", "codex": "openai", "chatgpt": "openai", "gpt": "openai",
           "openai": "openai", "gemini": "google", "google": "google", "muse": "meta", "meta": "meta"}


def vendor_of(agent):
    """'claude:session' / 'claude:opus-5.5' / 'claude' -> 'anthropic'; unknown names stand for themselves."""
    name = (agent or "").strip().lower().split(":", 1)[0]
    return VENDORS.get(name, name)


def same_vendor(a, b):
    return bool(a) and bool(b) and vendor_of(a) == vendor_of(b)


def review(conn, task_id, reviewer, accept, notes=""):
    t = _require(conn, task_id, ("review",), "レビュー")      # #41: no verdict on a task not in review
    if t["reviewer"] and t["reviewer"] != reviewer:
        raise ValueError("タスク #%d のレビュー担当は %s です" % (task_id, t["reviewer"]))
    if same_vendor(t["claimed_by"], reviewer):
        raise ValueError("同じ系統のAIはレビューできません（%s が %s の作業をレビュー）" % (reviewer, t["claimed_by"]))
    status = "done" if accept else "queued"
    conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?", (status, time.time(), task_id))
    audit.log(conn, reviewer, "task.reviewed", "task #%d %s" % (task_id, "accepted" if accept else "rejected"),
              task_id=task_id, detail={"notes": notes, "accept": bool(accept)})


def complete(conn, task_id, worker, result="", handoff="", session_id=None):
    """Close a task by hand (e.g. replaced by another). #41: not twice, not a task another session owns, and the
    reviewer is cleared: a task closed this way was not reviewed, so it is never merged (#34) nor listed as
    waiting to be merged."""
    t = _require(conn, task_id, ("queued", "claimed", "review", "blocked_approval", "failed"), "完了に")
    _require_owner(t, session_id)
    conn.execute(
        "UPDATE tasks SET status='done', result=?, handoff=?, reviewer=NULL, lease_until=NULL, owner_session_id=NULL, "
        "updated_at=? WHERE id=?",
        (redact(result), redact(handoff), time.time(), task_id),
    )
    audit.log(conn, worker, "task.done", "task #%d done" % task_id, task_id=task_id)


def fail(conn, task_id, worker, error, session_id=None):
    # #41: a running task, one in review, or a reviewed one the merge step sends back (worker._rework)
    t = _require(conn, task_id, ("claimed", "review", "done"), "失敗に")
    _require_owner(t, session_id)
    new = "failed" if t["attempts"] >= t["max_attempts"] else "queued"
    conn.execute("UPDATE tasks SET status=?, result=?, claimed_by=NULL, owner_session_id=NULL, lease_until=NULL, "
                 "updated_at=? WHERE id=?", (new, redact(error), time.time(), task_id))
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


def resume(conn, task_id, actor, reason=""):
    """Put a task set aside with a BLOCKED marker back in the queue (#24).

    Such a task has no approval request, so `approval approve` cannot bring it back. A task that does
    wait on a pending approval is refused here: that decision belongs to a human, through the approval.
    L2 tasks come back only for a human actor.
    """
    t = get(conn, task_id)
    if not t:
        raise ValueError("タスク #%s はありません" % task_id)
    if t["status"] != "blocked_approval":
        raise ValueError("タスク #%d は保留ではありません（状態：%s）" % (task_id, status_ja(t["status"])))
    pending = conn.execute("SELECT id FROM approvals WHERE task_id=? AND status='pending' ORDER BY id",
                           (task_id,)).fetchall()
    if pending:
        raise ValueError("タスク #%d は承認 #%d の判断待ちです。人が `approval approve %d` で決めます"
                         % (task_id, pending[0]["id"], pending[0]["id"]))
    if t["risk"] == "L2" and not actor.startswith("human:"):
        raise PermissionError("L2 のタスクを戻せるのは人だけです（docs/05）")
    conn.execute("UPDATE tasks SET status='queued', claimed_by=NULL, owner_session_id=NULL, lease_until=NULL, "
                 "updated_at=? WHERE id=? AND status='blocked_approval'", (time.time(), task_id))
    audit.log(conn, actor, "task.resume", "task #%d back in the queue: %s" % (task_id, reason or "理由の記載なし"),
              task_id=task_id)


def decide_approval(conn, approval_id, approve, human):
    if not human.startswith("human:"):
        raise PermissionError("承認を決められるのは人（actor が 'human:<名前>'）だけです")
    a = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if not a:
        raise ValueError("承認 #%s はありません" % approval_id)
    status = "approved" if approve else "rejected"
    # #39: only a pending request can be decided, once. A decided one is not overwritten (a rejected merge
    # cannot be turned into an approval afterwards, nor an approval into a rejection that re-cancels a task).
    cur = conn.execute("UPDATE approvals SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='pending'",
                       (status, human, time.time(), approval_id))
    if cur.rowcount != 1:
        raise ValueError("承認 #%d はもう決まっています（%s、%s）" % (
            approval_id, {"approved": "承認済み", "rejected": "却下済み"}.get(a["status"], a["status"]),
            a["decided_by"] or "-"))
    if a["task_id"] and (a["action"] or "").startswith("merge task #"):
        # #38: a merge approval leaves the reviewed task as it is ('done'); the next merge run takes it.
        # A rejection only records why it is not merged.
        if not approve:
            conn.execute("UPDATE tasks SET merge_note=?, updated_at=? WHERE id=?",
                         ("取り込みを人が却下（承認 #%d）" % approval_id, time.time(), a["task_id"]))
    elif a["task_id"]:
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
