"""Quota circuit breaker: stop sending work to an agent whose quota is spent.

State lives in the `meta` table (key `breaker:<agent>`), so every process
(worker, nightly ingest, MCP) sees the same view.

- Codex: read-only check of the latest rate-limit record. At or above the
  `stop_noncritical` threshold the breaker opens until the vendor's reset
  time. Past 100% Codex draws paid credits, which policy forbids (ADR-0003).
- Claude: there is no local quota telemetry, so the breaker trips when a run
  fails with a usage-limit or login error. Cooldown doubles on repeated trips
  (1h, 2h, 4h ... max 12h) and clears after a successful run.
"""

import json
import re
import time

from . import audit, usage

AGENTS = ("codex", "claude")
BASE_COOLDOWN = 3600
MAX_COOLDOWN = 12 * 3600

_QUOTA_RE = re.compile(r"usage limit|rate[ _-]?limit|limit reached|limit_reached|quota|too many requests|"
                       r"\b429\b|weekly limit|out of credits|insufficient credits", re.I)
_AUTH_RE = re.compile(r"not logged in|please run /login|\b401\b|unauthori[sz]ed|login required|"
                      r"set an auth method", re.I)


def _key(agent):
    return "breaker:" + agent


def get(conn, agent):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_key(agent),)).fetchone()
    return json.loads(row[0]) if row else {"open": False, "until": 0, "reason": "", "trips": 0}


def _save(conn, agent, st):
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (_key(agent), json.dumps(st, ensure_ascii=False)))


def is_open(conn, agent, now=None):
    now = time.time() if now is None else now
    st = get(conn, agent)
    return bool(st["open"]) and (not st["until"] or st["until"] > now)


_REASONS_JA = (
    (r"Codex weekly usage (\d+)% >= (\d+)% \(paid credits beyond 100%\)",
     "Codex の週の使用率 {0}%（停止の基準 {1}%。100% を超えると有料クレジットを使うため止める）"),
    (r"(\w+) failure during task #(\d+)", "タスク #{1} の実行中に失敗（{0}）"),
    (r"(\w+) failure during review of #(\d+)", "#{1} のレビュー中に失敗（{0}）"),
    (r"Claude CLI not logged in with a subscription", "Claude の CLI がサブスクリプションでログインしていない"),
)


def reason_ja(reason):
    """The recorded reason in Japanese, for reports (#29). The record itself stays as written: refresh()
    recognises the Codex quota trip by its English prefix. Unknown reasons are shown as they are."""
    import re
    for pattern, text in _REASONS_JA:
        m = re.fullmatch(pattern, reason or "")
        if m:
            return text.format(*m.groups())
    return reason or ""


def trip(conn, agent, reason, until=None, actor="breaker", now=None):
    now = time.time() if now is None else now
    st = get(conn, agent)
    trips = int(st.get("trips", 0)) + 1
    if until is None:
        until = now + min(BASE_COOLDOWN * 2 ** (trips - 1), MAX_COOLDOWN)
    was_open = st["open"] and st["until"] > now
    _save(conn, agent, {"open": True, "until": until, "reason": reason, "trips": trips})
    if not was_open or abs(st.get("until", 0) - until) > 60:
        audit.log(conn, actor, "breaker.open", "%s breaker open until %s: %s"
                  % (agent, time.strftime("%m-%d %H:%M", time.localtime(until)), reason))
    return until


def close(conn, agent, actor="breaker", reason="ok"):
    st = get(conn, agent)
    if st["open"] or st.get("trips"):
        _save(conn, agent, {"open": False, "until": 0, "reason": "", "trips": 0})
        if st["open"]:
            audit.log(conn, actor, "breaker.close", "%s breaker closed (%s)" % (agent, reason))


_QUOTA_CODES = {429, 402}
_AUTH_CODES = {401, 403}
_ERROR_EVENTS = {"error", "turn.failed", "stream_error", "thread.error"}


def _codes_and_messages(obj, codes, msgs):
    """Collect HTTP-like status codes and message strings from an error object."""
    if isinstance(obj, dict):
        for k in ("status", "code", "status_code", "api_error_status", "http_status"):
            v = obj.get(k)
            if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
                codes.append(int(v))
        for k in ("message", "type", "subtype", "error", "result", "detail"):
            v = obj.get(k)
            if isinstance(v, str):
                msgs.append(v)
            elif isinstance(v, dict):
                _codes_and_messages(v, codes, msgs)
    elif isinstance(obj, str):
        msgs.append(obj)


