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

from . import adapters, audit, breaker, paths, report, watch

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
「今夜AIがやること」：材料の「今夜の予定」から、実装・レビュー・取り込みするタスクを番号つきで最大3行（利用枠で止まるものはそう書く）"""


def upcoming(conn, today, days=7):
    end = (today + datetime.timedelta(days=days)).isoformat()
    return conn.execute("SELECT due, priority, category, sender, subject, summary FROM mail_items "
                        "WHERE status='open' AND due <> '' AND due BETWEEN ? AND ? ORDER BY due, id",
                        (today.isoformat(), end)).fetchall()


NIGHT_RUNS = ("00:30", "04:00")   # launchd worker runs (docs/08)


def tonight_plan(conn, now=None):
    """What the unattended worker will do tonight, from the task table and the quota breakers (facts only)."""
    now = time.time() if now is None else now
    try:
        per_run = int(json.loads((paths.ROOT / "config" / "worker.json").read_text(encoding="utf-8"))
                      .get("max_tasks_per_run", 3))
    except (OSError, ValueError):
        per_run = 3
    lines = ["## 今夜の予定（無人ワーカー %s、各回最大%d件）" % ("・".join(NIGHT_RUNS), per_run)]
    blocked = [a for a in ("claude", "codex") if breaker.is_open(conn, a, now)]
    queued = conn.execute("SELECT id, title, priority FROM tasks WHERE status='queued' AND risk IN ('L0','L1') "
                          "ORDER BY priority DESC, id LIMIT ?", (per_run * len(NIGHT_RUNS),)).fetchall()
    review = conn.execute("SELECT id, title, reviewer FROM tasks WHERE status='review' ORDER BY id").fetchall()
    merge = conn.execute("SELECT id, title FROM tasks WHERE status='done' AND merged_at IS NULL "
                         "AND reviewer IS NOT NULL ORDER BY id").fetchall()
    lines += ["- 実装：#%d %s（優先度%d）" % (r["id"], r["title"], r["priority"]) for r in queued]
    lines += ["- レビュー：#%d %s（%s%s）" % (r["id"], r["title"], r["reviewer"],
                                         "・枠切れで保留" if r["reviewer"] in blocked else "") for r in review]
    lines += ["- 取り込み：#%d %s（テスト合格ならmainへ）" % (r["id"], r["title"]) for r in merge]
    if len(lines) == 1:
        lines.append("- 作業なし")
    if blocked:
        lines.append("- 利用枠で停止中：%s" % "、".join(blocked))
    lines.append("- 定時：取り込み 02:15、バックアップ 03:30")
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
