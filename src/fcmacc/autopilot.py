"""Autopilot for interactive Claude Code sessions (docs/14-autopilot.md).

Redesigned on 2026-12-12 after an incident: one project-wide goal was read by the Stop hook of
*every* session, so a side conversation was told 16 times to continue tasks another session was
already doing, and the other session's edits counted as its "progress".

Rules now:
- Every session has a role (orchestrator / worker / auditor / consult / research). A session
  that never registered has no role and is treated as a consultation: never steered.
- Goals are separated. The project goal (meta `project_goal`) is information only and never keeps
  a session running. A session goal belongs to one session id. A task's completion condition is
  its test command (config `verify_cmd`).
- Tasks are owned: owner_session_id, worker_id, lease, heartbeat (tasks.claim_for_session). A task
  owned by another live session is never offered, and the lease expiry is what lets a crashed
  session's task be taken over (its worktree is kept).
- The Stop hook continues only when this session, by role, has a goal, owns or can claim a
  runnable task, has made progress, is within quota and caps, has no stop request, and is not
  repeating itself. Otherwise the session ends normally; idle sessions cost nothing, and new
  work is picked up by the scheduled worker (launchd), not by waking an AI.
- Unattended runs (FCMACC_NO_AUTOPILOT=1) are never touched.

Every decision that changes something is written to the audit log (`autopilot.*`); a stop for
the same reason as last time is not logged again.
"""

import difflib
import hashlib
import json
import os
import re
import subprocess
import time

from . import audit, breaker, confine, paths, tasks, usage

CONFIG = paths.ROOT / "config" / "autopilot.json"
PROJECT_GOAL_KEY = "project_goal"
LEGACY_GOAL_KEY = "autopilot_goal"           # the old project-wide goal; never read by the Stop hook
DAILY_KEY = "autopilot_daily"
OPEN = ("queued", "claimed")
FINISHED = ("review", "done")
ROLES = ("orchestrator", "worker", "auditor", "consult", "research")
AUTO_ROLES = ("orchestrator", "worker")      # the only roles the Stop hook may keep running
BLOCK_RE = re.compile(r"BLOCKED:\s*#(\d+)\s*(.*)")
STOP_PROMPT_RE = re.compile(r"^\s*(止めて|とめて|停止|中止|中断|やめて|ストップ|stop)(して|してください|ください)?[。.!！\s]*$",
                            re.IGNORECASE)
DEFAULTS = {"verify_cmd": ["python3", "-m", "unittest", "discover", "-s", "tests"], "verify_timeout": 900,
            "max_continuations_per_session": 25, "max_continuations_per_day": 80, "max_stall": 2,
            "max_same_answer": 1, "repeat_similarity": 0.9, "max_verify_failures": 2,
            "reviewer": "codex", "body_chars": 1500, "confine_tests": True}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG.exists():
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    return cfg


def _cfg(cfg):
    return dict(DEFAULTS, **(cfg or {}))


