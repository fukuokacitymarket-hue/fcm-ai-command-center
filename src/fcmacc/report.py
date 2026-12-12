"""Morning report: what happened in the last 24 hours, for the owner.

Written to data/reports/YYYY-MM-DD.md (runtime, not committed: it lists task
titles and branch names only, never conversation text) and announced with a
macOS notification.
"""

import json
import time

from . import audit, breaker, disk, paths, tasks, watch


def _count(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]


def _commit_of(note):
    """'merged 1a2b3c4d5e' -> 'コミット 1a2b3c4d5e' (merge_note is written by worker.merge_one)."""
    parts = (note or "").split()
    return "コミット " + parts[1] if len(parts) == 2 and parts[0] == "merged" else (note or "コミット不明")


RECORD_KINDS = {"task.review_requested": "提出", "task.reviewed": None, "task.merged": "取り込み", "task.fail": "失敗"}


def _accepted(event):
    """The verdict of a task.reviewed event: detail.accept (since 12/12); older events fall back to the summary."""
    try:
        accept = json.loads(event["detail"] or "{}").get("accept")
    except ValueError:
        accept = None
    return accept if isinstance(accept, bool) else event["summary"].endswith("accepted")


def track_record(conn, now=None, days=7):
    """Per implementing agent over the last `days`: submitted, accepted, rejected, merged, failed.

    Built from the audit log. An outcome counts for whoever last submitted the task for review
    (the actor of the latest task.review_requested before it)."""
    now = time.time() if now is None else now
    since = now - days * 86400
    last_by = {}
    stats = {}
    rows = conn.execute("SELECT ts, actor, kind, task_id, summary, detail FROM events WHERE kind IN (%s) AND task_id IS NOT NULL "
                        "ORDER BY id" % ",".join("?" * len(RECORD_KINDS)), list(RECORD_KINDS)).fetchall()
    for e in rows:
        if e["kind"] == "task.review_requested":
            last_by[e["task_id"]] = e["actor"]
        if e["ts"] < since:
            continue
        who = last_by.get(e["task_id"], e["actor"])
        col = RECORD_KINDS[e["kind"]] or ("合格" if _accepted(e) else "不合格")
        s = stats.setdefault(who, dict.fromkeys(("提出", "合格", "不合格", "取り込み", "失敗"), 0))
        s[col] += 1
    return stats


