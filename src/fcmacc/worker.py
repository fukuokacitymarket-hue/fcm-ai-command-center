"""Unattended worker loop (phase 2): review -> claim -> route -> run -> submit for review.

One run handles a bounded number of tasks and then exits; launchd starts it
at night (see schedule.py). Guarantees:

- only risks listed in config/worker.json are claimed (never L2); a task whose
  text names an L2 action is parked for human approval instead of run
- each task runs in its own git worktree on branch `task/<id>`; the worker
  never pushes and never merges (merging to main is for a human or a later,
  separately approved step)
- quota: agents whose breaker is open are skipped; a usage-limit or login
  failure trips the breaker and hands the task back without using an attempt
- review is always by the other vendor; the reviewer gets the task, the
  handoff note and the diff only, and has no write tools
- a lock file keeps two workers from running at once
"""

import fcntl
import json
import os
import re
import subprocess
import tempfile
import time

from . import adapters, audit, breaker, paths, router, tasks, usage

DIFF_CHARS = 30000
NEEDS_APPROVAL = re.compile(r"^NEEDS_APPROVAL:\s*(.+)$", re.M)


def load_config():
    with open(paths.CONFIG_DIR / "worker.json", encoding="utf-8") as f:
        return json.load(f)


def worktree_root():
    return paths.DATA_DIR / "worktrees"


# ------------------------------------------------------------------ git helpers

def _git(args, cwd, check=True):
    p = subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True, timeout=120)
    if check and p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args[:2]), p.stderr.strip()[-300:]))
    return p.stdout


def base_branch(cfg):
    return cfg.get("base_branch", "main")


def ensure_worktree(task_id, cfg):
    path = worktree_root() / ("task-%d" % task_id)
    branch = "task/%d" % task_id
    if path.exists():
        return path, branch
    worktree_root().mkdir(parents=True, exist_ok=True)
    exists = _git(["branch", "--list", branch], paths.ROOT).strip()
    if exists:
        _git(["worktree", "add", str(path), branch], paths.ROOT)
    else:
        _git(["worktree", "add", "-b", branch, str(path), base_branch(cfg)], paths.ROOT)
    return path, branch


def commit_all(path, message):
    if not _git(["status", "--porcelain"], path).strip():
        return False
    _git(["add", "-A"], path)
    _git(["commit", "-q", "-m", message], path)
    return True


def branch_diff(path, cfg):
    stat = _git(["diff", "--stat", "%s...HEAD" % base_branch(cfg)], path)
    diff = _git(["diff", "%s...HEAD" % base_branch(cfg)], path)
    if len(diff) > DIFF_CHARS:
        diff = diff[:DIFF_CHARS] + "\n...（差分が長いため %d 文字で打ち切り）\n" % DIFF_CHARS
    return stat, diff


# ------------------------------------------------------------------ prompts

def looks_l2(text):
    """L2 keywords present as whole words (policy l2_action_keywords). Conservative on purpose."""
    low = (text or "").lower()
    return [k for k in adapters.load_policy()["l2_action_keywords"]
            if re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(k), low)]


def exec_prompt(t, branch):
    notes = ""
    if t["attempts"] > 1 and t["result"]:
        notes = "\n## 前回の結果・レビュー指摘\n%s\n" % t["result"][-4000:]
    return """あなたは FCM AI Command Center の無人ワーカーです。人間はいません。質問せずに作業を完了してください。

## タスク #%d（区分 %s／リスク %s）
%s

%s
%s
## 守ること
- 作業場所はこのgit worktree（ブランチ %s）だけ。外のファイル、~/.codex・~/.claude、既存のFCM新サイトには触れない
- AGENTS.md と docs/05-permission-policy.md に従う。push・マージ・外部送信・課金・秘密情報の扱い・権限の拡大はしない
- それらが必要なら作業を止め、最後の行に `NEEDS_APPROVAL: <理由>` と書く
- コードを変えたら `python3 -m unittest discover -s tests` を実行する。変更はこのブランチにコミットしてよい
- records/ や handoff/ の更新・監査ログの記録は不要（ワーカーが監査ログと朝の報告に残す）
- 最後に日本語の引き継ぎメモを書く：やったこと／検証結果／未解決
""" % (t["id"], t["task_class"], t["risk"], t["title"], t["body"] or "", notes, branch)


