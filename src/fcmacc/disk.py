"""Disk space: watch, survey, and an approval-gated backup clean-up (docs/13-disk.md).

The machine runs out of space faster than anything else breaks it, so free
space is checked hourly with the quota watch and shown in the morning report.

Clean-up is L2 (destructive change to an existing environment): this module
only *proposes*. `plan_backups` keeps a retention set of the FCM dev
environment's pre-change snapshots and lists the rest; `request` files an
approval; `apply` moves the listed folders to the macOS Trash only after a
human approved that exact list (its digest). Nothing is deleted permanently:
space comes back when the owner empties the Trash.
"""

import datetime
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import audit, paths

CONFIG = paths.ROOT / "config" / "disk.json"
GB = 1024 ** 3


def load_config():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    cfg["backups_dir"] = os.path.expanduser(cfg["backups_dir"])
    return cfg


def free_bytes(path="/"):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def alerts(cfg, free=None):
    free = free_bytes() if free is None else free
    gb = free / GB
    if gb < cfg["critical_gb"]:
        return [("critical", "ディスクの空きが %.0fGB しかありません（バックアップ・取り込みが止まるおそれ）。"
                             "`bin/fcmacc disk plan` の整理案を確認してください" % gb)]
    if gb < cfg["warn_gb"]:
        return [("warn", "ディスクの空きが %.0fGB です。`bin/fcmacc disk plan` で整理案を確認できます" % gb)]
    return []


