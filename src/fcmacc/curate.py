"""Shared-memory curation: find entries that a later entry replaced.

Exact near-duplicates are folded by memory.dedup (no AI). This module handles
the harder case: two entries about the same subject where the newer one
changes the older (a decision reversed, a fact updated). Candidate pairs come
from cheap 3-gram similarity; a small model (config/ingest.json model/effort,
Claude subscription only) judges each batch. Judged pairs are remembered so
nothing is sent twice. Nothing is deleted: the older entry gets superseded_by.
"""

import itertools
import json
import re
import tempfile

from . import adapters, audit, memory

STATE_KEY = "curate_checked"
BATCH = 25
BODY_CHARS = 300
TITLE_MIN = 0.15
BODY_MIN = 0.09

PROMPT = """共有メモリの項目の組を見て、関係を判定してください。各組は同じ話題かもしれない2項目（A が古い、B が新しい）です。

判定（relation）：
- "replaces"：B が A を更新・撤回・置き換えている（A はもう正しくない）
- "duplicate"：A と B は同じ内容（どちらか1つで足りる）
- "keep"：別の内容、または両方とも今も有効

迷ったら "keep"。出力は JSON 配列だけ：[{"pair": 番号, "relation": "replaces|duplicate|keep"}]

"""


def _load_checked(conn):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (STATE_KEY,)).fetchone()
    return set(json.loads(row[0])) if row else set()


def _save_checked(conn, checked):
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (STATE_KEY, json.dumps(sorted(checked))))


def _pair_key(a, b):
    return "%d-%d" % (min(a, b), max(a, b))


def candidates(conn, limit=50, checked=None):
    """Most similar unjudged pairs (different conversations), ordered older -> newer."""
    checked = _load_checked(conn) if checked is None else checked
    rows = conn.execute("SELECT id, kind, title, body, source, observed_at, confidence FROM memory "
                        "WHERE superseded_by IS NULL").fetchall()
    g = [(r, memory._grams(r["title"]), memory._grams(r["body"])) for r in rows]
    scored = []
    for (a, at, ab), (b, bt, bb) in itertools.combinations(g, 2):
        if a["source"] and a["source"] == b["source"]:
            continue
        if _pair_key(a["id"], b["id"]) in checked:
            continue
        st, sb = memory._similar(at, bt), memory._similar(ab, bb)
        if st >= TITLE_MIN or sb >= BODY_MIN:
            old, new = sorted((a, b), key=lambda r: (r["observed_at"] or "", r["id"]))
            scored.append((max(st, sb / 0.6), old, new))
    scored.sort(key=lambda x: -x[0])
    return [(o, n) for _, o, n in scored[:limit]]


def _item(r):
    return "[%s／%s／%s] %s：%s" % (r["kind"], r["observed_at"], r["confidence"], r["title"], r["body"][:BODY_CHARS])


def build_prompt(pairs):
    parts = [PROMPT]
    for i, (a, b) in enumerate(pairs, 1):
        parts.append("## 組 %d\nA %s\nB %s\n" % (i, _item(a), _item(b)))
    return "\n".join(parts)


def parse(text):
    """First JSON array of verdict objects anywhere in the text (code fences, prose around it)."""
    text = text or ""
    dec = json.JSONDecoder()
    for m in re.finditer(r"\[\s*\{", text):
        try:
            data, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        found = [d for d in data if isinstance(d, dict) and d.get("relation") in ("replaces", "duplicate", "keep")]
        if found:
            return found
    return []


def judge(conn, pairs, cfg, actor="claude:curate"):
    prompt = build_prompt(pairs)
    res = adapters.run(conn, "claude", prompt, model=cfg["model"], effort=cfg["effort"], live=True, actor=actor,
                       cwd=tempfile.gettempdir(), timeout=600,
                       extra_args=["--tools", "", "--strict-mcp-config", "--no-session-persistence"])
    if res["returncode"] != 0:
        return None
    try:
        text = json.loads(res["stdout"]).get("result", "")
    except (ValueError, AttributeError):
        text = res.get("stdout", "")
    return parse(text)


def run(conn, cfg, max_pairs=50, actor="claude:curate", judge_fn=None):
    """Judge up to max_pairs candidate pairs; supersede replaced/duplicate older entries."""
    judge_fn = judge_fn or judge
    checked = _load_checked(conn)
    pairs = candidates(conn, max_pairs, checked)
    out = {"pairs": len(pairs), "replaced": 0, "duplicate": 0, "kept": 0, "errors": 0}
    for i in range(0, len(pairs), BATCH):
        batch = pairs[i:i + BATCH]
        verdicts = judge_fn(conn, batch, cfg, actor=actor)
        if verdicts is None:
            out["errors"] += 1
            break
        by_no = {int(v["pair"]): v["relation"] for v in verdicts if str(v.get("pair", "")).isdigit()}
        if not by_no:
            out["unparsed"] = out.get("unparsed", 0) + 1
        for n, (old, new) in enumerate(batch, 1):
            rel = by_no.get(n)
            if rel is None:
                continue  # not answered: ask again another night
            checked.add(_pair_key(old["id"], new["id"]))
            cur = conn.execute("SELECT superseded_by FROM memory WHERE id=?", (old["id"],)).fetchone()
            if (rel in ("replaces", "duplicate") and memory.is_extracted(conn, new)
                    and not memory.is_extracted(conn, old)):
                out["protected"] = out.get("protected", 0) + 1   # #45: an extraction never retires a verified entry
                continue
            if rel in ("replaces", "duplicate") and cur["superseded_by"] is None:
                memory.supersede(conn, old["id"], new["id"], actor)
                out["replaced" if rel == "replaces" else "duplicate"] += 1
            else:
                out["kept"] += 1
        _save_checked(conn, checked)
    audit.log(conn, actor, "memory.curate", "curate: %d pairs, %d replaced, %d duplicate"
              % (out["pairs"], out["replaced"], out["duplicate"]), detail=out, mirror=False)
    return out
