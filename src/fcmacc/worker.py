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

from . import adapters, audit, breaker, confine, paths, protected, router, tasks, usage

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
    """(stat, diff, full_length). The diff is cut at DIFF_CHARS; full_length > DIFF_CHARS means it was cut."""
    stat = _git(["diff", "--stat", "%s...HEAD" % base_branch(cfg)], path)
    diff = _git(["diff", "%s...HEAD" % base_branch(cfg)], path)
    full = len(diff)
    if full > DIFF_CHARS:
        diff = diff[:DIFF_CHARS] + "\n...（差分が長いため %d 文字で打ち切り）\n" % DIFF_CHARS
    return stat, diff, full


TOO_LARGE_MARK = "差分が長く自動レビューでは合格にしない"


# ------------------------------------------------------------------ auto-merge (L1, docs/05)

def _remove_worktree(task_id):
    path = worktree_root() / ("task-%d" % task_id)
    if path.exists():
        _git(["worktree", "remove", "--force", str(path)], paths.ROOT, check=False)
    _git(["worktree", "prune"], paths.ROOT, check=False)


def _rework(conn, t, actor, why):
    """Throw the branch away and queue the task again on a fresh main (counts as an attempt)."""
    _remove_worktree(t["id"])
    _git(["branch", "-D", "task/%d" % t["id"]], paths.ROOT, check=False)
    conn.execute("UPDATE tasks SET reviewer=NULL, merge_note=? WHERE id=?", (why[:500], t["id"]))
    tasks.fail(conn, t["id"], actor, "取り込み不可のため作り直し：" + why)


RESOLVED_MARK = "衝突を解消"
CONFLICT_MARKERS = re.compile(r"^(<{7}|>{7})( |$)", re.M)


def resolve_prompt(t, files):
    return """作業用ブランチ task/%d に最新の main を取り込んだところ、次のファイルで衝突しました：%s

タスク #%d「%s」の変更と、main 側の変更の両方を活かして、衝突マーカー（<<<<<<< ======= >>>>>>>）をすべて解消してください。
- 衝突したファイル以外は変えない。新しい機能は足さない。
- どちらかの変更を黙って捨てない。両立できないときは main 側を残し、最後の行に「両立できない：理由」と書く。
- git のコミットはしない（こちらで行う）。
- 最後に、何をどう解消したかを3行以内で書く。
""" % (t["id"], "、".join(files), t["id"], t["title"])


def run_branch_tests(cfg, path, timeout=1200):
    """A task branch's tests, inside the macOS sandbox unless confine_tests is off (confine.py, #23)."""
    return confine.run_tests(cfg.get("merge_test_cmd", ["python3", "-m", "unittest", "discover", "-s", "tests"]),
                             path, timeout, cfg.get("confine_tests", True))