def review_prompt(t, stat, diff):
    return """別ベンダーのAIが無人で行った作業をレビューしてください。あなたは独立したレビュー担当で、ファイルは変更しません。

## タスク #%d
%s

%s

## 作業者の引き継ぎメモ
%s

## 差分（統計）
%s

## 差分
```diff
%s
```

## 確認すること
- タスクの要求を満たしているか。明らかな不具合・テストの欠落はないか
- 秘密情報の混入、禁止フラグ（danger-full-access 等）、worktree外・既存FCMサイトへの変更がないか

出力は次のJSONだけにする：{"accept": true または false, "notes": "日本語で要点（不合格なら直すべき点）"}
""" % (t["id"], t["title"], t["body"] or "", (t["handoff"] or "")[:6000], stat[:3000], diff)


def parse_review(text):
    m = re.search(r"\{[^{}]*\"accept\"[^{}]*\}", text or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None
    return {"accept": bool(d.get("accept")), "notes": str(d.get("notes", ""))[:4000]}


# ------------------------------------------------------------------ running agents

def _agent_text(agent, res, out_file):
    """Final message text of a run, or '' when unavailable."""
    if agent == "codex":
        try:
            with open(out_file, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""
    try:
        d = json.loads(res.get("stdout") or "{}")
    except ValueError:
        return res.get("stdout") or ""
    if isinstance(d, dict):
        if d.get("is_error") or d.get("error"):
            return ""
        return str(d.get("result") or d.get("response") or "")  # claude/local: result, gemini: response
    return ""


def call_agent(conn, route, prompt, cwd, task_id, cfg, write, actor):
    agent = route["agent"]
    fd, out_file = tempfile.mkstemp(prefix="fcmacc-out-", suffix=".txt")
    os.close(fd)
    try:
        if agent == "claude":
            extra = ["--strict-mcp-config", "--no-session-persistence"]
            if not write:
                extra += ["--tools", "Read,Grep,Glob"]
            res = adapters.run(conn, "claude", prompt, model=route.get("model"), effort=route.get("effort"),
                               cwd=cwd, task_id=task_id, live=True, timeout=cfg["task_timeout_seconds"],
                               actor=actor, extra_args=extra,
                               permission_mode=cfg["claude_permission_mode"] if write else "default")
        elif agent in ("gemini", "local"):
            res = adapters.run(conn, agent, prompt, model=route.get("model"), effort=route.get("effort"),
                               cwd=cwd, task_id=task_id, live=True, timeout=cfg["task_timeout_seconds"],
                               actor=actor, sandbox="on", permission_mode="auto_edit" if write else "plan")
        else:
            res = adapters.run(conn, "codex", prompt, model=route.get("model"), effort=route.get("effort"),
                               cwd=cwd, task_id=task_id, live=True, timeout=cfg["task_timeout_seconds"],
                               actor=actor, sandbox="workspace-write" if write else "read-only",
                               codex_out=out_file)
        text = _agent_text(agent, res, out_file)
    finally:
        os.unlink(out_file)
    failure = None
    if res["returncode"] != 0 or not text.strip():
        failure = breaker.classify_failure((res.get("stdout") or "")[-4000:] + (res.get("stderr") or "")[-4000:]) \
            or "error"
    return text, failure, res


# ------------------------------------------------------------------ steps

def _fail_or_release(conn, t, agent, failure, actor):
    if failure in ("quota", "auth"):
        breaker.trip(conn, agent, "%s failure during task #%d" % (failure, t["id"]), actor=actor)
        tasks.release(conn, t["id"], actor, "%s: %s" % (agent, failure))
        return "deferred"
    tasks.fail(conn, t["id"], actor, "%s run failed (%s)" % (agent, failure))
    return "failed"


def execute(conn, t, cfg, quota, actor):
    hits = looks_l2(t["title"] + "\n" + (t["body"] or ""))
    if hits:
        tasks.block_for_approval(conn, t["id"], actor, "run task #%d" % t["id"],
                                 "task text mentions L2 actions %s: needs a human decision" % hits)
        return "blocked"
    route = router.choose(t["task_class"], quota, exclude_agents=cfg.get("_missing"))
    if route["agent"] == "human":
        tasks.release(conn, t["id"], actor, route.get("note", "no agent available"))
        return "deferred"
    path, branch = ensure_worktree(t["id"], cfg)
    conn.execute("UPDATE tasks SET claimed_by=?, updated_at=? WHERE id=?", (route["agent"], time.time(), t["id"]))
    text, failure, _res = call_agent(conn, route, exec_prompt(t, branch), path, t["id"], cfg, True, actor)
    if failure:
        return _fail_or_release(conn, t, route["agent"], failure, actor)
    breaker.close(conn, route["agent"], actor=actor, reason="successful run")
    commit_all(path, "task #%d: %s\n\nUnattended run by %s %s/%s via fcmacc worker"
               % (t["id"], t["title"][:60], route["agent"], route.get("model"), route.get("effort")))
    need = NEEDS_APPROVAL.findall(text)
    if need:
        tasks.block_for_approval(conn, t["id"], route["agent"], "continue task #%d (branch %s)" % (t["id"], branch),
                                 need[-1][:500])
        return "blocked"
    tasks.submit_for_review(conn, t["id"], route["agent"], "branch %s" % branch, text[-8000:],
                            route["reviewer_agent"])
    return "submitted"


def review_one(conn, t, cfg, quota, actor):
    reviewer = t["reviewer"]
    if quota.get(reviewer, 0) >= 100:
        return "waiting"
    path, _branch = ensure_worktree(t["id"], cfg)
    stat, diff = branch_diff(path, cfg)
    routes = router.load_routes()
    step = next(s for s in routes["classes"]["review"]["ladder"] if s["agent"] == reviewer)
    text, failure, _res = call_agent(conn, dict(step), review_prompt(t, stat, diff), path, t["id"], cfg, False, actor)
    if failure:
        if failure in ("quota", "auth"):
            breaker.trip(conn, reviewer, "%s failure during review of #%d" % (failure, t["id"]), actor=actor)
        return "waiting"
    verdict = parse_review(text)
    if verdict is None:
        audit.log(conn, actor, "task.review_unparsed", "review of #%d returned no verdict" % t["id"], task_id=t["id"])
        return "waiting"
    breaker.close(conn, reviewer, actor=actor, reason="successful run")
    tasks.review(conn, t["id"], reviewer, verdict["accept"], verdict["notes"])
    if not verdict["accept"]:
        conn.execute("UPDATE tasks SET result=? WHERE id=?", ("レビュー不合格（%s）：%s" % (reviewer, verdict["notes"]), t["id"]))
    return "accepted" if verdict["accept"] else "rejected"


def run(conn, live=None, max_tasks=None, actor="worker", now=None):
    cfg = load_config()
    live = cfg.get("live_allowed", False) if live is None else live
    max_tasks = max_tasks or cfg["max_tasks_per_run"]
    lock_path = paths.DATA_DIR / "worker.lock"
    paths.DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return {"skipped": "another worker is running"}
    try:
        rl = usage.codex_latest_rate_limits()
        states = breaker.refresh(conn, now=now, actor=actor, rl=rl)
        if not adapters.claude_auth()[0]:
            breaker.trip(conn, "claude", "Claude CLI not logged in with a subscription", actor=actor)
        quota = breaker.quota_view(conn, now=now, rl=rl)
        cfg["_missing"] = [a for a, s in adapters.available_agents().items() if s["installed"] is False]
        out = {"live": live, "quota": quota, "breakers": {a: s["open"] for a, s in states.items()}, "steps": []}
        if not live:
            for t in tasks.listing(conn, "queued", limit=max_tasks):
                out["steps"].append({"task": t["id"], "plan": router.choose(t["task_class"], quota,
                                                                            exclude_agents=cfg["_missing"])})
            return out
        for t in conn.execute("SELECT * FROM tasks WHERE status='review' ORDER BY priority DESC, id").fetchall():
            out["steps"].append({"task": t["id"], "review": review_one(conn, t, cfg, quota, actor)})
            quota = breaker.quota_view(conn, rl=rl)
        for _ in range(max_tasks):
            t = tasks.claim(conn, actor, lease_seconds=cfg["task_timeout_seconds"] + 600,
                            risks=cfg["risks"])
            if not t:
                break
            try:
                res = execute(conn, t, cfg, quota, actor)
            except Exception as e:  # keep the loop alive; the task records the error
                tasks.fail(conn, t["id"], actor, "worker error: %s" % e)
                res = "failed"
            out["steps"].append({"task": t["id"], "result": res})
            quota = breaker.quota_view(conn, rl=rl)
            if res == "deferred" and all(quota.get(a, 0) >= 100 for a in breaker.AGENTS):
                break
        audit.log(conn, actor, "worker.run", "worker: %d step(s)" % len(out["steps"]), detail=out)
        return out
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
