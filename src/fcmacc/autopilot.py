"""Autopilot for interactive Claude Code sessions (docs/14-autopilot.md).

Keeps a session working through the task table without the owner typing
"進めて", and stops it when continuing would be pointless or unsafe.

- A *goal* (meta `autopilot_goal`) names the tasks the session should finish.
- The Stop hook (`bin/fcmacc hook stop`) decides from facts, never blindly:
  open goal tasks, a task the agent declared blocked, the Claude quota
  breaker and usage alerts, a per-session continuation cap, and whether
  anything changed since the last continuation (git HEAD, working tree,
  task states). No progress for `max_stall` rounds hands the current task
  to another agent (`tasks.avoid_agent`) for the nightly worker and stops.
- When the goal has no open task left, the completion condition (the test
  command) must pass before the session may stop.
- SessionStart / PreCompact hooks restore the goal and task state after
  compaction, resume or a new session.
- Unattended runs started by this system (worker, ingest, mail) set
  FCMACC_NO_AUTOPILOT=1, so these hooks never touch them.

Every decision is written to the audit log (`autopilot.*`).
"""

import hashlib
import json
import os
import re
import subprocess
import time

from . import audit, breaker, paths, tasks, usage

CONFIG = paths.ROOT / "config" / "autopilot.json"
GOAL_KEY = "autopilot_goal"
OPEN = ("queued", "claimed")
BLOCK_RE = re.compile(r"BLOCKED:\s*#(\d+)\s*(.*)")


def load_config():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def _meta_get(conn, key, default=None):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def _meta_set(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, json.dumps(value, ensure_ascii=False)))


def _meta_del(conn, key):
    conn.execute("DELETE FROM meta WHERE key=?", (key,))


# ------------------------------------------------------------------ goal

def set_goal(conn, text, task_ids=None, actor="claude:session"):
    if not task_ids:
        task_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM tasks WHERE status IN ('queued','claimed') AND risk IN ('L0','L1') "
            "ORDER BY priority DESC, id")]
    goal = {"text": text, "tasks": list(task_ids), "set_at": time.time(), "by": actor}
    _meta_set(conn, GOAL_KEY, goal)
    audit.log(conn, actor, "autopilot.goal", "goal set: %s (tasks %s)" % (text[:120], task_ids))
    return goal


def get_goal(conn):
    return _meta_get(conn, GOAL_KEY)


def clear_goal(conn, actor, why):
    if get_goal(conn):
        _meta_del(conn, GOAL_KEY)
        audit.log(conn, actor, "autopilot.goal_cleared", why[:300])


def goal_tasks(conn, goal):
    if not goal or not goal.get("tasks"):
        return []
    q = ",".join("?" * len(goal["tasks"]))
    return conn.execute("SELECT * FROM tasks WHERE id IN (%s) ORDER BY priority DESC, id" % q,
                        goal["tasks"]).fetchall()


def open_tasks(conn, goal):
    return [t for t in goal_tasks(conn, goal) if t["status"] in OPEN and tasks._deps_done(conn, t["depends_on"])]


# ------------------------------------------------------------------ facts

def _git(args):
    p = subprocess.run(["git"] + args, cwd=str(paths.ROOT), capture_output=True, text=True, timeout=60)
    return p.stdout


def fingerprint(conn, goal):
    """Changes whenever real work happened: commits, edits (incl. task worktrees), task state."""
    parts = [_git(["rev-parse", "HEAD"]), _git(["status", "--porcelain"])]
    wt = paths.DATA_DIR / "worktrees"
    if wt.exists():
        for d in sorted(wt.iterdir()):
            if d.is_dir():
                p = subprocess.run(["git", "status", "--porcelain"], cwd=str(d), capture_output=True, text=True,
                                   timeout=60)
                h = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(d), capture_output=True, text=True,
                                   timeout=60)
                parts += [d.name, h.stdout, p.stdout]
    parts += ["%d:%s:%s" % (t["id"], t["status"], t["updated_at"]) for t in goal_tasks(conn, goal)]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def quota_stop_reason(conn, now=None):
    now = time.time() if now is None else now
    st = breaker.get(conn, "claude")
    if st["open"] and st["until"] > now:
        return "Claudeの利用枠が停止中（%s）" % st["reason"]
    try:
        alerts = usage.collect(conn, actor="autopilot", mirror=False)[2]
    except Exception:  # noqa: BLE001 - quota facts are best effort
        alerts = []
    for level, msg in alerts:
        if level == "critical" and ("claude" in msg.lower() or "Claude" in msg):
            return "利用枠の警告：" + msg
    return None


def run_verify(cfg, cwd=None):
    p = subprocess.run(cfg["verify_cmd"], cwd=str(cwd or paths.ROOT), capture_output=True, text=True,
                       timeout=cfg.get("verify_timeout", 900))
    tail = (p.stderr or p.stdout or "")[-600:]
    return p.returncode == 0, tail