def current_session_id():
    """The Claude Code session running this command (set by Claude Code in every Bash call)."""
    return os.environ.get("FCMACC_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def _meta_get(conn, key, default=None):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def _meta_set(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, json.dumps(value, ensure_ascii=False)))


# ------------------------------------------------------------------ sessions

def get_session(conn, sid):
    if not sid:
        return None
    r = conn.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()
    if not r:
        return None
    s = dict(r)
    s["goal_tasks"] = json.loads(s["goal_tasks"] or "[]")
    s["state"] = json.loads(s["state"] or "{}")
    return s


def set_role(conn, sid, role, actor="claude:session", now=None):
    if role not in ROLES:
        raise ValueError("role must be one of %s" % ", ".join(ROLES))
    if not sid:
        raise ValueError("no session id (run inside Claude Code, or pass --session)")
    now = time.time() if now is None else now
    conn.execute("INSERT INTO sessions(session_id, role, created_at, heartbeat_at) VALUES (?,?,?,?) "
                 "ON CONFLICT(session_id) DO UPDATE SET role=excluded.role, heartbeat_at=excluded.heartbeat_at",
                 (sid, role, now, now))
    if role not in AUTO_ROLES:
        conn.execute("UPDATE sessions SET goal_text=NULL, goal_tasks='[]', goal_set_at=NULL WHERE session_id=?",
                     (sid,))
    audit.log(conn, actor, "autopilot.role", "session %s is %s" % (sid[:8], role))
    return get_session(conn, sid)


def _save_state(conn, sid, state):
    conn.execute("UPDATE sessions SET state=? WHERE session_id=?", (json.dumps(state, ensure_ascii=False), sid))


def touch(conn, sid, now=None):
    """Heartbeat: the session is alive. Renews the leases of the tasks it owns."""
    now = time.time() if now is None else now
    if not sid:
        return []
    conn.execute("UPDATE sessions SET heartbeat_at=? WHERE session_id=?", (now, sid))
    return tasks.heartbeat_session(conn, sid, now=now)


def request_stop(conn, sid=None, actor="human:owner", everyone=False):
    if everyone:
        n = conn.execute("UPDATE sessions SET stop_requested=1 WHERE goal_text IS NOT NULL").rowcount
        audit.log(conn, actor, "autopilot.stop_requested", "stop requested for all %d sessions with a goal" % n)
        return n
    n = conn.execute("UPDATE sessions SET stop_requested=1 WHERE session_id=?", (sid,)).rowcount
    if n:
        audit.log(conn, actor, "autopilot.stop_requested", "stop requested for session %s" % sid[:8])
    return n


# ------------------------------------------------------------------ goals

def set_project_goal(conn, text, actor="human:owner"):
    """The project goal is shown to sessions but never keeps one running."""
    _meta_set(conn, PROJECT_GOAL_KEY, {"text": text, "set_at": time.time(), "by": actor})
    audit.log(conn, actor, "autopilot.project_goal", "project goal: %s" % text[:200])


def get_project_goal(conn):
    return _meta_get(conn, PROJECT_GOAL_KEY)


def set_goal(conn, text, task_ids, session_id, actor="claude:session", now=None):
    """A goal for one session. Setting one makes an unregistered session a worker."""
    if not session_id:
        raise ValueError("a goal belongs to one session: no session id (run inside Claude Code, or pass --session)")
    if not task_ids:
        raise ValueError("name the goal's tasks (--tasks 2,3): a goal without tasks would keep nothing to do")
    now = time.time() if now is None else now
    s = get_session(conn, session_id)
    if s and s["role"] not in AUTO_ROLES:
        raise ValueError("session %s is a %s session: set its role to worker first" % (session_id[:8], s["role"]))
    if not s:
        set_role(conn, session_id, "worker", actor=actor, now=now)
    conn.execute("UPDATE sessions SET goal_text=?, goal_tasks=?, goal_set_at=?, stop_requested=0, state='{}', "
                 "heartbeat_at=? WHERE session_id=?", (text, json.dumps(list(task_ids)), now, now, session_id))
    audit.log(conn, actor, "autopilot.goal", "session %s goal: %s (tasks %s)" % (session_id[:8], text[:120],
                                                                               list(task_ids)))
    return {"session": session_id, "text": text, "tasks": list(task_ids)}


def get_goal(conn, session_id):
    s = get_session(conn, session_id)
    if not s or not s["goal_text"]:
        return None
    return {"session": session_id, "text": s["goal_text"], "tasks": s["goal_tasks"], "role": s["role"]}


def clear_goal(conn, session_id, actor, why):
    n = conn.execute("UPDATE sessions SET goal_text=NULL, goal_tasks='[]', goal_set_at=NULL, state='{}' "
                     "WHERE session_id=? AND goal_text IS NOT NULL", (session_id,)).rowcount
    if n:
        audit.log(conn, actor, "autopilot.goal_cleared", "session %s: %s" % ((session_id or "")[:8], why[:300]))


def goal_tasks(conn, goal):
    if not goal or not goal.get("tasks"):
        return []
    q = ",".join("?" * len(goal["tasks"]))
    return conn.execute("SELECT * FROM tasks WHERE id IN (%s) ORDER BY priority DESC, id" % q,
                        goal["tasks"]).fetchall()


def plan(conn, sid, goal, now=None):
    """Sort the session's goal tasks by what this session can actually do with them."""
    now = time.time() if now is None else now
    p = {"owned": [], "claimable": [], "others": [], "waiting": [], "set_aside": [], "finished": []}
    for t in goal_tasks(conn, goal):
        if t["status"] in FINISHED:
            p["finished"].append(t)
        elif t["status"] not in OPEN or t["risk"] == "L2" or t["avoid_agent"] == "claude":
            p["set_aside"].append(t)
        elif t["status"] == "claimed" and t["owner_session_id"] == sid:
            p["owned"].append(t)
        elif t["status"] == "claimed" and (t["lease_until"] or 0) > now:
            p["others"].append(t)                       # another live owner: never offered, never nagged
        elif not tasks._deps_done(conn, t["depends_on"]):
            p["waiting"].append(t)
        else:
            p["claimable"].append(t)                    # queued, or a claim whose owner went silent
    return p


# ------------------------------------------------------------------ facts

def _git(args, cwd):
    p = subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True, timeout=60)
    return p.stdout


