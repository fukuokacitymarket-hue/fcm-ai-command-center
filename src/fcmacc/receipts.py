"""Receipt capture (phase 3, docs/09-receipts.md).

inbox image/PDF -> on-device OCR (Apple Vision, tools/ocr.swift) -> mask card /
member numbers -> small model suggests date, vendor, amount, tax, account ->
a human confirms or corrects -> monthly CSV for the accounting software.

- Images and raw OCR stay on this Mac; only masked text is sent (Claude subscription).
- Confirmed vendor -> account choices become rules that skip the AI next time.
- Tax decisions stay with a human (and the tax accountant). This is a capture aid,
  not an electronic-bookkeeping-law compliant archive.
"""

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import adapters, audit, paths
from .redact import redact

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".pdf", ".webp"}
OCR_SRC = paths.ROOT / "tools" / "ocr.swift"

# member / point / card numbers on receipts: keep the label, drop the digits
_MEMBER = re.compile(r"((?:会員|カード|ポイント|お客様)[^\n:：]{0,8}(?:番号|No\.?|ID)\s*[:：]?\s*)([0-9*＊\- ]{6,})", re.I)


def load_config():
    with open(paths.CONFIG_DIR / "receipts.json", encoding="utf-8") as f:
        return json.load(f)


def save_rules(rules):
    p = paths.CONFIG_DIR / "receipts.json"
    cfg = json.loads(p.read_text(encoding="utf-8"))
    cfg["rules"] = dict(sorted(rules.items()))
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _dir(cfg, key):
    d = Path(os.path.expanduser(cfg[key]))
    d = d if d.is_absolute() else paths.ROOT / d
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def mask(text):
    return redact(_MEMBER.sub(lambda m: m.group(1) + "<REDACTED>", text or ""))


# ------------------------------------------------------------------ OCR

def ocr_binary():
    out = paths.DATA_DIR / "bin" / "fcmacc-ocr"
    if out.exists() and out.stat().st_mtime >= OCR_SRC.stat().st_mtime:
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(["swiftc", "-O", "-o", str(out), str(OCR_SRC)], capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("cannot build OCR tool: %s" % p.stderr[-300:])
    return out


def ocr(path):
    p = subprocess.run([str(ocr_binary()), str(path)], capture_output=True, text=True, timeout=300)
    try:
        d = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError("OCR failed: %s" % p.stderr[-300:])
    if d.get("error"):
        raise RuntimeError("OCR failed: %s" % d["error"])
    return "\n".join(d.get("lines") or [])


# ------------------------------------------------------------------ AI suggestion

PROMPT = """日本のレシート・領収書をOCRした文字列から、経費の記帳に必要な項目を取り出してください。
OCRの誤りは文脈で補ってよいが、読み取れない項目は空にする（推測で埋めない）。
適格請求書の登録番号は「T＋13桁」。OCRで先頭のTが落ちて「登録番号 13桁の数字」になっていればTを補う。

勘定科目は次から1つ選ぶ：{accounts}

出力は次のJSONだけ：
{{"date": "YYYY-MM-DD", "vendor": "店名・取引先", "total": 税込合計の整数, "tax": 消費税額の整数またはnull,
 "tax_rate": "10%" / "8%" / "10%・8%混在" / "", "payment": "現金" / "クレジット" / "電子マネー" / "QR決済" / "不明",
 "invoice_no": "T+13桁（あれば）", "account": "勘定科目", "memo": "品目の要約（20字以内）",
 "confidence": "high" / "medium" / "low"}}

## OCR結果
{text}
"""


def parse_suggestion(text, accounts):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None

    def yen(v):
        if v in (None, ""):
            return None
        try:
            return int(round(float(str(v).replace(",", "").replace("¥", "").replace("円", ""))))
        except ValueError:
            return None
    date = str(d.get("date") or "")
    out = {
        "date": date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) else "",
        "vendor": str(d.get("vendor") or "")[:80],
        "total": yen(d.get("total")),
        "tax": yen(d.get("tax")),
        "tax_rate": str(d.get("tax_rate") or "")[:12],
        "payment": str(d.get("payment") or "")[:12],
        "invoice_no": str(d.get("invoice_no") or "")[:20],
        "account": d.get("account") if d.get("account") in accounts else "",
        "memo": str(d.get("memo") or "")[:40],
        "confidence": d.get("confidence") if d.get("confidence") in ("high", "medium", "low") else "low",
    }
    if out["total"] is None or not out["date"]:
        out["confidence"] = "low"
    return out


def rule_account(cfg, vendor):
    for key, account in (cfg.get("rules") or {}).items():
        if key and key in (vendor or ""):
            return account
    return ""


def suggest(conn, text, cfg, actor="claude:receipts"):
    prompt = PROMPT.format(accounts="、".join(cfg["accounts"]), text=text[:6000])
    res = adapters.run(conn, "claude", prompt, model=cfg["model"], effort=cfg["effort"], live=True, actor=actor,
                       cwd=tempfile.gettempdir(), timeout=600,
                       extra_args=["--tools", "", "--strict-mcp-config", "--no-session-persistence"])
    if res["returncode"] != 0:
        return None
    try:
        body = json.loads(res["stdout"]).get("result", "")
    except (ValueError, AttributeError):
        body = res.get("stdout", "")
    return parse_suggestion(body, cfg["accounts"])


# ------------------------------------------------------------------ pipeline

