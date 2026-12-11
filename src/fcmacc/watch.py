"""Scheduled quota watch: collect usage, then notify the owner on macOS.

Runs hourly from launchd (see schedule.py). To avoid notification fatigue
it notifies only when a new warning/critical alert appears, and repeats an
unchanged critical alert at most every `remind_hours`. Routine snapshots
stay in the database only; the git-tracked event mirror records just the
runs that notified.
"""

import json
import re
import subprocess
import time

from . import audit, disk, usage

STATE_KEY = "watch_state"
NOTIFY_LEVELS = ("critical", "warn")
REMIND_HOURS = 12


def alert_key(level, message):
    """Identity of an alert, ignoring the numbers that drift between runs."""
    return level + ":" + re.sub(r"\d+(?:\.\d+)?", "#", message)


def decide(alerts, state, now, remind_hours=REMIND_HOURS):
    """Return (should_notify, new_state). Pure function, unit-tested."""
    keys = sorted({alert_key(l, m) for l, m in alerts if l in NOTIFY_LEVELS})
    if not keys:
        return False, {"keys": [], "ts": state.get("ts", 0)}
    seen = set(state.get("keys", []))
    new = [k for k in keys if k not in seen]
    stale = now - state.get("ts", 0) >= remind_hours * 3600
    has_critical = any(k.startswith("critical:") for k in keys)
    if new or (stale and has_critical):
        return True, {"keys": keys, "ts": now}
    return False, {"keys": keys, "ts": state.get("ts", 0)}


def notify_macos(title, message):
    """Show a macOS notification. Text is passed as argv, never spliced into the script."""
    script = ["-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
              "-e", "end run"]
    subprocess.run(["/usr/bin/osascript"] + script + [title, message[:400]],
                   capture_output=True, timeout=30)


def _load_state(conn):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (STATE_KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save_state(conn, state):
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (STATE_KEY, json.dumps(state)))


def run(conn, notifier=notify_macos, now=None, actor="scheduler"):
    now = time.time() if now is None else now
    rl, _cl, alerts = usage.collect(conn, actor=actor, mirror=False)
    try:
        alerts = list(alerts) + disk.alerts(disk.load_config())
    except (OSError, ValueError, KeyError):
        pass
    should, state = decide(alerts, _load_state(conn), now)
    _save_state(conn, state)
    if should:
        shown = [m for l, m in alerts if l in NOTIFY_LEVELS]
        notifier("FCM AI Command Center", " / ".join(shown))
        audit.log(conn, actor, "usage.notified", "owner notified: %d alert(s)" % len(shown),
                  detail={"alerts": shown})
    return should, alerts