def daily(conn, now=None, hours=24):
    now = time.time() if now is None else now
    since = now - hours * 3600
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    lines = ["# 朝の報告 %s" % day, ""]

    by_status = dict(conn.execute("SELECT status, count(*) FROM tasks WHERE updated_at >= ? GROUP BY 1", (since,)).fetchall())
    lines += ["## タスク（直近%d時間に動いたもの）" % hours]
    if by_status:
        lines.append("、".join("%s %d件" % (tasks.status_ja(k), v) for k, v in sorted(by_status.items())))
    else:
        lines.append("なし")
    merged = conn.execute("SELECT id, title, merge_note FROM tasks WHERE merged_at >= ? ORDER BY id", (since,)).fetchall()
    if merged:
        lines += ["", "mainへ取り込み済み："] + ["- #%d %s（%s）" % (r["id"], r["title"], _commit_of(r["merge_note"]))
                                                for r in merged]
    # same condition as the worker's merge step: only reviewed work waits to be merged (#29). A task closed
    # with `task done` (e.g. replaced by another task) has no reviewer and is never merged.
    done = conn.execute("SELECT id, title, merge_note FROM tasks WHERE status='done' AND merged_at IS NULL "
                        "AND reviewer IS NOT NULL AND updated_at >= ? ORDER BY id", (since,)).fetchall()
    if done:
        lines += ["", "レビュー合格・取り込み待ち（夜のワーカーがテスト後に取り込む）："]
        lines += ["- #%d %s%s" % (r["id"], r["title"], "（%s）" % r["merge_note"] if r["merge_note"] else "")
                  for r in done]
    # sent back by the merge step: a conflict or failing tests (a resolved conflict waiting for re-review is not one)
    redo = conn.execute("SELECT id, title, merge_note FROM tasks WHERE merged_at IS NULL AND status IN ('queued','review') "
                        "AND (merge_note LIKE '%衝突%' OR merge_note LIKE '%テストが不合格%') "
                        "AND merge_note NOT LIKE '衝突を解消%' AND updated_at >= ? ORDER BY id", (since,)).fetchall()
    if redo:
        lines += ["", "取り込めず作り直し："] + ["- #%d %s — %s" % (r["id"], r["title"], r["merge_note"][:120])
                                                for r in redo]
    waiting = conn.execute("SELECT id, title, reviewer, merge_note FROM tasks WHERE status='review' ORDER BY id").fetchall()
    if waiting:                         # the note says why a review waits (#34 sent back, #43 too large)
        lines += ["", "レビュー待ち："] + ["- #%d %s（担当 %s）%s" % (r["id"], r["title"], r["reviewer"],
                                                                 " — " + r["merge_note"][:120] if r["merge_note"] else "")
                                         for r in waiting]
    stuck = tasks.stuck_on_deps(conn)    # #46: listed every morning until a person requeues or cancels
    if stuck:
        lines += ["", "前提が終わらないため待ち続けている（前提をやり直すか、取り消すか、依存を外す）："] + [
            "- #%d %s — %s" % (s["id"], s["title"], "、".join(why)) for s, why in stuck]
    failed = conn.execute("SELECT id, title FROM tasks WHERE status='failed' AND updated_at >= ? ORDER BY id", (since,)).fetchall()
    if failed:
        lines += ["", "失敗："] + ["- #%d %s" % (r["id"], r["title"]) for r in failed]
    follow = conn.execute("SELECT summary FROM events WHERE kind='worker.follow_problem' AND ts >= ? ORDER BY id",
                          (since,)).fetchall()
    if follow:                                          # #26: the main checkout needs a person
        lines += ["", "手元のmainで要確認："] + ["- " + r["summary"][:200] for r in follow]
    appr = conn.execute("SELECT id, task_id, action, reason FROM approvals WHERE status='pending' ORDER BY id").fetchall()
    lines += ["", "## 実績（直近7日、実装担当ごと）"]
    rec = track_record(conn, now)
    lines += ["- %s：%s" % (who, "、".join("%s %d" % kv for kv in s.items())) for who, s in sorted(rec.items())] or ["なし"]
    lines += ["", "## 承認待ち（L2）"]
    lines += ["- 承認#%d（タスク#%s）%s — %s" % (r["id"], r["task_id"], r["action"], r["reason"]) for r in appr] or ["なし"]
    # #39: every decision, so that one made under a borrowed 'human:' name is seen by the owner the next morning
    decided = conn.execute("SELECT id, task_id, action, status, decided_by, decided_at FROM approvals "
                           "WHERE decided_at >= ? ORDER BY id", (since,)).fetchall()
    lines += ["", "## 承認の決定（直近%d時間。決めた人は自己申告なので、覚えのないものは知らせてください）" % hours]
    lines += ["- 承認#%d（タスク#%s）%s：%s（%s、%s）" % (
        r["id"], r["task_id"], r["action"], {"approved": "承認", "rejected": "却下"}.get(r["status"], r["status"]),
        r["decided_by"] or "-", time.strftime("%m/%d %H:%M", time.localtime(r["decided_at"]))) for r in decided] \
        or ["なし"]

    def reason(task_id, kind):
        row = conn.execute("SELECT summary FROM events WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                           (task_id, kind)).fetchone()
        return row["summary"].split(": ", 1)[-1][:120] if row else "理由の記録なし"
    held = conn.execute("SELECT id, title FROM tasks WHERE status='blocked_approval' AND id NOT IN "
                        "(SELECT task_id FROM approvals WHERE status='pending' AND task_id IS NOT NULL) "
                        "ORDER BY id").fetchall()
    handed = conn.execute("SELECT id, title, avoid_agent FROM tasks WHERE avoid_agent IS NOT NULL "
                          "AND status IN ('queued','claimed') ORDER BY id").fetchall()
    lines += ["", "## 保留・別AIへの引き継ぎ"]
    lines += ["- 保留 #%d %s — %s" % (r["id"], r["title"], reason(r["id"], "autopilot.task_blocked")) for r in held]
    lines += ["- 引き継ぎ #%d %s（%s以外が担当）— %s" % (r["id"], r["title"], r["avoid_agent"],
                                                 reason(r["id"], "autopilot.handoff")) for r in handed]
    if not held and not handed:
        lines.append("なし")

    lines += ["", "## 使用枠"]
    for a in breaker.AGENTS:
        st = breaker.get(conn, a)
        if st["open"] and st["until"] > now:
            lines.append("- %s：停止中（%s まで）%s" % (a, time.strftime("%m/%d %H:%M", time.localtime(st["until"])),
                                                        breaker.reason_ja(st["reason"])))
        else:
            lines.append("- %s：利用可" % a)
    snap = conn.execute("SELECT used_percent, credits_balance FROM usage_snapshots WHERE provider='codex' "
                        "ORDER BY ts DESC LIMIT 1").fetchone()
    if snap:
        lines.append("- Codex 週の使用率 %.0f%%" % (snap["used_percent"] or 0))
    try:
        lines.append("- ディスクの空き %.0fGB" % (disk.free_bytes() / disk.GB))
        lines += ["- ⚠ " + m for _l, m in disk.alerts(disk.load_config())]
    except (OSError, ValueError, KeyError):
        pass

    ing = conn.execute("SELECT detail FROM events WHERE kind='ingest.nightly' AND ts >= ? ORDER BY id DESC LIMIT 1",
                       (since,)).fetchone()
    lines += ["", "## 会話の取り込み"]
    if ing:
        d = json.loads(ing["detail"] or "{}")
        lines.append("要約 %s件、登録 %s件、失敗 %s件%s" % (d.get("summarized", 0), d.get("memories", 0), d.get("errors", 0),
                                                 "（止まった理由：%s）" % d["blocked"] if d.get("blocked") else ""))
    else:
        lines.append("記録なし")
    left = _count(conn, "SELECT count(*) FROM ingest_sources WHERE status='extracted'")
    lines.append("共有メモリ %d件、未処理の会話 %d件" % (_count(conn, "SELECT count(*) FROM memory WHERE superseded_by IS NULL"), left))

    pend = _count(conn, "SELECT count(*) FROM receipts WHERE status IN ('suggested','new','error')")
    miss = _count(conn, "SELECT count(*) FROM statements WHERE status='unmatched' AND amount < 0")
    lines += ["", "## レシート・明細", "レシートの確認待ち %d件（`bin/fcmacc receipt list --status suggested`）" % pend,
              "レシートが見つからない出金 %d件（`bin/fcmacc statement list --missing`）" % miss]

    mails = conn.execute("SELECT priority, category, draft, sender, subject, summary FROM mail_items WHERE status='open' "
                         "AND category IN ('要返信','要対応','請求・支払') ORDER BY CASE priority WHEN '高' THEN 0 "
                         "WHEN '中' THEN 1 ELSE 2 END, id DESC LIMIT 10").fetchall()
    from . import sitekb
    kind = {"changed": "更新", "added": "新規", "removed": "削除"}
    changes = sitekb.recent_changes(conn, since=now - 86400)[-10:]
    lines += ["", "## 公式サイトの更新（直近24時間）"]
    lines += ["- [%s] %s（%s）" % (kind.get(c["change"], c["change"]), c["title"] or c["url"], c["url"])
              for c in reversed(changes)] or ["なし"]
    lines += ["", "## メール（対応が要るもの）"]
    lines += ["- [%s/%s]%s %s「%s」— %s" % (m["priority"], m["category"], "（下書きあり）" if m["draft"] else "",
                                           m["sender"], m["subject"], m["summary"]) for m in mails] or ["なし"]

    ok, msg = audit.verify(conn)
    lines += ["", "## 監査ログ", ("正常" if ok else "**異常**") + "（%s）" % msg]
    if audit.mirror_applies():                                  # #40: against the copy committed to git
        mok, mmsg = audit.verify_mirror(conn)
        lines.append({True: "git の写しと一致", False: "**git の写しと不一致**", None: "git の写しとの照合なし"}[mok]
                     + "（%s）" % mmsg)
    mf = audit.mirror_failures(conn)
    if mf["count"]:
        lines.append("写しへの書き込みに失敗した事象：累計 %d 件（最後 %s）。その事象は git の照合の対象外" % (
            mf["count"], time.strftime("%m/%d %H:%M", time.localtime(mf["last"]))))
    lines.append("")
    text = "\n".join(lines)
    short = "完了%d・レビュー待ち%d・失敗%d・承認待ち%d・レシート確認待ち%d" % (len(done), len(waiting), len(failed), len(appr), pend)
    return text, short


def write_and_notify(conn, notifier=watch.notify_macos, now=None, actor="scheduler"):
    text, short = daily(conn, now=now)
    out = paths.DATA_DIR / "reports"
    out.mkdir(parents=True, exist_ok=True)
    path = out / ("%s.md" % time.strftime("%Y-%m-%d", time.localtime(now or time.time())))
    path.write_text(text, encoding="utf-8")
    notifier("FCM AI 朝の報告", short)
    audit.log(conn, actor, "report.daily", "morning report: %s" % short, mirror=False)
    return path, short