def fingerprint(conn, sid, goal):
    """Changes only when *this session's* work moved: its goal tasks' states and their worktrees."""
    parts = []
    for t in goal_tasks(conn, goal):
        if t["owner_session_id"] != sid:
            parts.append("%d:%s" % (t["id"], t["status"]))     # others' progress is not ours
            continue
        parts.append("%d:%s:mine:%s:%s" % (t["id"], t["status"], t["attempts"], t["progress"]))
        d = paths.DATA_DIR / "worktrees" / ("task-%d" % t["id"])
        if d.is_dir():
            parts += [_git(["rev-parse", "HEAD"], d), _git(["status", "--porcelain"], d)]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def _norm(text):
    return re.sub(r"\s+", " ", re.sub(r"\d+", "0", text or "")).strip()[:600]


def is_repeat(prev, cur, threshold):
    if not prev or not cur:
        return False
    return prev == cur or difflib.SequenceMatcher(None, prev, cur).ratio() >= threshold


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
        if level == "critical" and "claude" in msg.lower():
            return "利用枠の警告：" + msg
    return None


def _daily(conn, now, add=0):
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    d = _meta_get(conn, DAILY_KEY) or {}
    n = d.get("count", 0) if d.get("date") == day else 0
    if add:
        _meta_set(conn, DAILY_KEY, {"date": day, "count": n + add})
    return n + add


def run_verify(cfg, cwd=None):
    """The completion tests, inside the macOS sandbox (confine.py, #23) unless confine_tests is off."""
    cfg = _cfg(cfg)
    p = confine.run_tests(cfg["verify_cmd"], cwd or paths.ROOT, cfg["verify_timeout"], cfg["confine_tests"])
    tail = (p.stderr or p.stdout or "")[-600:]
    return p.returncode == 0, tail


# ------------------------------------------------------------------ the Stop hook

def continue_message(t, owned, remaining, goal, cfg):
    how = ("このセッションが所有している作業です。作業用ブランチ data/worktrees/task-%d で続けてください。" % t["id"]
           if owned else
           "`bin/fcmacc --actor claude:session task start %d` で所有権を取ってから始めてください"
           "（他のセッションが先に取っていれば拒否されます。そのときは何もせず終えてよい）。" % t["id"])
    return ("【自動継続】このセッションの目標「%s」に、実行できる作業が %d 件あります。\n"
            "次：#%d %s（試行 %d/%d）\n%s\n"
            "終わったら `bin/fcmacc --actor claude:session task submit %d`（テスト合格でコミットし、別ベンダーのレビューへ）。\n"
            "進められないときは、最後の発言に `BLOCKED: #%d 理由` と書けば保留にして次へ進みます。"
            "人にしかできない操作（課金・認証情報・外部送信・既存FCMサイト・完全削除）はしない。"
            "同じ説明を繰り返さない。\n内容：%s" % (
                goal["text"][:200], remaining, t["id"], t["title"], t["attempts"], t["max_attempts"], how,
                t["id"], t["id"], (t["body"] or "")[:cfg["body_chars"]]))