def du_kb(path, timeout=900):
    """Size in KiB via du (fast, read-only). None if unreadable."""
    try:
        out = subprocess.run(["/usr/bin/du", "-sk", path], capture_output=True, text=True, timeout=timeout).stdout
        return int(out.split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def snapshot_time(name, mtime, now):
    """Creation time of a snapshot: an epoch in its name (ms or s) if plausible, else the folder mtime."""
    for pat, div in ((r"(?<!\d)(1\d{12})(?!\d)", 1000.0), (r"(?<!\d)(1\d{9})(?!\d)", 1.0)):
        m = re.search(pat, name)
        if m:
            t = int(m.group(1)) / div
            if 1.6e9 < t <= now + 86400:
                return t
    return mtime


def plan_backups(entries, now, keep_days=7, daily_days=30, keep_latest=10):
    """entries: [(name, created_ts, kb)]. Returns (keep, remove), each a list of entries.

    Keeps: the newest `keep_latest`; everything from the last `keep_days`; the newest per day
    up to `daily_days`; the newest per ISO week before that. Pure function, unit-tested.
    """
    es = sorted(entries, key=lambda e: e[1], reverse=True)
    keep, seen_day, seen_week = set(), set(), set()
    for i, (name, ts, _kb) in enumerate(es):
        age = (now - ts) / 86400.0
        d = datetime.date.fromtimestamp(ts)
        if i < keep_latest or age <= keep_days:
            keep.add(name)
        elif age <= daily_days:
            if d not in seen_day:
                keep.add(name)
        elif tuple(d.isocalendar()[:2]) not in seen_week:
            keep.add(name)
        seen_day.add(d)
        seen_week.add(tuple(d.isocalendar()[:2]))
    return [e for e in es if e[0] in keep], [e for e in es if e[0] not in keep]


def scan_backups(cfg, now=None):
    now = time.time() if now is None else now
    root = cfg["backups_dir"]
    out = []
    for name in os.listdir(root):
        p = os.path.join(root, name)
        if os.path.islink(p) or not os.path.isdir(p):
            continue
        out.append((name, snapshot_time(name, os.stat(p).st_mtime, now), du_kb(p) or 0))
    return out


def digest(names):
    return hashlib.sha256("\n".join(sorted(names)).encode("utf-8")).hexdigest()[:16]


def survey(cfg):
    rows = []
    for item in cfg["survey"]:
        p = os.path.expanduser(item["path"])
        if os.path.exists(p):
            rows.append((item["label"], p.replace(str(Path.home()), "~"), du_kb(p), item["note"]))
    return rows


def plan(conn, cfg=None, now=None, actor="claude:disk", scan=None):
    """Write data/reports/disk-plan-<date>.{json,md}. Read-only on the disk."""
    cfg = cfg or load_config()
    now = time.time() if now is None else now
    entries = (scan or scan_backups)(cfg, now)
    keep, remove = plan_backups(entries, now, cfg["keep_days"], cfg["daily_days"], cfg["keep_latest"])
    kb = lambda es: sum(e[2] for e in es)
    out = paths.DATA_DIR / "reports"
    out.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    data = {"created_at": now, "backups_dir": cfg["backups_dir"], "digest": digest([e[0] for e in remove]),
            "rule": {k: cfg[k] for k in ("keep_days", "daily_days", "keep_latest")},
            "keep": [e[0] for e in keep], "remove": [[e[0], e[2]] for e in remove]}
    jpath = out / ("disk-plan-%s.json" % day)
    jpath.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(jpath, 0o600)
    free = free_bytes()
    lines = ["# ディスク整理案 %s" % day, "",
             "空き %.1fGB。提案だけで、まだ何も動かしていません。" % (free / GB), "",
             "## FCM開発環境の変更前スナップショット（%s）" % cfg["backups_dir"].replace(str(Path.home()), "~"),
             "- 全体 %d件・%.1fGB" % (len(entries), kb(entries) / 1048576.0),
             "- 残す %d件・%.1fGB（直近%d日はすべて、%d日までは1日1件、それより前は1週1件、最新%d件）" % (
                 len(keep), kb(keep) / 1048576.0, cfg["keep_days"], cfg["daily_days"], cfg["keep_latest"]),
             "- **ゴミ箱へ移す候補 %d件・%.1fGB**（ゴミ箱を空にすると空きが増えます）" % (len(remove), kb(remove) / 1048576.0),
             "- 一覧の照合用ID：`%s`（`%s`）" % (data["digest"], jpath.name), "",
             "スナップショットには秘密情報のファイルも含まれます。中身はAIに読ませていません（容量と名前だけ）。",
             "", "## そのほかの大きな場所（参考。自動では触りません）"]
    for label, p, k, note in survey(cfg):
        lines.append("- %s `%s` %s — %s" % (label, p, "%.1fGB" % (k / 1048576.0) if k else "?", note))
    lines += ["", "## 進め方",
              "1. 内容を確認する（FCM開発の担当AIにも、これらの古いスナップショットを参照する処理がないか確認するのが安全）",
              "2. `bin/fcmacc disk request` で承認依頼を作る",
              "3. オーナーが `bin/fcmacc --actor human:<名前> approval approve <番号>` で承認する",
              "4. `bin/fcmacc disk apply <承認番号>` でゴミ箱へ移す（元に戻せる）。空きを増やすには、確認後にオーナーがゴミ箱を空にする"]
    mpath = out / ("disk-plan-%s.md" % day)
    mpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    audit.log(conn, actor, "disk.plan", "backup clean-up plan: remove %d (%.1fGB), keep %d; free %.1fGB" % (
        len(remove), kb(remove) / 1048576.0, len(keep), free / GB), mirror=False)
    return mpath, jpath, data


def latest_plan():
    files = sorted((paths.DATA_DIR / "reports").glob("disk-plan-*.json"))
    if not files:
        raise FileNotFoundError("no plan: run `bin/fcmacc disk plan` first")
    return files[-1], json.loads(files[-1].read_text(encoding="utf-8"))


def request(conn, actor="claude:disk"):
    path, data = latest_plan()
    gb = sum(k for _n, k in data["remove"]) / 1048576.0
    action = "disk.trash-backups plan=%s digest=%s" % (path.name, data["digest"])
    row = conn.execute("SELECT id FROM approvals WHERE action=? AND status='pending'", (action,)).fetchone()
    if row:
        return row["id"]
    reason = ("FCM開発環境の変更前スナップショット %d件（%.1fGB）をゴミ箱へ移す。残すのは %d件。"
              "詳細は data/reports/%s" % (len(data["remove"]), gb, len(data["keep"]), path.name.replace(".json", ".md")))
    cur = conn.execute("INSERT INTO approvals(task_id, action, reason, requested_by, created_at) VALUES (NULL,?,?,?,?)",
                       (action, reason, actor, time.time()))
    audit.log(conn, actor, "approval.requested", "approval #%d: %s" % (cur.lastrowid, action), detail={"reason": reason})
    return cur.lastrowid


def apply(conn, approval_id, actor="claude:disk", trash_root=None):
    """Move the approved list to the Trash. Refuses unless a human approved this exact list."""
    a = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if not a or a["status"] != "approved" or not str(a["decided_by"] or "").startswith("human:"):
        raise PermissionError("approval #%s is not approved by a human" % approval_id)
    m = re.fullmatch(r"disk\.trash-backups plan=(\S+) digest=(\w+)", a["action"])
    if not m:
        raise PermissionError("approval #%s is not a backup clean-up" % approval_id)
    path = paths.DATA_DIR / "reports" / m.group(1)
    data = json.loads(path.read_text(encoding="utf-8"))
    names = [n for n, _k in data["remove"]]
    if digest(names) != m.group(2) or data["digest"] != m.group(2):
        raise PermissionError("the plan changed after approval; make a new plan and approval")
    root = os.path.realpath(data["backups_dir"])
    trash = trash_root or os.path.expanduser("~/.Trash")
    dest = os.path.join(trash, "fcmacc-backups-%s" % time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(dest)
    moved, skipped = 0, []
    keep = set(data["keep"])
    for n in names:
        src = os.path.join(root, n)
        if n in keep or "/" in n or n.startswith(".") or not os.path.isdir(src) or os.path.islink(src) \
                or os.path.dirname(os.path.realpath(src)) != root:
            skipped.append(n)
            continue
        os.rename(src, os.path.join(dest, n))
        moved += 1
    audit.log(conn, actor, "disk.trashed", "approval #%d: moved %d snapshot(s) to %s, skipped %d" % (
        approval_id, moved, dest.replace(str(Path.home()), "~"), len(skipped)), detail={"skipped": skipped[:50]})
    return {"moved": moved, "skipped": len(skipped), "trash": dest}
