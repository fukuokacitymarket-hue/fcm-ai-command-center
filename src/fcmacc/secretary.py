"""Morning / evening secretary brief (phase 3, docs/11-secretary.md).

Turns the facts this system already holds (morning report, open mail with
deadlines, approvals, pending receipts) into a short prioritised brief for the
owner. The model gets only that text: no tools, no MCP, no saved session.
If the model is unavailable the plain report is used, so the owner always
gets something.
"""

import datetime
import json
import tempfile
import time

from . import adapters, audit, breaker, paths, report, schedule, watch

PROMPT = """あなたはFCM（福岡のフリーマーケット等のイベント運営）のオーナーの秘書です。下の材料だけを使って、{kind}の要約を日本語で書いてください。材料にないことは書かない。推測で予定を作らない。

## 形式（全体で15行以内、見出しは付けない）
{format}

## 材料（{today}）
{context}
"""

MORNING = """1行目：今日いちばん大事なこと（1文）
「今日やること」：最大3つ。期限・優先度・取引先への影響が大きい順。各1行で、何をすればよいかまで書く
「7日以内の期限・予定」：日付順に最大5つ
「判断待ち」：オーナーにしか決められないこと（承認待ち、レビュー合格ブランチの取り込み、確認待ちのレシートなど）
「AIが進めていること」：1〜2行"""

EVENING = """1行目：今日の締めの一言（1文）
「まだ残っていること」：最大3つ（高優先度の未対応メール、期限が近いもの）
「明日の朝いちばんにやること」：1つ
「今夜AIがやること」：材料の「今夜のAIの作業予定」から、タスクを番号つきで最大3行と時刻（利用枠で止まるものはそう書く）"""


def upcoming(conn, today, days=7):
    end = (today + datetime.timedelta(days=days)).isoformat()
    return conn.execute("SELECT due, priority, category, sender, subject, summary FROM mail_items "
                        "WHERE status='open' AND due <> '' AND due BETWEEN ? AND ? ORDER BY due, id",
                        (today.isoformat(), end)).fetchall()


PLAN_LIMIT = 5
NIGHT_JOBS = (("worker", "無人作業"), ("ingest", "夜間取り込み"), ("backup", "バックアップ"))


def _times(job):
    """'00:30・04:00' from the launchd calendar of a job in schedule.JOBS."""
    cal = (schedule.JOBS.get(job) or {}).get("StartCalendarInterval") or []
    cal = [cal] if isinstance(cal, dict) else cal
    return "・".join("%02d:%02d" % (c.get("Hour", 0), c.get("Minute", 0)) for c in cal) or "随時"


def tonight_plan(conn, now=None):
    """Tonight's AI work, from the task table, the quota breakers and the launchd schedule (facts only)."""
    now = time.time() if now is None else now
    status = {"queued": "実装待ち", "review": "レビュー待ち"}
    rows = conn.execute("SELECT id, title, status, reviewer FROM tasks WHERE status IN ('queued','review') "
                        "ORDER BY priority DESC, id LIMIT ?", (PLAN_LIMIT,)).fetchall()
    blocked = [a for a in ("claude", "codex") if breaker.is_open(conn, a, now)]
    lines = ["## 今夜のAIの作業予定"]
    lines += ["- #%d %s（%s%s）" % (r["id"], r["title"], status[r["status"]],
                                  "・%sの枠切れで保留" % r["reviewer"] if r["status"] == "review" and r["reviewer"] in blocked
                                  else "") for r in rows] or ["なし"]
    if blocked:
        lines.append("- 利用枠で停止中：%s" % "、".join(blocked))
    times = [(name, _times(job)) for job, name in NIGHT_JOBS if job in schedule.JOBS]  # a renamed job is left out
    if times:
        lines.append("- 時刻：" + "、".join("%s %s" % (name, t) for name, t in times))
    return "\n".join(lines)


def build_context(conn, now=None):
    now = time.time() if now is None else now
    today = datetime.date.fromtimestamp(now)
    text, _short = report.daily(conn, now=now)
    lines = [text, "", "## 期限・予定（メールから抽出、7日以内）"]
    up = upcoming(conn, today)
    lines += ["- %s [%s/%s] %s「%s」— %s" % (r["due"], r["priority"], r["category"], r["sender"], r["subject"],
                                             r["summary"]) for r in up] or ["なし"]
    lines += ["", tonight_plan(conn, now)]
    return "\n".join(lines)


def brief(conn, kind="morning", now=None, live=True, run_fn=None, actor="claude:secretary"):
    """Return (text, used_ai)."""
    now = time.time() if now is None else now
    ctx = build_context(conn, now)
    today = datetime.date.fromtimestamp(now).isoformat()
    prompt = PROMPT.format(kind="朝" if kind == "morning" else "夕方", today=today, context=ctx[:20000],
                           format=MORNING if kind == "morning" else EVENING)
    run_fn = run_fn or adapters.run
    res = run_fn(conn, "claude", prompt, model="sonnet", effort="low", live=live, actor=actor,
                 cwd=tempfile.gettempdir(), timeout=600,
                 extra_args=["--tools", "", "--strict-mcp-config", "--no-session-persistence"])
    if live and res.get("returncode") == 0:
        try:
            text = json.loads(res["stdout"]).get("result", "").strip()
        except (ValueError, AttributeError):
            text = ""
        if text:
            return text, True
    return ctx, False


def write_and_notify(conn, kind="morning", notifier=watch.notify_macos, now=None, run_fn=None, actor="scheduler"):
    now = time.time() if now is None else now
    text, used_ai = brief(conn, kind, now=now, run_fn=run_fn)
    out = paths.DATA_DIR / "reports"
    out.mkdir(parents=True, exist_ok=True)
    path = out / ("brief-%s-%s.md" % (time.strftime("%Y-%m-%d", time.localtime(now)), kind))
    path.write_text(text + "\n", encoding="utf-8")
    first = next((l for l in text.splitlines() if l.strip() and not l.startswith("#")), "")
    notifier("FCM 秘書（%s）" % ("朝" if kind == "morning" else "夕方"), first[:200])
    audit.log(conn, actor, "secretary.brief", "%s brief written (%s)" % (kind, "ai" if used_ai else "plain report"),
              mirror=False)
    return path, used_ai