def _try_resolve(conn, t, cfg, path, actor):
    """Let an agent other than the reviewer resolve a merge conflict in the task worktree.

    Returns a short failure reason, or None when the merge commit is made and the tests pass
    (the task then goes back to review, because its code changed)."""
    files = [f for f in _git(["diff", "--name-only", "--diff-filter=U"], path).splitlines() if f]
    resolver = "codex" if t["reviewer"] == "claude" else "claude"
    if not files or breaker.is_open(conn, resolver):
        return "衝突の解消を試せない（%s）" % ("対象なし" if not files else resolver + " が利用枠で停止中")
    text, failure, _res = call_agent(conn, {"agent": resolver, "effort": "medium"}, resolve_prompt(t, files),
                                     path, t["id"], cfg, True, actor)
    if failure:
        return "衝突の解消に失敗（%s: %s）" % (resolver, failure)
    left = [f for f in files if (path / f).exists() and CONFLICT_MARKERS.search(
        (path / f).read_text(encoding="utf-8", errors="replace"))]
    if left or "両立できない" in text:
        return "衝突が残った：" + ("、".join(left) or text.strip().splitlines()[-1][:200])
    _git(["add", "-A"], path)
    if _git(["diff", "--name-only", "--diff-filter=U"], path).strip():
        return "衝突が残った"
    _git(["commit", "-q", "--no-edit"], path)
    test = run_branch_tests(cfg, path)
    # as in merge_one: a missing sandbox is not the branch's fault, so no redo. The resolved code goes to
    # re-review as usual; merge_one runs the tests again before anything is pushed.
    untested = test.returncode == confine.UNAVAILABLE
    if test.returncode != 0 and not untested:
        return "衝突解消後のテストが不合格：" + (test.stderr or test.stdout)[-300:]
    note = "%s（%s）：%s。再レビュー待ち%s" % (RESOLVED_MARK, resolver, "、".join(files),
                                        "（サンドボックスが使えずテスト未実行。取り込み時に実行）" if untested else "")
    conn.execute("UPDATE tasks SET status='review', merge_note=?, updated_at=? WHERE id=?",
                 (note[:500], time.time(), t["id"]))
    audit.log(conn, actor, "task.conflict_resolved", "task #%d: merge conflict resolved by %s (%s), back to review"
              % (t["id"], resolver, ", ".join(files)[:200]), task_id=t["id"])
    audit.log(conn, actor, "task.review_requested", "task #%d -> review again after the conflict resolution"
              % t["id"], task_id=t["id"], detail={"sha": _git(["rev-parse", "HEAD"], path).strip()})
    return None