def _structured_errors(stdout):
    """(parsed, codes, messages) from a CLI's JSON output (#46).

    Only the parts that report an error are read: claude/local -p JSON with is_error, gemini's "error"
    object, codex --json error events. The agent's own answer (a result that is not an error, agent
    messages) is never matched, so a task whose output mentions "quota" or "401" is not a quota failure."""
    codes, msgs = [], []
    stdout = (stdout or "").strip()
    if not stdout:
        return False, codes, msgs
    try:
        docs = [json.loads(stdout)]
    except ValueError:
        docs = []
        for line in stdout.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    docs.append(json.loads(line))
                except ValueError:
                    pass
    docs = [d for d in docs if isinstance(d, dict)]
    if not docs:
        return False, codes, msgs
    for d in docs:
        if d.get("is_error"):                                  # claude / local: the result is the error text
            _codes_and_messages({k: d.get(k) for k in ("result", "subtype", "api_error_status")}, codes, msgs)
        if d.get("error") is not None:                         # gemini {"error": {...}}, codex turn.failed
            _codes_and_messages(d["error"] if isinstance(d["error"], dict) else {"message": d["error"]}, codes, msgs)
        if d.get("type") in _ERROR_EVENTS:                     # codex --json error events
            _codes_and_messages({k: d.get(k) for k in ("message", "code", "status")}, codes, msgs)
    return True, codes, msgs


def classify_result(res):
    """'quota', 'auth' or None for a failed run (#46): structured fields first, text matching last.

    When the output parses as the CLI's JSON, only its error fields and stderr are matched; the raw
    stdout tail is matched only when the output is not structured at all (the old behaviour)."""
    parsed, codes, msgs = _structured_errors(res.get("stdout"))
    if any(c in _AUTH_CODES for c in codes):
        return "auth"
    if any(c in _QUOTA_CODES for c in codes):
        return "quota"
    err = (res.get("stderr") or "")[-4000:]
    if parsed:
        return classify_failure("\n".join(msgs)[-4000:] + "\n" + err)
    return classify_failure((res.get("stdout") or "")[-4000:] + err)


def classify_failure(text):
    """'quota', 'auth' or None for a failed CLI run's output."""
    text = text or ""
    if _AUTH_RE.search(text):
        return "auth"
    if _QUOTA_RE.search(text):
        return "quota"
    return None


def codex_decision(rl, budget, now):
    """Pure: (open, until, reason) from a Codex rate-limit record."""
    if not rl:
        return False, 0, ""
    stop = budget["codex"]["weekly_thresholds_percent"]["stop_noncritical"]
    used = rl.get("used_percent") or 0
    resets = float(rl.get("resets_at") or 0)
    if resets and resets <= now:
        return False, 0, ""  # the window has reset since the record was written
    if used >= stop or rl.get("limit_reached"):
        return True, resets or now + BASE_COOLDOWN, "Codex weekly usage %.0f%% >= %d%% (paid credits beyond 100%%)" % (used, stop)
    return False, 0, ""


def refresh(conn, now=None, actor="breaker", rl=None):
    """Re-evaluate breakers from local telemetry. Returns {agent: state}."""
    now = time.time() if now is None else now
    rl = usage.codex_latest_rate_limits() if rl is None else rl
    opened, until, reason = codex_decision(rl, usage.load_budget(), now)
    if opened:
        trip(conn, "codex", reason, until=until, actor=actor, now=now)
    elif get(conn, "codex")["open"] and get(conn, "codex")["until"] <= now:
        close(conn, "codex", actor=actor, reason="reset time passed")
    elif get(conn, "codex")["open"] and rl and get(conn, "codex")["reason"].startswith("Codex weekly"):
        close(conn, "codex", actor=actor, reason="usage below threshold")
    for a in AGENTS:
        st = get(conn, a)
        if st["open"] and st["until"] and st["until"] <= now:
            close(conn, a, actor=actor, reason="cooldown over")
    return {a: get(conn, a) for a in AGENTS}


STALE_SECONDS = 6 * 3600


def _record_age(rl, now):
    """Seconds since the rate-limit record was written, or None when it carries no readable time."""
    ts = (rl or {}).get("timestamp") or ""
    try:
        from datetime import datetime
        return now - datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def codex_used(rl, now, unknown_as_full=False, budget=None):
    """Codex used percent for routing, or None when unknown and unknown_as_full is off (#37).

    - The window has reset since the record: 0 (a fresh window), not the old figure.
    - No record: unknown. With unknown_as_full (the unattended worker) Codex counts as full: past 100% it
      draws paid credits, which policy forbids, so not knowing is not a reason to send work to it.
    - A record older than STALE_SECONDS whose figure is at or above the warn threshold: counted as full too,
      because use since then (other sessions, other machines) is not visible.
    """
    if not rl or rl.get("used_percent") is None:
        return 100.0 if unknown_as_full else None
    resets = float(rl.get("resets_at") or 0)
    if resets and resets <= now:
        return 0.0
    used = float(rl["used_percent"])
    if unknown_as_full:
        budget = budget or usage.load_budget()
        warn = budget["codex"]["weekly_thresholds_percent"]["warn"]
        age = _record_age(rl, now)
        if (age is None or age > STALE_SECONDS) and used >= warn:     # no readable time: age unknown
            return 100.0
    return used


def quota_view(conn, now=None, rl=None, unknown_as_full=False):
    """Router input: used percent per agent, 100 when the breaker is open (any agent, gemini included)."""
    now = time.time() if now is None else now
    q = {}
    used = codex_used(rl, now, unknown_as_full)
    if used is not None:
        q["codex"] = used
    for (key,) in conn.execute("SELECT key FROM meta WHERE key LIKE 'breaker:%'"):
        a = key.split(":", 1)[1]
        if is_open(conn, a, now):
            q[a] = 100.0
    return q
