"""Usage / quota collectors. Strictly read-only against provider files.

- Codex: copies ~/.codex/state_5.sqlite(+wal) to a temp dir and aggregates
  threads.tokens_used; reads the newest rollout JSONL files for the latest
  rate_limits record (weekly used %, credits balance, plan type).
- Claude Code: aggregates message.usage from ~/.claude/projects/**/*.jsonl.

Never reads auth files. Never prints conversation content.
"""

import glob
import json
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from . import audit, paths


def _codex_state_copy():
    src = paths.CODEX_HOME / "state_5.sqlite"
    if not src.exists():
        cands = sorted(paths.CODEX_HOME.glob("state_*.sqlite"))
        if not cands:
            return None, None
        src = cands[-1]
    tmp = tempfile.mkdtemp(prefix="fcmacc-codex-")
    dst = Path(tmp) / src.name
    shutil.copy2(src, dst)
    wal = Path(str(src) + "-wal")
    if wal.exists():
        shutil.copy2(wal, Path(str(dst) + "-wal"))
    return dst, tmp


def codex_threads_summary(days=7):
    dst, tmp = _codex_state_copy()
    if not dst:
        return {"available": False}
    try:
        c = sqlite3.connect(str(dst))
        since = time.time() - days * 86400
        rows = c.execute(
            "SELECT coalesce(model,'?'), coalesce(reasoning_effort,'?'), count(*), sum(tokens_used) "
            "FROM threads WHERE updated_at >= ? GROUP BY 1,2 ORDER BY 4 DESC", (since,)).fetchall()
        big = c.execute(
            "SELECT substr(id,1,8), tokens_used, model, reasoning_effort, "
            "round((updated_at-created_at)/86400.0,1) FROM threads WHERE updated_at >= ? "
            "ORDER BY tokens_used DESC LIMIT 5", (since,)).fetchall()
        c.close()
        return {
            "available": True, "days": days,
            "by_model_effort": [{"model": m, "effort": e, "threads": n, "tokens": t or 0} for m, e, n, t in rows],
            "largest_threads": [{"id": i, "tokens": t, "model": m, "effort": e, "age_days": d} for i, t, m, e, d in big],
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _tail_lines(path, max_bytes=2_000_000):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        f.seek(max(0, size - max_bytes))
        return f.read().decode("utf-8", "ignore").splitlines()


def codex_latest_rate_limits(max_files=20):
    files = sorted(glob.glob(str(paths.CODEX_HOME / "sessions" / "*" / "*" / "*" / "*.jsonl")),
                   key=os.path.getmtime, reverse=True)[:max_files]
    best = None
    for f in files:
        for line in reversed(_tail_lines(f)):
            if '"token_count"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            rl = (rec.get("payload") or {}).get("rate_limits")
            if not rl or not rl.get("primary"):
                continue
            ts = rec.get("timestamp", "")
            if best is None or ts > best["timestamp"]:
                credits = rl.get("credits") or {}
                best = {
                    "timestamp": ts,
                    "plan_type": rl.get("plan_type") or "",
                    "used_percent": rl["primary"].get("used_percent"),
                    "window_minutes": rl["primary"].get("window_minutes"),
                    "resets_at": rl["primary"].get("resets_at"),
                    "credits_balance": float(credits.get("balance") or 0),
                    "has_credits": bool(credits.get("has_credits")),
                    "limit_reached": rl.get("rate_limit_reached_type"),
                }
            break
    return best


def claude_summary(days=7):
    since = time.time() - days * 86400
    agg = {}
    calls = 0
    for f in glob.glob(str(paths.CLAUDE_HOME / "projects" / "**" / "*.jsonl"), recursive=True):
        if os.path.getmtime(f) < since:
            continue
        with open(f, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                msg = rec.get("message") or {}
                u = msg.get("usage")
                if rec.get("type") != "assistant" or not u:
                    continue
                m = msg.get("model", "?")
                a = agg.setdefault(m, {"calls": 0, "input": 0, "cache_write": 0, "cache_read": 0, "output": 0})
                a["calls"] += 1
                a["input"] += u.get("input_tokens") or 0
                a["cache_write"] += u.get("cache_creation_input_tokens") or 0
                a["cache_read"] += u.get("cache_read_input_tokens") or 0
                a["output"] += u.get("output_tokens") or 0
                calls += 1
    for m, a in agg.items():
        ctx = a["input"] + a["cache_write"] + a["cache_read"]
        a["avg_context_tokens"] = int(ctx / a["calls"]) if a["calls"] else 0
    return {"days": days, "calls": calls, "by_model": agg}


def load_budget():
    p = paths.CONFIG_DIR / "budget.json"
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def evaluate(rl, budget, last_balance=None):
    """Return a list of (level, message) alerts from the latest Codex snapshot."""
    alerts = []
    if not rl:
        return [("info", "no Codex rate-limit record found")]
    t = budget["codex"]["weekly_thresholds_percent"]
    up = rl.get("used_percent") or 0
    if up >= t["stop_noncritical"]:
        alerts.append(("critical", "Codex weekly usage %.0f%% >= %d%%: stop non-critical Codex work" % (up, t["stop_noncritical"])))
    elif up >= t["downgrade"]:
        alerts.append(("warn", "Codex weekly usage %.0f%% >= %d%%: lower effort / route to other agents" % (up, t["downgrade"])))
    elif up >= t["warn"]:
        alerts.append(("notice", "Codex weekly usage %.0f%%" % up))
    # Holding a credit balance is fine (auto-reload is off since 2026-12-11).
    # What matters is spending it, or the balance growing (purchase/reload).
    bal = rl.get("credits_balance") or 0
    no_paid = budget["codex"].get("paid_credits_allowed") is False
    if no_paid and up >= 100 and bal > 0:
        alerts.append(("warn", "Codex weekly quota exhausted: further Codex use draws paid credits (balance %.2f) until reset" % bal))
    if last_balance is not None and bal < last_balance - 0.01:
        alerts.append(("critical", "Codex consumed paid credits %.2f -> %.2f. Policy: no paid credits without approval." % (last_balance, bal)))
    if last_balance is not None and bal > last_balance + 1:
        alerts.append(("critical", "Codex credits balance increased %.2f -> %.2f (purchase or auto-reload?)" % (last_balance, bal)))
    return alerts


def collect(conn, actor="usage-collector", mirror=True):
    rl = codex_latest_rate_limits()
    last = conn.execute("SELECT credits_balance FROM usage_snapshots WHERE provider='codex' "
                        "ORDER BY ts DESC LIMIT 1").fetchone()
    if rl:
        conn.execute(
            "INSERT INTO usage_snapshots(ts, provider, window, used_percent, resets_at, credits_balance, plan_type, detail) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), "codex", "%sm" % rl.get("window_minutes"), rl.get("used_percent"), rl.get("resets_at"),
             rl.get("credits_balance"), rl.get("plan_type"), json.dumps(rl)))
    cl = claude_summary(days=1)
    conn.execute("INSERT INTO usage_snapshots(ts, provider, window, detail) VALUES (?,?,?,?)",
                 (time.time(), "claude", "24h", json.dumps(cl)))
    alerts = evaluate(rl, load_budget(), last["credits_balance"] if last else None)
    audit.log(conn, actor, "usage.collect", "usage snapshot collected (%d alerts)" % len(alerts),
              detail={"codex": rl, "alerts": alerts}, mirror=mirror)
    return rl, cl, alerts