def _last_event(conn, task_id, kind):
    row = conn.execute("SELECT id, detail FROM events WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                       (task_id, kind)).fetchone()
    if not row:
        return None, {}
    try:
        return row["id"], json.loads(row["detail"] or "{}")
    except ValueError:
        return row["id"], {}


def review_gate(conn, task_id, branch, mainline=()):
    """Why the branch may not be merged, or None (#34).

    It must have been submitted with its commit recorded, a review must have accepted it after that
    submission, and nothing but merges of main may have been added on top of the submitted commit
    (commits reachable from `mainline`, e.g. origin/main, are not counted). A task closed with `task done`
    therefore never merges, and neither does a commit made after the review.
    Limit: the content of such a merge commit itself is not checked (an edit hidden in a merge would pass)."""
    req_id, req = _last_event(conn, task_id, "task.review_requested")
    if req_id is None:
        return "提出の記録が無い"
    rev_id, rev = _last_event(conn, task_id, "task.reviewed")
    if rev_id is None or rev_id < req_id or not rev.get("accept"):
        return "最後の提出のあとにレビュー合格の記録が無い"
    sha = req.get("sha")
    if not sha:
        return "提出時のコミットが記録されていない"
    if subprocess.run(["git", "merge-base", "--is-ancestor", sha, branch], cwd=str(paths.ROOT),
                      capture_output=True).returncode != 0:
        return "提出時のコミット %s がブランチに無い" % sha[:10]
    added = _git(["rev-list", "--no-merges", branch, "^" + sha] + ["^" + m for m in mainline],
                 paths.ROOT, check=False).split()
    if added:
        return "レビューのあとにコミットが %d 件足された" % len(added)
    return None


def _back_to_review(conn, t, actor, why, branch):
    """Refused: the current head goes to review again, pinned this time (#34)."""
    head = _git(["rev-parse", branch], paths.ROOT).strip()
    note = "取り込まずレビューに戻した：%s" % why
    conn.execute("UPDATE tasks SET status='review', merge_note=?, updated_at=? WHERE id=?",
                 (note[:500], time.time(), t["id"]))
    audit.log(conn, actor, "task.review_requested", "task #%d -> review again before merge: %s" % (t["id"], why),
              task_id=t["id"], detail={"sha": head, "why": why})


MERGE_ACTION = "merge task #%d at %s"


def human_gate(conn, t, branch, target, actor):
    """True when the branch may merge without a human, or a human approved this very commit (#38).

    A branch that changes a protected file (protected.py) needs an approval whose action names the task and
    the reviewed commit. The task stays 'done' meanwhile; one approval request per commit."""
    # --no-renames: a protected file moved elsewhere shows as its deletion (old name) plus the new name
    changed = _git(["diff", "--name-only", "--no-renames", "%s...%s" % (target, branch)], paths.ROOT).split()
    hits = protected.hits(changed)
    if not hits:
        return True
    _req_id, req = _last_event(conn, t["id"], "task.review_requested")
    action = MERGE_ACTION % (t["id"], (req.get("sha") or "")[:12])
    rows = conn.execute("SELECT status FROM approvals WHERE task_id=? AND action=? ORDER BY id DESC",
                        (t["id"], action)).fetchall()
    if rows and rows[0]["status"] == "approved":
        return True
    if not rows:
        reason = "設定・実行系のファイルを変える（%s）ため、取り込みには人の承認が要る" % "、".join(hits[:10])
        cur = conn.execute("INSERT INTO approvals(task_id, action, reason, requested_by, created_at) "
                           "VALUES (?,?,?,?,?)", (t["id"], action, reason[:1000], actor, time.time()))
        audit.log(conn, actor, "approval.requested", "approval #%d for task #%d: %s" % (cur.lastrowid, t["id"], action),
                  task_id=t["id"], detail={"files": hits[:50]})
    state = {"pending": "判断待ち", "rejected": "却下済み"}.get(rows[0]["status"] if rows else "pending", "判断待ち")
    conn.execute("UPDATE tasks SET merge_note=? WHERE id=?",
                 (("人の承認待ち（%s）：設定・実行系の変更 %s" % (state, "、".join(hits[:5])))[:500], t["id"]))
    return False


def merge_one(conn, t, cfg, actor):
    """Merge an accepted task branch into main and push, only if the merged tree passes the tests.

    Allowed by docs/05 (L1: merging into this repo's main after a cross-vendor review passed).
    Fast-forward push only: a concurrent change makes the push fail and the next run retries.
    """
    branch = "task/%d" % t["id"]
    if not _git(["branch", "--list", branch], paths.ROOT).strip():
        conn.execute("UPDATE tasks SET merged_at=?, merge_note='no branch' WHERE id=?", (time.time(), t["id"]))
        return "no-branch"
    remote, base = cfg.get("remote", "origin"), base_branch(cfg)
    _git(["fetch", "-q", remote, base], paths.ROOT)
    target = "%s/%s" % (remote, base)
    # only the remote main counts as "main": unpushed commits on the local main are not reviewed work either
    why = review_gate(conn, t["id"], branch, mainline=[target])
    if why:
        _back_to_review(conn, t, actor, why, branch)
        return "not-reviewed"
    if not human_gate(conn, t, branch, target, actor):
        return "needs-human"
    path, _ = ensure_worktree(t["id"], cfg)
    if subprocess.run(["git", "merge", "-q", "--no-edit", "-m", "Merge %s (reviewed by %s)" % (branch, t["reviewer"]),
                       target], cwd=str(path), capture_output=True).returncode != 0:
        # one resolution attempt per task: a second conflict after a resolution means redo from scratch
        if cfg.get("resolve_conflicts", True) and RESOLVED_MARK not in (t["merge_note"] or ""):
            why = _try_resolve(conn, t, cfg, path, actor)
            if why is None:
                return "resolved"
        else:
            why = "最新のmainと衝突"
        _git(["merge", "--abort"], path, check=False)
        _rework(conn, t, actor, why if "衝突" in why else "最新のmainと衝突：" + why)
        return "conflict"
    test = run_branch_tests(cfg, path)
    if test.returncode == confine.UNAVAILABLE:     # not the branch's fault: nothing pushed, the next run retries
        conn.execute("UPDATE tasks SET merge_note=? WHERE id=?", ("テスト未実行（次回再試行）：" + test.stderr[:200], t["id"]))
        return "no-sandbox"
    if test.returncode != 0:
        _rework(conn, t, actor, "取り込み後のテストが不合格：" + (test.stderr or test.stdout)[-400:])
        return "tests-failed"
    p = subprocess.run(["git", "push", "-q", remote, "HEAD:refs/heads/%s" % base], cwd=str(path),
                       capture_output=True, text=True, timeout=300, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if p.returncode != 0:
        conn.execute("UPDATE tasks SET merge_note=? WHERE id=?", ("push失敗（次回再試行）：" + p.stderr[-200:], t["id"]))
        return "push-failed"
    head = _git(["rev-parse", "HEAD"], path).strip()
    conn.execute("UPDATE tasks SET merged_at=?, merge_note=? WHERE id=?", (time.time(), "merged " + head[:10], t["id"]))
    audit.log(conn, actor, "task.merged", "task #%d merged into %s (%s)" % (t["id"], base, head[:10]), task_id=t["id"])
    _remove_worktree(t["id"])
    follow_main(remote, base, conn, actor)
    return "merged"


def follow_main(remote, base, conn=None, actor="worker"):
    """Bring the main checkout along (launchd runs the code from there), when nobody is editing it.

    Edits under records/ alone do not count: the audit mirror records/events/*.jsonl changes all the time.
    `merge --ff-only` itself refuses when an incoming commit touches one of those edited files, so nothing
    local is overwritten. Any other local edit, another branch checked out, or local commits not on the
    remote: leave it alone. Returns True when the checkout now matches the remote (or sits on top of it).

    #20: local commits that only touch records/ (the audit mirror, worklogs) are moved on top of the remote
    with a rebase, provided no locally edited file is also changed by the incoming commits. A failed rebase
    is aborted. Nothing is pushed: the next records commit goes out with the next human or AI push.

    #26: a rebase that times out is aborted; a local merge commit is left alone (a rebase would flatten it);
    an autostash that comes back with conflicts is not a success: it is logged (worker.follow_problem, shown in
    the morning report) and False is returned. The edits stay safe in the stash.
    """
    if _git(["rev-parse", "--abbrev-ref", "HEAD"], paths.ROOT).strip() != base:
        return False
    dirty = [line[3:].split(" -> ")[-1].strip('"') for line in _git(["status", "--porcelain", "--untracked-files=no"],
                                                   paths.ROOT).splitlines() if line.strip()]
    if any(not f.startswith("records/") for f in dirty):
        return False
    target = "%s/%s" % (remote, base)
    _git(["fetch", "-q", remote, base], paths.ROOT, check=False)
    _git(["merge", "-q", "--ff-only", target], paths.ROOT, check=False)
    if _rev("HEAD") != _rev(target) and _rev_ok(target):
        _ok, problem = _rebase_records_only(target, dirty)
        if problem:
            if conn is not None:
                audit.log(conn, actor, "worker.follow_problem", "手元mainの追随：" + problem)
            return False
    return _is_ancestor(target, "HEAD")


def _rev(ref):
    return _git(["rev-parse", "-q", "--verify", ref], paths.ROOT, check=False).strip()


def _rev_ok(ref):
    return bool(_rev(ref))


def _is_ancestor(a, b):
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=str(paths.ROOT),
                          capture_output=True).returncode == 0


REBASE_TIMEOUT = 120


def _run_rebase(target):
    return subprocess.run(["git", "rebase", "-q", "--autostash", target], cwd=str(paths.ROOT),
                          capture_output=True, text=True, timeout=REBASE_TIMEOUT)


def _unmerged():
    return [f for f in _git(["diff", "--name-only", "--diff-filter=U"], paths.ROOT, check=False).splitlines() if f]


def _rebase_in_progress():
    for d in ("rebase-merge", "rebase-apply"):
        where = _git(["rev-parse", "--git-path", d], paths.ROOT, check=False).strip()
        if where and (paths.ROOT / where).exists():      # an absolute path replaces ROOT here
            return True
    return False


def _not_restored(before):
    """After an aborted rebase: what still differs from the state before it (#28). Empty when all is back."""
    left = []
    if _rebase_in_progress():
        left.append("載せ直しの途中の状態が残っている")
    if _rev("HEAD") != before:
        left.append("HEAD が載せ直し前と違う（前 %s）" % before[:10])
    clash = _unmerged()
    if clash:
        left.append("未解決の衝突：" + "、".join(clash))
    return left


def _rebase_records_only(target, dirty):
    """Rebase local records-only commits onto target.

    Returns (done, problem): done is True when HEAD now sits on top of target; problem is a short note for a
    person when something went wrong (None when the rebase was simply not tried, or worked)."""
    if _is_ancestor(target, "HEAD"):
        return True, None                                 # already on top of the remote
    if _git(["rev-list", "--merges", target + "..HEAD"], paths.ROOT, check=False).strip():
        return False, None                                # a local merge commit: a rebase would flatten it
    local = [f for f in _git(["log", "--format=", "--name-only", target + "..HEAD"], paths.ROOT).splitlines() if f]
    if not local or any(not f.startswith("records/") for f in local):
        return False, None                                # real local work: a person decides
    incoming = set(f for f in _git(["diff", "--name-only", "HEAD..." + target], paths.ROOT).splitlines() if f)
    if incoming & set(dirty):
        return False, None                                # the uncommitted edit would clash
    before = _rev("HEAD")
    try:
        p = _run_rebase(target)
    except subprocess.TimeoutExpired:
        _git(["rebase", "--abort"], paths.ROOT, check=False)
        left = _not_restored(before)
        if left:                                          # #28: say so, do not claim it was undone
            return False, "載せ直しが%d秒で終わらず中止を試みたが、元に戻っていない：%s（要確認）" % (
                REBASE_TIMEOUT, "、".join(left))
        return False, "載せ直しが%d秒で終わらず、中止して元に戻した" % REBASE_TIMEOUT
    if p.returncode != 0:
        _git(["rebase", "--abort"], paths.ROOT, check=False)
        return False, None
    clash = _unmerged()
    if clash or "autostash" in ((p.stderr or "") + (p.stdout or "")).lower() and "conflict" in (p.stderr or "").lower():
        return False, ("載せ直しは済んだが、手元の編集（autostash）の戻しが衝突した：%s。編集は stash に残っている"
                       "（git stash list）。衝突を解いてから stash を消す" % ("、".join(clash) or "ファイル不明"))
    return True, None


# ------------------------------------------------------------------ prompts

def looks_l2(text):
    """L2 keywords in a task's text (policy l2_action_keywords, l2_action_keywords_ja). Conservative on purpose.

    English keywords match as whole words. Japanese ones (#42) match as substrings, since Japanese has no
    spaces between words; full-width letters are folded first (ＡＰＩキー -> APIキー)."""
    import unicodedata
    low = unicodedata.normalize("NFKC", text or "").lower()
    policy = adapters.load_policy()
    hits = [k for k in policy["l2_action_keywords"] if re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(k), low)]
    hits += [k for k in policy.get("l2_action_keywords_ja", [])
             if unicodedata.normalize("NFKC", k).lower() in low]
    return hits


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
        failure = breaker.classify_result(res) or "error"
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
    avoid = [t["avoid_agent"]] if "avoid_agent" in t.keys() and t["avoid_agent"] else []
    route = router.choose(t["task_class"], quota, exclude_agents=list(cfg.get("_missing") or []) + avoid)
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
                            route["reviewer_agent"], sha=_git(["rev-parse", "HEAD"], path).strip())
    return "submitted"