# ------------------------------------------------------------------ decisions

def decide(goal, open_list, session, fp, quota_reason, blocked_marker, cfg):
    """Pure decision. Returns (action, reason, new_session_state).

    action: "stop" (let the session end), "continue" (block the stop), "handoff" (stop and
    hand the current task to another agent), "verify" (no open task: check completion).
    """
    s = dict(session or {"blocks": 0, "stall": 0, "fp": None})
    if not goal:
        return "stop", "目標なし", s
    if quota_reason:
        return "stop", quota_reason + "。残りは夜の無人作業へ回す", s
    if s["blocks"] >= cfg["max_continuations_per_session"]:
        return "stop", "このセッションの継続上限（%d回）に達した" % cfg["max_continuations_per_session"], s
    if not open_list:
        return "verify", "目標の未完了タスクなし", s
    if fp == s.get("fp") and not blocked_marker:
        s["stall"] = s.get("stall", 0) + 1
    else:
        s["stall"] = 0
    if s["stall"] >= cfg["max_stall"]:
        return "handoff", "%d回続けて進展なし" % s["stall"], s
    s["blocks"] += 1
    s["fp"] = fp
    return "continue", "", s


def continue_message(t, remaining, cfg):
    return ("【自動継続】目標の未完了タスクが %d 件あります。人の指示を待たずに続けてください。\n"
            "次：#%d %s（状態 %s、試行 %d/%d）\n"
            "手順：`bin/fcmacc --actor claude:session task start %d` で作業用ブランチ（data/worktrees/task-%d）を用意し、"
            "そこで実装・テスト。終わったら `bin/fcmacc --actor claude:session task submit %d` "
            "（完成条件のテストを実行し、合格ならコミットして別ベンダーのレビューへ）。\n"
            "進められない理由があるときは、最後の発言に `BLOCKED: #%d 理由` と書けば、そのタスクを保留にして次へ進みます。"
            "人にしかできない操作（課金・認証情報・外部送信・既存FCMサイト・完全削除）はしない。\n"
            "進捗は短く報告してよいが、ターンを終えない。\n内容：%s" % (
                remaining, t["id"], t["title"], t["status"], t["attempts"], t["max_attempts"],
                t["id"], t["id"], t["id"], t["id"], (t["body"] or "")[:cfg.get("body_chars", 1500)]))


def stop_hook(conn, event, cfg=None, now=None, verify=None):
    """Returns the hook's stdout JSON (dict) or None to allow the stop."""
    if os.environ.get("FCMACC_NO_AUTOPILOT"):
        return None
    cfg = cfg or load_config()
    now = time.time() if now is None else now
    sid = (event.get("session_id") or "unknown")[:40]
    key = "autopilot_session:" + sid
    goal = get_goal(conn)
    if not goal:
        return None
    actor = "autopilot:" + sid[:8]
    marker = BLOCK_RE.search(event.get("last_assistant_message") or "")
    if marker:
        tid, why = int(marker.group(1)), marker.group(2).strip()[:300] or "理由の記載なし"
        t = tasks.get(conn, tid)
        if t and t["status"] in OPEN and tid in goal["tasks"]:
            conn.execute("UPDATE tasks SET status='blocked_approval', claimed_by=NULL, lease_until=NULL, "
                         "result=?, updated_at=? WHERE id=?", ("保留：" + why, now, tid))
            audit.log(conn, actor, "autopilot.task_blocked", "task #%d set aside: %s" % (tid, why), task_id=tid)
    open_list = open_tasks(conn, goal)
    session = _meta_get(conn, key)
    action, reason, s = decide(goal, open_list, session, fingerprint(conn, goal), quota_stop_reason(conn, now),
                               bool(marker), cfg)
    _meta_set(conn, key, dict(s, updated=now))
    if action == "verify":
        finished = [t for t in goal_tasks(conn, goal) if t["status"] in ("review", "done")]
        if not finished:
            clear_goal(conn, actor, "goal stopped: every task was set aside (%s)" % ", ".join(
                "#%d" % t["id"] for t in goal_tasks(conn, goal)))
            return None
        ok, tail = (verify or run_verify)(cfg)
        if ok:
            clear_goal(conn, actor, "goal complete: all tasks submitted/done and tests pass")
            return None
        s["blocks"] = s.get("blocks", 0) + 1
        _meta_set(conn, key, dict(s, updated=now))
        if s["blocks"] > cfg["max_continuations_per_session"]:
            audit.log(conn, actor, "autopilot.stop", "verify failing, continuation cap reached")
            return None
        audit.log(conn, actor, "autopilot.continue", "goal tasks done but tests fail")
        return {"decision": "block", "reason": "【自動継続】目標のタスクは終わったが、完成条件のテストが不合格です。"
                                               "原因を直してから終えてください。\n" + tail}
    if action == "handoff":
        t = open_list[0]
        conn.execute("UPDATE tasks SET status='queued', claimed_by=NULL, lease_until=NULL, avoid_agent='claude', "
                     "result=?, updated_at=? WHERE id=?", ("停滞のため別AIへ：" + reason, now, t["id"]))
        goal["tasks"] = [x for x in goal["tasks"] if x != t["id"]]
        _meta_set(conn, GOAL_KEY, goal)
        _meta_set(conn, key, dict(s, stall=0, updated=now))
        audit.log(conn, actor, "autopilot.handoff", "task #%d handed to another agent: %s" % (t["id"], reason),
                  task_id=t["id"])
        return None
    if action == "stop":
        audit.log(conn, actor, "autopilot.stop", reason)
        return None
    t = open_list[0]
    audit.log(conn, actor, "autopilot.continue", "continue with task #%d (round %d, stall %d)" % (
        t["id"], s["blocks"], s["stall"]), task_id=t["id"])
    return {"decision": "block", "reason": continue_message(t, len(open_list), cfg)}