def stop_hook(conn, event, cfg=None, now=None, verify=None):
    """Returns the hook's stdout JSON (dict) to keep the session working, or None to let it stop."""
    if os.environ.get("FCMACC_NO_AUTOPILOT"):
        return None
    cfg = _cfg(cfg or load_config())
    now = time.time() if now is None else now
    sid = event.get("session_id") or ""
    sess = get_session(conn, sid)
    if not sess:
        return None                                   # no role: a consultation. Never steered, nothing logged.
    touch(conn, sid, now)
    actor = "autopilot:" + sid[:8]
    st = sess["state"]
    goal = get_goal(conn, sid)

    def stop(reason, kind="autopilot.stop"):
        if st.get("last_reason") != reason:           # the same reason again is not news
            audit.log(conn, actor, kind, reason[:300])
        st["last_reason"] = reason
        _save_state(conn, sid, st)
        return None

    marker = BLOCK_RE.search(event.get("last_assistant_message") or "")
    if marker and goal:
        tid, why = int(marker.group(1)), marker.group(2).strip()[:300] or "理由の記載なし"
        t = tasks.get(conn, tid)
        if t and t["status"] in OPEN and tid in goal["tasks"] and t["owner_session_id"] in (sid, None):
            conn.execute("UPDATE tasks SET status='blocked_approval', owner_session_id=NULL, lease_until=NULL, "
                         "result=?, progress=?, updated_at=? WHERE id=?", ("保留：" + why, "保留：" + why, now, tid))
            audit.log(conn, actor, "autopilot.task_blocked", "task #%d set aside: %s" % (tid, why), task_id=tid)

    if sess["role"] not in AUTO_ROLES or not goal:
        return None
    if sess["stop_requested"]:
        for t in plan(conn, sid, goal, now)["owned"]:
            tasks.release(conn, t["id"], actor, "停止要求（作業用ブランチは残す）")
        conn.execute("UPDATE sessions SET stop_requested=0 WHERE session_id=?", (sid,))
        clear_goal(conn, sid, actor, "stopped on request")
        return None
    q = quota_stop_reason(conn, now)
    if q:
        return stop(q + "。残りは夜の無人作業へ回す")
    if st.get("rounds", 0) >= cfg["max_continuations_per_session"]:
        return stop("このセッションの継続上限（%d回）に達した" % cfg["max_continuations_per_session"])
    if _daily(conn, now) >= cfg["max_continuations_per_day"]:
        return stop("1日の継続上限（%d回）に達した" % cfg["max_continuations_per_day"])

    msg = _norm(event.get("last_assistant_message"))
    st["same"] = st.get("same", 0) + 1 if is_repeat(st.get("last_msg"), msg, cfg["repeat_similarity"]) else 0
    st["last_msg"] = msg
    if st["same"] >= cfg["max_same_answer"]:
        return stop("同じ内容の回答が続いた（進展なしと判断）")

    p = plan(conn, sid, goal, now)
    work = p["owned"] + p["claimable"]
    if not work:
        if p["finished"] and not (p["others"] or p["waiting"]):
            ok, tail = (verify or run_verify)(cfg)
            if ok:
                clear_goal(conn, sid, actor, "goal complete: tasks submitted/done and tests pass")
                return None
            st["verify_failures"] = st.get("verify_failures", 0) + 1
            if st["verify_failures"] > cfg["max_verify_failures"]:
                return stop("完成条件のテストが%d回続けて不合格" % st["verify_failures"])
            _save_state(conn, sid, st)
            audit.log(conn, actor, "autopilot.continue", "goal tasks done but tests fail")
            return {"decision": "block", "reason": "【自動継続】目標のタスクは提出済みですが、完成条件のテストが不合格です。"
                                                   "原因を直してから終えてください。\n" + tail}
        if not (p["finished"] or p["others"] or p["waiting"]):
            clear_goal(conn, sid, actor, "goal stopped: every task was set aside (%s)" % ", ".join(
                "#%d" % t["id"] for t in p["set_aside"]))
            return None
        why = []
        if p["others"]:
            why.append("他のセッションが作業中 " + ", ".join("#%d" % t["id"] for t in p["others"]))
        if p["waiting"]:
            why.append("依存待ち " + ", ".join("#%d" % t["id"] for t in p["waiting"]))
        if p["set_aside"]:
            why.append("保留 " + ", ".join("#%d" % t["id"] for t in p["set_aside"]))
        return stop("このセッションが今できる作業なし（%s）" % "・".join(why))

    fp = fingerprint(conn, sid, goal)
    st["stall"] = st.get("stall", 0) + 1 if (fp == st.get("fp") and not marker) else 0
    st["fp"] = fp
    t = work[0]
    if st["stall"] >= cfg["max_stall"]:
        if t["owner_session_id"] == sid:
            conn.execute("UPDATE tasks SET status='queued', claimed_by=NULL, owner_session_id=NULL, lease_until=NULL, "
                         "avoid_agent='claude', progress=?, updated_at=? WHERE id=?",
                         ("停滞のため別AIへ（%d回進展なし）" % st["stall"], now, t["id"]))
            audit.log(conn, actor, "autopilot.handoff", "task #%d handed to another agent: no progress %d times" % (
                t["id"], st["stall"]), task_id=t["id"])
        st["stall"] = 0
        return stop("%d回続けて進展なし（#%d）" % (cfg["max_stall"], t["id"]))
    st["rounds"] = st.get("rounds", 0) + 1
    st["last_reason"] = None
    _save_state(conn, sid, st)
    _daily(conn, now, add=1)
    audit.log(conn, actor, "autopilot.continue", "continue with task #%d (round %d, stall %d)" % (
        t["id"], st["rounds"], st["stall"]), task_id=t["id"])
    return {"decision": "block", "reason": continue_message(t, t["owner_session_id"] == sid, len(work), goal, cfg)}


