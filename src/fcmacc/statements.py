"""Bank / card statement CSV import and receipt matching (phase 3, docs/09-receipts.md).

The owner downloads CSV from the bank or card site by hand (no API, no
credentials here). Column layout differs per institution, so the header row is
detected from common Japanese column names. Everything stays on this Mac:
statement rows are never sent to an AI.

Matching: an outgoing row and a receipt with the same yen amount within a few
days (closest date wins). Unmatched outgoing rows are "receipt missing"
candidates for the morning report.
"""

import csv
import hashlib
import io
import re
import time
from datetime import date, timedelta

from . import audit

DATE_COLS = ("日付", "取引日", "利用日", "ご利用日", "お取引日", "年月日", "計算日")
DESC_COLS = ("摘要", "内容", "ご利用店名", "利用店名", "ご利用先", "利用先", "お取引内容", "取引内容", "店名", "備考")
OUT_COLS = ("出金", "お引出し", "お支払金額", "支払金額", "引出額", "出金金額")
CARD_COLS = ("ご利用金額", "利用金額", "請求金額", "金額")
IN_COLS = ("入金", "お預入れ", "預入額", "入金金額")
BAL_COLS = ("残高", "差引残高")


def _decode(raw):
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _find(header, names):
    for i, h in enumerate(header):
        h = h.strip().replace(" ", "").replace("　", "")
        if any(n in h for n in names):
            return i
    return None


def parse_date(s):
    s = (s or "").strip()
    m = re.match(r"(\d{4})[/\-.年](\d{1,2})[/\-.月](\d{1,2})", s) or re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s)
    if not m:
        return ""
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return ""


def yen(s):
    s = (s or "").strip().replace(",", "").replace("¥", "").replace("円", "").replace("\\", "")
    if s in ("", "-"):
        return None
    try:
        return int(round(float(s)))
    except ValueError:
        return None


def parse_csv(raw):
    """Rows as dicts {date, description, amount, balance}. Raises ValueError if no header is recognised."""
    rows = list(csv.reader(io.StringIO(_decode(raw))))
    for hi, header in enumerate(rows[:15]):
        d, desc = _find(header, DATE_COLS), _find(header, DESC_COLS)
        out, inn, card = _find(header, OUT_COLS), _find(header, IN_COLS), _find(header, CARD_COLS)
        if d is not None and (out is not None or inn is not None or card is not None):
            break
    else:
        raise ValueError("no recognisable header (need a date column and an amount column)")
    bal = _find(header, BAL_COLS)
    parsed = []
    for r in rows[hi + 1:]:
        if len(r) <= d:
            continue
        dt = parse_date(r[d])
        if not dt:
            continue
        get = (lambda i: r[i] if i is not None and i < len(r) else "")
        if out is not None or inn is not None:          # bank: separate out / in columns
            o, n = yen(get(out)), yen(get(inn))
            amount = (n or 0) - (o or 0)
        else:                                           # card: one positive amount = spending
            v = yen(get(card))
            amount = -(v or 0)
        if amount == 0:
            continue
        parsed.append({"date": dt, "description": get(desc).strip(), "amount": amount, "balance": yen(get(bal))})
    return parsed


def import_csv(conn, raw, account, source_file="", actor="human"):
    rows = parse_csv(raw)
    seen, added, dup = {}, 0, 0
    for r in rows:
        key = "%s|%s|%s|%d" % (account, r["date"], r["description"], r["amount"])
        seen[key] = seen.get(key, 0) + 1          # same purchase twice on one day stays two rows
        fp = hashlib.sha256(("%s|%d" % (key, seen[key])).encode("utf-8")).hexdigest()
        try:
            conn.execute("INSERT INTO statements(account, date, description, amount, balance, fingerprint, source_file, "
                         "imported_at) VALUES (?,?,?,?,?,?,?,?)",
                         (account, r["date"], r["description"], r["amount"], r["balance"], fp, source_file, time.time()))
            added += 1
        except Exception as e:  # sqlite3.IntegrityError: already imported
            if "UNIQUE" not in str(e):
                raise
            dup += 1
    audit.log(conn, actor, "statements.import", "%s: %d rows imported, %d already present" % (account, added, dup))
    return {"rows": len(rows), "added": added, "duplicate": dup}


def match(conn, days=3, actor="claude:statements"):
    """Link outgoing statement rows to receipts with the same amount within +-days (closest first)."""
    linked = 0
    used = {r[0] for r in conn.execute("SELECT receipt_id FROM statements WHERE receipt_id IS NOT NULL")}
    for s in conn.execute("SELECT * FROM statements WHERE status='unmatched' AND amount < 0 ORDER BY date").fetchall():
        d0 = date.fromisoformat(s["date"])
        lo, hi = (d0 - timedelta(days=days)).isoformat(), (d0 + timedelta(days=days)).isoformat()
        cands = [r for r in conn.execute(
            "SELECT id, date FROM receipts WHERE status IN ('suggested','confirmed') AND total=? AND date BETWEEN ? AND ?",
            (-s["amount"], lo, hi)) if r["id"] not in used]
        if not cands:
            continue
        best = min(cands, key=lambda r: abs((date.fromisoformat(r["date"]) - d0).days))
        conn.execute("UPDATE statements SET status='matched', receipt_id=? WHERE id=?", (best["id"], s["id"]))
        used.add(best["id"])
        linked += 1
    missing = conn.execute("SELECT count(*) FROM statements WHERE status='unmatched' AND amount < 0").fetchone()[0]
    audit.log(conn, actor, "statements.match", "%d matched, %d outgoing rows without a receipt" % (linked, missing),
              mirror=False)
    return {"matched": linked, "unmatched_outgoing": missing}
