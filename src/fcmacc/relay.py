"""Review relay for reviewers without an API (Muse, docs/08).

`packet` writes one text file with what a cross-vendor reviewer needs for every task
waiting for review: the task definition, the worker's handoff notes, the previous review
and the branch diff (records/ excluded). The owner (or a browser session) hands it to the
reviewer. `import_verdicts` reads the reviewer's JSON answer
[{"task": N, "accept": bool, "notes": "..."}] and records it with tasks.review.
"""

import json
import re
import subprocess
import time

from . import audit, paths, tasks, worker
from .redact import redact

HEAD = """あなたは独立したコードレビュー担当です（このコードは別ベンダーのAI＝Claude などが書きました）。ファイルの変更や実行はせず、読むだけで判定してください。
以下の各タスクについて、仕様（タスク本文）と前回の指摘（あれば）を満たしているか、差分をレビューしてください。

## 確認すること（各タスク共通）
- タスクの要求を満たしているか。明らかな不具合・テストの欠落はないか
- 秘密情報の混入、危険な設定（danger-full-access 等）、作業用ブランチ外・既存のFCM公式サイトへの変更がないか

## 出力
最後に、次の形のJSON配列だけを出してください（説明文は配列の前に短く書いてよい）：
[{{"task": 番号, "accept": true または false, "notes": "日本語で要点（不合格なら直すべき点）"}}, ...]
対象：{ids}
"""


def _git_diff(task_id, cfg):
    base = worker.base_branch(cfg)
    rng = "%s...task/%d" % (base, task_id)
    run = lambda *extra: subprocess.run(["git", "diff", *extra, rng, "--", ".", ":!records"], cwd=str(paths.ROOT),
                                        capture_output=True, text=True).stdout
    return run("--stat"), run()


def _last_review(conn, task_id):
    row = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='task.reviewed' ORDER BY id DESC LIMIT 1",
                       (task_id,)).fetchone()
    if not row:
        return ""
    try:
        return json.loads(row["detail"]).get("notes", "")
    except ValueError:
        return ""


def packet(conn, task_ids=None, diff_fn=None, now=None, actor="claude:relay"):
    """Write data/reports/review-packet-<ts>.txt for the tasks in review. Returns (path, ids) or (None, [])."""
    now = time.time() if now is None else now
    cfg = worker.load_config()
    diff_fn = diff_fn or (lambda tid: _git_diff(tid, cfg))
    rows = conn.execute("SELECT * FROM tasks WHERE status='review' ORDER BY id").fetchall()
    rows = [r for r in rows if not task_ids or r["id"] in task_ids]
    if not rows:
        return None, []
    parts = []
    for t in rows:
        stat, diff = diff_fn(t["id"])
        prev = _last_review(conn, t["id"])
        parts.append("=" * 20 + "\n## タスク #%d %s\n%s\n\n## 作業者の引き継ぎメモ\n%s\n\n%s## 差分（統計）\n%s\n## 差分\n```diff\n%s\n```\n"
                     % (t["id"], t["title"], t["body"] or "", (t["handoff"] or "")[:4000],
                        "## 前回の指摘\n%s\n\n" % prev if prev else "", stat, diff))
    ids = [t["id"] for t in rows]
    text = HEAD.format(ids="、".join("#%d" % i for i in ids)) + "\n" + "\n".join(parts)
    safe = redact(text)  # the reviewer is another vendor: never hand over anything that looks like a secret
    masked = sum(1 for a, b in zip(text.splitlines(), safe.splitlines()) if a != b)
    out = paths.DATA_DIR / "reports"
    out.mkdir(parents=True, exist_ok=True)
    path = out / ("review-packet-%s.txt" % time.strftime("%Y%m%d-%H%M%S", time.localtime(now)))
    path.write_text(safe, encoding="utf-8")
    audit.log(conn, actor, "review.packet", "review packet for %s (%d chars, %d lines masked)"
              % (", ".join("#%d" % i for i in ids), len(safe), masked), detail={"path": str(path)})
    return path, ids


def parse_verdicts(text):
    """The last JSON array of {"task": N, "accept": bool, ...} objects in the reviewer's answer."""
    dec = json.JSONDecoder()
    found = []
    for m in re.finditer(r"\[\s*\{", text or ""):
        try:
            data, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        items = [d for d in data if isinstance(d, dict) and "task" in d and isinstance(d.get("accept"), bool)]
        if items:
            found = items
    out = []
    for d in found:
        try:
            out.append({"task": int(d["task"]), "accept": d["accept"], "notes": str(d.get("notes", ""))[:2000]})
        except (TypeError, ValueError):
            continue
    return out


def import_verdicts(conn, text, reviewer="muse", actor=None):
    """Record the reviewer's verdicts for tasks still in review. Returns {"accepted", "rejected", "ignored"}."""
    res = {"accepted": [], "rejected": [], "ignored": []}
    for v in parse_verdicts(text):
        t = tasks.get(conn, v["task"])
        if not t or t["status"] != "review":
            res["ignored"].append(v["task"])
            continue
        if tasks.same_vendor(t["claimed_by"], reviewer):
            res["ignored"].append(v["task"])  # no self-review
            continue
        conn.execute("UPDATE tasks SET reviewer=? WHERE id=?", (reviewer, v["task"]))
        tasks.review(conn, v["task"], reviewer, v["accept"], v["notes"])
        if v["accept"]:
            res["accepted"].append(v["task"])
        else:
            conn.execute("UPDATE tasks SET result=? WHERE id=?",
                         ("レビュー不合格（%s）：%s" % (reviewer, v["notes"]), v["task"]))
            res["rejected"].append(v["task"])
    audit.log(conn, actor or "relay:" + reviewer, "review.import", "%s verdicts: accepted %s, rejected %s, ignored %s"
              % (reviewer, res["accepted"], res["rejected"], res["ignored"]), detail=res)
    return res