def prompt_hook(conn, event, now=None):
    """UserPromptSubmit: heartbeat, and a short explicit "止めて" stops this session's autopilot."""
    if os.environ.get("FCMACC_NO_AUTOPILOT"):
        return None
    sid = event.get("session_id") or ""
    if not get_session(conn, sid):
        return None
    touch(conn, sid, now)
    st = get_session(conn, sid)["state"]
    if st.get("same") or st.get("last_msg"):          # the owner spoke: an answer like the last one is not idling
        st["same"], st["last_msg"] = 0, ""
        _save_state(conn, sid, st)
    if STOP_PROMPT_RE.match(event.get("prompt") or ""):
        request_stop(conn, sid, actor="human:owner")
    return None


def session_end_hook(conn, event):
    """SessionEnd: give back the claimed tasks this session owns (branch and progress stay)."""
    if os.environ.get("FCMACC_NO_AUTOPILOT"):
        return 0
    sid = event.get("session_id") or ""
    if not sid or not get_session(conn, sid):
        return 0
    conn.execute("BEGIN IMMEDIATE")          # a task taken over meanwhile is not this session's to give back
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM tasks WHERE status='claimed' AND owner_session_id=?", (sid,))]
        conn.execute("UPDATE tasks SET status='queued', claimed_by=NULL, owner_session_id=NULL, lease_until=NULL, "
                     "attempts=max(attempts-1, 0), updated_at=? WHERE status='claimed' AND owner_session_id=?",
                     (time.time(), sid))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    for i in ids:
        audit.log(conn, "autopilot:" + sid[:8], "task.release",
                  "task #%d released: 会話の終了（作業用ブランチと進み具合は残す）" % i, task_id=i)
    return len(ids)


def heartbeat_hook(conn, event, now=None, min_interval=60):
    """PostToolUse: renew this session's task leases, at most once a minute. Unregistered sessions: no-op."""
    if os.environ.get("FCMACC_NO_AUTOPILOT"):
        return
    now = time.time() if now is None else now
    s = get_session(conn, event.get("session_id") or "")
    if s and now - (s["heartbeat_at"] or 0) >= min_interval:
        touch(conn, s["session_id"], now)