def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def scan(conn, cfg=None, ocr_fn=None, suggest_fn=None, actor="claude:receipts", limit=50):
    """Process new files in the inbox. Returns counts."""
    cfg = cfg or load_config()
    ocr_fn = ocr_fn or ocr
    suggest_fn = suggest_fn or suggest
    inbox, archive = _dir(cfg, "inbox"), _dir(cfg, "archive")
    out = {"new": 0, "suggested": 0, "by_rule": 0, "duplicate": 0, "error": 0}
    files = sorted(p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT)[:limit]
    for f in files:
        sha = _sha(f)
        if conn.execute("SELECT 1 FROM receipts WHERE sha256=?", (sha,)).fetchone():
            dest = archive / "duplicates"
            dest.mkdir(exist_ok=True)
            shutil.move(str(f), str(dest / f.name))
            out["duplicate"] += 1
            continue
        month = time.strftime("%Y-%m")
        dest = archive / month
        dest.mkdir(exist_ok=True)
        target = dest / ("%s-%s" % (sha[:10], f.name))
        shutil.move(str(f), str(target))
        os.chmod(target, 0o600)
        now = time.time()
        rid = conn.execute("INSERT INTO receipts(sha256, file, created_at, updated_at) VALUES (?,?,?,?)",
                           (sha, str(target), now, now)).lastrowid
        out["new"] += 1
        try:
            text = mask(ocr_fn(target))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            conn.execute("UPDATE receipts SET status='error', note=?, updated_at=? WHERE id=?", (str(e)[:300], now, rid))
            out["error"] += 1
            continue
        conn.execute("UPDATE receipts SET ocr_text=?, updated_at=? WHERE id=?", (text, time.time(), rid))
        s = suggest_fn(conn, text, cfg, actor=actor)
        if s is None:
            conn.execute("UPDATE receipts SET note='AI suggestion failed; retry with receipt suggest' WHERE id=?", (rid,))
            out["error"] += 1
            continue
        by_rule = rule_account(cfg, s["vendor"])
        if by_rule:
            s["account"] = by_rule
            out["by_rule"] += 1
        conn.execute("UPDATE receipts SET status='suggested', date=?, vendor=?, total=?, tax=?, tax_rate=?, payment=?, "
                     "account=?, invoice_no=?, memo=?, confidence=?, suggested_by=?, updated_at=? WHERE id=?",
                     (s["date"], s["vendor"], s["total"], s["tax"], s["tax_rate"], s["payment"], s["account"],
                      s["invoice_no"], s["memo"], s["confidence"], "rule+" + actor if by_rule else actor,
                      time.time(), rid))
        out["suggested"] += 1
    if files:
        audit.log(conn, actor, "receipts.scan", "receipts: %d new, %d suggested, %d errors"
                  % (out["new"], out["suggested"], out["error"]), detail=out)
    return out


EDITABLE = ("date", "vendor", "total", "tax", "tax_rate", "payment", "account", "invoice_no", "memo")


def confirm(conn, rid, human, learn=True, **changes):
    """A human confirms (optionally correcting) a suggested entry. Learns vendor -> account."""
    if not human.startswith("human:"):
        raise PermissionError("only a human (actor 'human:<name>') may confirm entries")
    r = conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
    if r is None or r["status"] not in ("suggested", "new", "error"):
        raise ValueError("receipt #%s cannot be confirmed (status %s)" % (rid, r["status"] if r else "missing"))
    cfg = load_config()
    vals = {k: v for k, v in changes.items() if k in EDITABLE and v is not None}
    if "account" in vals and vals["account"] not in cfg["accounts"]:
        raise ValueError("unknown account %s" % vals["account"])
    merged = dict(r)
    merged.update(vals)
    if not merged["date"] or merged["total"] is None or not merged["account"]:
        raise ValueError("date, total and account are required to confirm")
    sets = ", ".join("%s=?" % k for k in vals)
    conn.execute("UPDATE receipts SET %sstatus='confirmed', confirmed_by=?, updated_at=? WHERE id=?"
                 % (sets + ", " if sets else ""), list(vals.values()) + [human, time.time(), rid])
    if learn and merged["vendor"]:
        rules = dict(cfg.get("rules") or {})
        if rules.get(merged["vendor"]) != merged["account"]:
            rules[merged["vendor"]] = merged["account"]
            save_rules(rules)
    audit.log(conn, human, "receipts.confirm", "receipt #%d confirmed: %s %s %s" %
              (rid, merged["date"], merged["account"], merged["total"]), detail={"changed": sorted(vals)})


def reject(conn, rid, human, reason=""):
    if not human.startswith("human:"):
        raise PermissionError("only a human may reject entries")
    conn.execute("UPDATE receipts SET status='rejected', note=?, confirmed_by=?, updated_at=? WHERE id=?",
                 (reason[:300], human, time.time(), rid))
    audit.log(conn, human, "receipts.reject", "receipt #%d rejected" % rid)


def export_month(conn, month, cfg=None):
    """CSV of confirmed entries for one month (YYYY-MM), generic columns most accounting software can map."""
    cfg = cfg or load_config()
    rows = conn.execute("SELECT * FROM receipts WHERE status='confirmed' AND date LIKE ? ORDER BY date, id",
                        (month + "-%",)).fetchall()
    out = _dir(cfg, "export_dir") / ("receipts-%s.csv" % month)
    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["日付", "取引先", "勘定科目", "税込金額", "消費税額", "税率", "支払方法", "登録番号", "摘要", "管理番号"])
        for r in rows:
            w.writerow([r["date"], r["vendor"], r["account"], r["total"], r["tax"] if r["tax"] is not None else "",
                        r["tax_rate"], r["payment"], r["invoice_no"], r["memo"], "R%d" % r["id"]])
    os.chmod(out, 0o600)
    return out, len(rows)