def session_context(conn, cfg=None, source=""):
    """Text injected at SessionStart (startup/resume/compact/clear): where the work stands."""
    if os.environ.get("FCMACC_NO_AUTOPILOT"):
        return ""
    cur = (paths.ROOT / "handoff" / "CURRENT.md")
    lines = ["【作業状態の復元（%s）】" % (source or "session")]
    goal = get_goal(conn)
    if goal:
        lines.append("目標：%s" % goal["text"])
        for t in goal_tasks(conn, goal):
            lines.append("- #%d [%s] %s" % (t["id"], t["status"], t["title"]))
        lines.append("未完了がある限り Stop フックが継続を指示する。人に質問せず進める。")
    else:
        q = conn.execute("SELECT id, status, title FROM tasks WHERE status IN ('queued','claimed','review') "
                         "ORDER BY priority DESC, id LIMIT 8").fetchall()
        if q:
            lines.append("タスク表（目標は未設定。`bin/fcmacc goal set \"…\"` で自動継続）：")
            lines += ["- #%d [%s] %s" % (r["id"], r["status"], r["title"]) for r in q]
    if cur.exists():
        lines += ["", "handoff/CURRENT.md の冒頭：", cur.read_text(encoding="utf-8")[:2500]]
    return "\n".join(lines)


def compact_instructions(conn):
    goal = get_goal(conn)
    keep = ["要約には次を必ず残す：今の目標と未完了タスクの番号、各タスクの作業用ブランチ（task/<番号>）と進み具合、"
            "決めたことと理由、失敗した方法、次の一手。秘密情報は書かない。"]
    if goal:
        keep.append("目標：" + goal["text"] + "（タスク " + ", ".join("#%d" % i for i in goal["tasks"]) + "）")
    return "\n".join(keep)


# ------------------------------------------------------------------ session task flow

def start_task(conn, task_id, actor):
    from . import worker
    t = tasks.get(conn, task_id)
    if not t or t["status"] not in OPEN:
        raise ValueError("task #%s is not open (%s)" % (task_id, t and t["status"]))
    if t["risk"] == "L2":
        raise PermissionError("L2 tasks need a human (docs/05)")
    conn.execute("UPDATE tasks SET status='claimed', claimed_by=?, lease_until=?, attempts=attempts+?, updated_at=? "
                 "WHERE id=?", (actor, time.time() + 6 * 3600, 0 if t["status"] == "claimed" else 1, time.time(),
                                task_id))
    path, branch = worker.ensure_worktree(task_id, worker.load_config())
    audit.log(conn, actor, "task.claim", "task #%d started in session (%s)" % (task_id, branch), task_id=task_id)
    return path, branch


def submit_task(conn, task_id, actor, summary="", cfg=None):
    """Completion gate: tests must pass in the task worktree, then commit and send to cross-vendor review."""
    from . import worker
    cfg = cfg or load_config()
    t = tasks.get(conn, task_id)
    path = worker.worktree_root() / ("task-%d" % task_id)
    if not path.exists():
        raise ValueError("no worktree for task #%d: run `task start %d` first" % (task_id, task_id))
    ok, tail = run_verify(cfg, cwd=path)
    if not ok:
        audit.log(conn, actor, "task.verify_failed", "task #%d: tests fail" % task_id, task_id=task_id,
                  detail={"tail": tail})
        return False, tail
    worker.commit_all(path, "task #%d: %s\n\nInteractive session by %s via fcmacc autopilot" % (
        task_id, t["title"], actor))
    if not worker._git(["log", "--oneline", "%s..HEAD" % worker.base_branch(worker.load_config())], path).strip():
        return False, "変更がありません（コミットが0件）"
    reviewer = cfg.get("reviewer", "codex")
    tasks.submit_for_review(conn, task_id, actor, "branch task/%d" % task_id, summary or "", reviewer)
    return True, "submitted to %s" % reviewer