# ------------------------------------------------------------------ context for new / resumed sessions

def session_context(conn, cfg=None, source="", session_id=None):
    if os.environ.get("FCMACC_NO_AUTOPILOT"):
        return ""
    lines = ["【作業状態（%s）】" % (source or "session")]
    pg = get_project_goal(conn)
    if pg:
        lines.append("プロジェクトの目標（参考。これを理由に会話を続ける必要はない）：%s" % pg["text"])
    s = get_session(conn, session_id)
    goal = get_goal(conn, session_id)
    if s:
        touch(conn, session_id)
    if goal:
        lines.append("このセッションの役割：%s。目標：%s" % (s["role"], goal["text"]))
        for t in goal_tasks(conn, goal):
            owner = "このセッション" if t["owner_session_id"] == session_id else (t["owner_session_id"] or "-")[:8]
            lines.append("- #%d [%s・所有 %s] %s" % (t["id"], t["status"], owner, t["title"]))
        lines.append("実行できる作業がある間だけ Stop フックが継続を指示する。")
        chars = 2500
    else:
        lines.append("このセッションの役割：%s（自動継続なし。質問に答えたら普通に終えてよい）。"
                     "開発を任せる場合だけ `bin/fcmacc goal set \"…\" --tasks N` を使う。" % (
                         s["role"] if s else "未設定＝相談"))
        q = conn.execute("SELECT id, status, title, owner_session_id FROM tasks WHERE status IN "
                         "('queued','claimed','review') ORDER BY priority DESC, id LIMIT 6").fetchall()
        if q:
            lines.append("タスク表（参考。所有者がいるタスクには触れない）：")
            lines += ["- #%d [%s%s] %s" % (r["id"], r["status"], "・所有あり" if r["owner_session_id"] else "",
                                           r["title"]) for r in q]
        chars = 1200
    cur = paths.ROOT / "handoff" / "CURRENT.md"
    if cur.exists():
        lines += ["", "handoff/CURRENT.md の冒頭：", cur.read_text(encoding="utf-8")[:chars]]
    return "\n".join(lines)


def compact_instructions(conn, session_id=None):
    keep = ["要約には次を必ず残す：このセッションの役割と目標、所有しているタスクの番号と作業用ブランチ（task/<番号>）と進み具合、"
            "決めたことと理由、失敗した方法、次の一手。秘密情報は書かない。"]
    goal = get_goal(conn, session_id)
    if goal:
        keep.append("目標：" + goal["text"] + "（タスク " + ", ".join("#%d" % i for i in goal["tasks"]) + "）")
    return "\n".join(keep)


# ------------------------------------------------------------------ session task flow

def start_task(conn, task_id, actor, session_id=None):
    """Claim a task for this session (exclusive) and prepare its worktree; a taken-over task keeps its worktree."""
    from . import worker
    t, previous = tasks.claim_for_session(conn, task_id, actor, session_id)
    path, branch = worker.ensure_worktree(task_id, worker.load_config())
    audit.log(conn, actor, "task.claim", "task #%d started in session %s (%s)%s" % (
        task_id, (session_id or "-")[:8], branch, " after takeover from %s" % previous if previous else ""),
        task_id=task_id)
    return path, branch


def submit_task(conn, task_id, actor, summary="", cfg=None, session_id=None):
    """Completion gate: tests must pass in the task worktree, then commit and send to cross-vendor review."""
    from . import worker
    cfg = _cfg(cfg or load_config())
    t = tasks.get(conn, task_id)
    if t["status"] == "claimed" and t["owner_session_id"] and session_id and t["owner_session_id"] != session_id \
            and (t["lease_until"] or 0) > time.time():
        raise tasks.TaskOwned("task #%d is owned by session %s" % (task_id, t["owner_session_id"][:8]))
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
    reviewer = cfg["reviewer"]
    tasks.submit_for_review(conn, task_id, actor, "branch task/%d" % task_id, summary or "", reviewer)
    return True, "submitted to %s" % reviewer