def review_one(conn, t, cfg, quota, actor):
    reviewer = t["reviewer"]
    if quota.get(reviewer, 0) >= 100:
        return "waiting"
    routes = router.load_routes()
    step = next((s for s in routes["classes"]["review"]["ladder"] if s["agent"] == reviewer), None)
    if step is None:    # #36: a reviewer without a CLI (muse: answers come in with `review import`)
        return "external"
    path, _branch = ensure_worktree(t["id"], cfg)
    stat, diff, full = branch_diff(path, cfg)
    if full > DIFF_CHARS:
        # #43: a reviewer that saw only part of the change must not pass it. No AI call (it could only judge
        # a part); the task waits in review for a full review: `review packet` (Muse) or a person.
        if TOO_LARGE_MARK not in (t["merge_note"] or ""):
            note = "%s（%d 文字、上限 %d）。`review packet --tasks %d` で全体をレビューに出す" % (
                TOO_LARGE_MARK, full, DIFF_CHARS, t["id"])
            conn.execute("UPDATE tasks SET merge_note=? WHERE id=?", (note, t["id"]))
            audit.log(conn, actor, "task.review_too_large", "review of #%d: diff of %d chars exceeds %d, left for a "
                      "full review" % (t["id"], full, DIFF_CHARS), task_id=t["id"])
        return "too-large"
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
    def fresh_quota(when=None):
        """#37: read the Codex record again before every step: the previous step may have used Codex."""
        rl = usage.codex_latest_rate_limits()
        states = breaker.refresh(conn, now=when, actor=actor, rl=rl)
        return states, breaker.quota_view(conn, now=when, rl=rl, unknown_as_full=True)

    try:
        states, quota = fresh_quota(now)
        if not adapters.claude_auth()[0]:
            breaker.trip(conn, "claude", "Claude CLI not logged in with a subscription", actor=actor)
            states, quota = fresh_quota(now)
        cfg["_missing"] = [a for a, s in adapters.available_agents().items() if s["installed"] is False]
        out = {"live": live, "quota": quota, "breakers": {a: s["open"] for a, s in states.items()}, "steps": []}
        if not live:
            for t in tasks.listing(conn, "queued", limit=max_tasks):
                out["steps"].append({"task": t["id"], "plan": router.choose(t["task_class"], quota,
                                                                            exclude_agents=cfg["_missing"])})
            return out
        for t in conn.execute("SELECT * FROM tasks WHERE status='review' ORDER BY priority DESC, id").fetchall():
            _states, quota = fresh_quota()
            try:
                res = review_one(conn, t, cfg, quota, actor)
            except Exception as e:  # noqa: BLE001 - #36: one review must not stop the others; next run retries
                audit.log(conn, actor, "worker.review_error", "review of #%d: %s" % (t["id"], str(e)[:300]),
                          task_id=t["id"])
                res = "error: %s" % str(e)[:200]
            out["steps"].append({"task": t["id"], "review": res})
        if cfg.get("auto_merge"):
            for t in conn.execute("SELECT * FROM tasks WHERE status='done' AND merged_at IS NULL "
                                  "AND reviewer IS NOT NULL ORDER BY id").fetchall():
                try:
                    out["steps"].append({"task": t["id"], "merge": merge_one(conn, t, cfg, actor)})
                except Exception as e:  # noqa: BLE001 - next run retries
                    out["steps"].append({"task": t["id"], "merge": "error: %s" % str(e)[:200]})
        for _ in range(max_tasks):
            t = tasks.claim(conn, actor, lease_seconds=cfg["task_timeout_seconds"] + 600,
                            risks=cfg["risks"])
            if not t:
                break
            _states, quota = fresh_quota()
            try:
                res = execute(conn, t, cfg, quota, actor)
            except Exception as e:  # keep the loop alive; the task records the error
                try:
                    tasks.fail(conn, t["id"], actor, "worker error: %s" % e)
                except ValueError:  # #41: already moved on (e.g. blocked for approval, released): keep that state
                    audit.log(conn, actor, "worker.exec_error", "task #%d: %s" % (t["id"], str(e)[:300]),
                              task_id=t["id"])
                res = "failed"
            out["steps"].append({"task": t["id"], "result": res})
            _states, quota = fresh_quota()
            if res == "deferred" and all(quota.get(a, 0) >= 100 for a in breaker.AGENTS):
                break
        audit.log(conn, actor, "worker.run", "worker: %d step(s)" % len(out["steps"]), detail=out)
        return out
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
