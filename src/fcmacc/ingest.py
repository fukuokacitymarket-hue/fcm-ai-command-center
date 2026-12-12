"""Import past AI conversations into shared memory (docs/07-knowledge-import.md).

Stage 1  catalog    one row per conversation (metadata only)        local, free
Stage 2  extract    user turns + final assistant text, redacted,    local, free
                    bounded digest written to data/ingest/ (0600)
Stage 3  summarize  digest -> Claude (subscription) -> memory rows  sends data to
                    dry-run unless config allows AND --live         Anthropic

Provider files are read-only: the Codex state DB is copied before reading.
Nothing here prints conversation content.
"""

import glob
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from . import adapters, audit, memory, paths
from .redact import redact

INGEST_DIR = Path(os.environ.get("FCMACC_INGEST", paths.DATA_DIR / "ingest"))
TURN_CHARS = {"user": 2000, "assistant": 1500}
# Text the harness injects into the user role; not something the owner said.
_INJECTED = re.compile(r"^\s*(<[a-z_\-]+[ >]|# AGENTS\.md|<system-reminder>|Caveat: The messages below)")


def load_config():
    p = paths.CONFIG_DIR / "ingest.json"
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _upsert(conn, origin, ext_id, path, project, title, created, updated, model, effort, tokens, fingerprint):
    row = conn.execute("SELECT fingerprint, status FROM ingest_sources WHERE origin=? AND ext_id=?",
                       (origin, ext_id)).fetchone()
    now = time.time()
    title = redact((title or "").strip().replace("\n", " ")[:120])
    if row is None:
        conn.execute(
            "INSERT INTO ingest_sources(origin, ext_id, path, project, title, created_at, updated_at, model, effort,"
            " tokens, fingerprint, status, cataloged_at) VALUES (?,?,?,?,?,?,?,?,?,?,?, 'cataloged', ?)",
            (origin, ext_id, path, project, title, created, updated, model, effort, tokens, fingerprint, now))
        return "new"
    if row["fingerprint"] != fingerprint:
        status = "skipped" if row["status"] == "skipped" else "cataloged"
        conn.execute(
            "UPDATE ingest_sources SET path=?, project=?, title=?, updated_at=?, model=?, effort=?, tokens=?,"
            " fingerprint=?, status=?, cataloged_at=? WHERE origin=? AND ext_id=?",
            (path, project, title, updated, model, effort, tokens, fingerprint, status, now, origin, ext_id))
        return "changed"
    return "same"


# ---------------------------------------------------------------- catalog

def catalog_codex(conn, codex_home=None):
    home = Path(codex_home) if codex_home else paths.CODEX_HOME
    src = home / "state_5.sqlite"
    if not src.exists():
        return {}
    tmp = tempfile.mkdtemp(prefix="fcmacc-ingest-")
    try:
        dst = Path(tmp) / src.name
        shutil.copy2(src, dst)
        if Path(str(src) + "-wal").exists():
            shutil.copy2(str(src) + "-wal", str(dst) + "-wal")
        c = sqlite3.connect(str(dst))
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT id, rollout_path, created_at, updated_at, cwd, title, first_user_message, model,"
            " reasoning_effort, tokens_used FROM threads"
            # Skip guardian reviews and spawned sub-agents (source is a JSON object for those)
            # and threads that never got a user message.
            " WHERE source NOT LIKE '{%' AND first_user_message <> ''").fetchall()
        c.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    counts = {}
    for r in rows:
        res = _upsert(conn, "codex", r["id"], r["rollout_path"], r["cwd"],
                      r["title"] or r["first_user_message"], _iso(r["created_at"]), _iso(r["updated_at"]),
                      r["model"] or "", r["reasoning_effort"] or "", r["tokens_used"] or 0, str(r["updated_at"]))
        counts[res] = counts.get(res, 0) + 1
    return counts


def _claude_meta(path):
    """Title / project / dates / model / tokens for one Claude Code transcript."""
    meta = {"title": "", "project": "", "created": None, "updated": None, "model": "", "tokens": 0}
    first_user = ""
    with open(path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ts = rec.get("timestamp")
            if ts:
                meta["created"] = meta["created"] or ts
                meta["updated"] = ts
            if rec.get("cwd") and not meta["project"]:
                meta["project"] = rec["cwd"]
            if rec.get("type") == "custom-title":
                meta["title"] = rec.get("customTitle") or rec.get("title") or meta["title"]
            msg = rec.get("message") or {}
            if rec.get("type") == "assistant":
                meta["model"] = msg.get("model") or meta["model"]
                u = msg.get("usage") or {}
                meta["tokens"] += (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)
            elif rec.get("type") == "user" and not first_user and not rec.get("isMeta"):
                t = _claude_text(msg.get("content"))
                if t and not _INJECTED.match(t):
                    first_user = t
    meta["title"] = meta["title"] or first_user
    return meta


def catalog_claude(conn, claude_home=None):
    home = Path(claude_home) if claude_home else paths.CLAUDE_HOME
    counts = {}
    for f in glob.glob(str(home / "projects" / "**" / "*.jsonl"), recursive=True):
        if "/subagents/" in f:  # sub-agent transcripts belong to their parent session
            continue
        st = os.stat(f)
        m = _claude_meta(f)
        if not m["created"]:
            continue
        res = _upsert(conn, "claude", Path(f).stem, f, m["project"], m["title"], m["created"], m["updated"],
                      m["model"], "", m["tokens"], "%d:%d" % (int(st.st_mtime), st.st_size))
        counts[res] = counts.get(res, 0) + 1
    return counts


def catalog(conn, actor="ingest", codex_home=None, claude_home=None):
    out = {"codex": catalog_codex(conn, codex_home), "claude": catalog_claude(conn, claude_home)}
    audit.log(conn, actor, "ingest.catalog", "conversation catalog refreshed", detail=out, mirror=False)
    return out


# ---------------------------------------------------------------- extract

def _claude_text(content):
    if isinstance(content, str):
        return content
    parts = [b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(p for p in parts if p)


class NeedsDecoder(Exception):
    pass


def resolve_path(path):
    """Codex compresses older rollouts to <name>.jsonl.zst after cataloging."""
    if path and not os.path.exists(path) and os.path.exists(path + ".zst"):
        return path + ".zst"
    return path


def _lines(path):
    """Text lines of a transcript, transparently decompressing .zst when a decoder exists."""
    if not path.endswith(".zst"):
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                yield line
        return
    try:
        import zstandard  # optional, not stdlib
    except ImportError:
        zstandard = None
    if zstandard is not None:
        import io
        with open(path, "rb") as fh:
            for line in io.TextIOWrapper(zstandard.ZstdDecompressor().stream_reader(fh), encoding="utf-8", errors="ignore"):
                yield line
        return
    exe = shutil.which("zstd")
    if not exe:
        raise NeedsDecoder("zstd-compressed transcript; no decoder installed")
    import subprocess
    p = subprocess.Popen([exe, "-dc", path], stdout=subprocess.PIPE)
    for raw in p.stdout:
        yield raw.decode("utf-8", "ignore")
    p.wait()


def turns_claude(path):
    out = []
    for line in _lines(path):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("isSidechain") or rec.get("isMeta") or rec.get("type") not in ("user", "assistant"):
            continue
        t = _claude_text((rec.get("message") or {}).get("content")).strip()
        if t and not (rec["type"] == "user" and _INJECTED.match(t)):
            out.append((rec["type"], t))
    return out


def turns_codex(path):
    events, items = [], []
    for line in _lines(path):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        p = rec.get("payload") or {}
        if rec.get("type") == "event_msg" and p.get("type") in ("user_message", "agent_message"):
            t = (p.get("message") or "").strip()
            if t:
                events.append(("user" if p["type"] == "user_message" else "assistant", t))
        elif rec.get("type") == "response_item" and p.get("type") == "message" and p.get("role") in ("user", "assistant"):
            t = "\n".join(c.get("text", "") for c in p.get("content") or []
                          if c.get("type") in ("input_text", "output_text")).strip()
            if t and not (p["role"] == "user" and _INJECTED.match(t)):
                items.append((p["role"], t))
    return events or items


def _clip(text, n):
    text = re.sub(r"\n{3,}", "\n\n", text.strip())
    return text if len(text) <= n else text[:n] + "…（以下省略）"


def build_digest(header, turns, max_chars=12000):
    """Bounded, redacted digest: keeps the opening and the end of the conversation."""
    blocks = ["### %s\n%s" % ("ユーザー" if r == "user" else "AI", _clip(redact(t), TURN_CHARS[r])) for r, t in turns]
    body = "\n\n".join(blocks)
    if len(body) > max_chars:
        head, tail, used = [], [], 0
        for b in blocks:
            if used + len(b) > max_chars * 0.4:
                break
            head.append(b); used += len(b) + 2
        for b in reversed(blocks[len(head):]):
            if used + len(b) > max_chars:
                break
            tail.insert(0, b); used += len(b) + 2
        omitted = len(blocks) - len(head) - len(tail)
        body = "\n\n".join(head + ["…（中略 %d 件）…" % omitted] + tail)
    return header + "\n\n" + body + "\n"


def extract(conn, origin, ext_id, max_chars=None, out_dir=None):
    row = conn.execute("SELECT * FROM ingest_sources WHERE origin=? AND ext_id=?", (origin, ext_id)).fetchone()
    if row is None:
        raise KeyError("%s:%s is not in the catalog (run: ingest catalog)" % (origin, ext_id))
    path = resolve_path(row["path"])
    if not path or not os.path.exists(path):
        conn.execute("UPDATE ingest_sources SET status='skipped', note='source file missing' WHERE id=?", (row["id"],))
        return None
    try:
        turns = turns_codex(path) if origin == "codex" else turns_claude(path)
    except NeedsDecoder as e:
        # Not a permanent skip: stays 'cataloged' so it is picked up once a decoder exists.
        conn.execute("UPDATE ingest_sources SET note=? WHERE id=?", (str(e), row["id"]))
        return None
    if not turns:
        conn.execute("UPDATE ingest_sources SET status='skipped', note='no conversational turns' WHERE id=?", (row["id"],))
        return None
    header = "# %s\n- 出典: %s:%s\n- プロジェクト: %s\n- 期間: %s 〜 %s\n- モデル: %s %s" % (
        row["title"] or "(無題)", origin, ext_id, row["project"], _date(row["created_at"]), _date(row["updated_at"]),
        row["model"], row["effort"])
    budget = (max_chars or load_config()["max_digest_chars"]) - len(header)
    digest = build_digest(header, turns, budget)
    d = Path(out_dir) if out_dir else INGEST_DIR / origin
    d.mkdir(parents=True, exist_ok=True)
    for x in {d, d.parent}:
        os.chmod(x, 0o700)
    f = d / (re.sub(r"[^A-Za-z0-9_\-]", "_", ext_id) + ".md")
    f.write_text(digest, encoding="utf-8")
    os.chmod(f, 0o600)
    conn.execute("UPDATE ingest_sources SET status='extracted', digest_path=?, digest_chars=?, note='' WHERE id=?",
                 (str(f), len(digest), row["id"]))
    return f


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(epoch)) if epoch else None


def _date(v):
    if v is None or v == "":
        return "?"
    if isinstance(v, (int, float)):
        return time.strftime("%Y-%m-%d", time.localtime(v))
    return str(v)[:10]


# ---------------------------------------------------------------- summarize

PROMPT = """以下は過去のAIとの会話の抜粋です。今後も役立つ情報だけを、共有メモリの項目として抽出してください。

- 対象：確定した判断とその理由（decision）、事業・環境・仕様の事実（fact）、失敗から得た教訓（lesson）、オーナーの好みや方針（preference）、参照先（reference）
- 対象外：一時的な作業の経過、雑談、推測、コードそのもの。認証情報・口座・カード番号、第三者の個人情報は書かない
- 各項目は日本語で、単独で読んで意味が通るように書く。最大8項目。何もなければ空の配列
- 出力はJSON配列だけ：[{"kind": "...", "title": "40字以内", "body": "300字以内", "confidence": "high|medium|low"}]

--- 会話の抜粋 ---
"""

KINDS = {"decision", "fact", "lesson", "preference", "reference"}
# Summarizing is a pure text task: no tools, no MCP servers, no saved session, and run
# outside the repo so project instructions are not loaded. (Not --bare: it changes auth.)
SUMMARIZE_ARGS = ["--tools", "", "--strict-mcp-config", "--no-session-persistence"]


def allowed(cfg, project):
    project = project or ""
    if any(x and x in project for x in cfg.get("exclude_projects", [])):
        return False
    inc = cfg.get("include_projects", [])
    return not inc or any(x and x in project for x in inc)


def parse_entries(text):
    try:
        outer = json.loads(text)
        if isinstance(outer, dict) and "result" in outer:
            text = outer["result"]
    except ValueError:
        pass
    i, j = text.find("["), text.rfind("]")
    if i < 0 or j < i:
        return []
    try:
        items = json.loads(text[i:j + 1])
    except ValueError:
        return []
    out = []
    for e in items if isinstance(items, list) else []:
        if isinstance(e, dict) and e.get("kind") in KINDS and e.get("title") and e.get("body"):
            conf = e.get("confidence") if e.get("confidence") in ("high", "medium", "low") else "low"
            out.append({"kind": e["kind"], "title": str(e["title"])[:80], "body": str(e["body"])[:1200],
                        "confidence": conf})
    return out


def summarize(conn, origin, ext_id, live=False, actor="claude:ingest"):
    cfg = load_config()
    row = conn.execute("SELECT * FROM ingest_sources WHERE origin=? AND ext_id=?", (origin, ext_id)).fetchone()
    if row is not None and row["status"] == "summarized":    # #45: a second run would only duplicate memories
        raise ValueError("%s:%s is already summarized (memories %s)" % (origin, ext_id, row["memory_ids"] or "[]"))
    if row is None or row["status"] != "extracted" or not row["digest_path"]:
        raise ValueError("%s:%s has no digest yet (run: ingest extract)" % (origin, ext_id))
    if not allowed(cfg, row["project"]):
        raise adapters.PolicyError("project is outside the owner-approved scope (config/ingest.json)")
    if live and not cfg.get("summarize_live_allowed"):
        raise adapters.PolicyError("live summarize is disabled until the owner approves the scope "
                                   "(config/ingest.json summarize_live_allowed)")
    prompt = PROMPT + Path(row["digest_path"]).read_text(encoding="utf-8")
    res = adapters.run(conn, "claude", prompt, model=cfg["model"], effort=cfg["effort"], live=live, actor=actor,
                       cwd=tempfile.gettempdir(), timeout=600, extra_args=SUMMARIZE_ARGS)
    if not live:
        return {"dry_run": True, "prompt_chars": len(prompt), "argv": res["argv"]}
    if res["returncode"] != 0:
        conn.execute("UPDATE ingest_sources SET note=? WHERE id=?", ("summarize failed: exit %d" % res["returncode"], row["id"]))
        return {"error": "claude exit %d" % res["returncode"]}
    entries = parse_entries(res.get("stdout", ""))
    source = "%s:%s" % (origin, ext_id)
    # #45: whatever confidence the summarizer claims, an extraction from a conversation is unverified: low.
    ids = [memory.add(conn, e["title"], e["body"], kind=e["kind"], source=source, author=actor,
                      confidence="low", observed_at=_date(row["updated_at"])) for e in entries]
    conn.execute("UPDATE ingest_sources SET status='summarized', memory_ids=? WHERE id=?", (json.dumps(ids), row["id"]))
    return {"memory_ids": ids}


def nightly(conn, actor="scheduler", limit=None):
    """Unattended run: refresh catalog, extract new digests, summarize a bounded batch."""
    cat = catalog(conn, actor=actor)
    pending = [(r[0], r[1]) for r in conn.execute(
        "SELECT origin, ext_id FROM ingest_sources WHERE status='cataloged' AND note=''")]
    extracted = sum(1 for o, e in pending if extract(conn, o, e))
    cfg = load_config()
    out = {"catalog": cat, "extracted": extracted, "summarized": 0, "memories": 0, "errors": 0}
    ok, method = adapters.claude_auth()
    if not (cfg.get("summarize_live_allowed") and ok):
        out["blocked"] = "summarize disabled" if not cfg.get("summarize_live_allowed") else \
            "Claude CLI not logged in with a subscription (auth: %s); run: claude auth login" % method
        audit.log(conn, actor, "ingest.nightly", "ingest blocked: %s" % out["blocked"], detail=out, mirror=False)
        return out
    rows = conn.execute("SELECT origin, ext_id FROM ingest_sources WHERE status='extracted' AND note=''"
                        " ORDER BY tokens DESC LIMIT ?", (limit or cfg.get("nightly_limit", 40),)).fetchall()
    streak = 0
    for o, e in rows:
        res = summarize(conn, o, e, live=True, actor="claude:ingest")
        if "error" in res:
            out["errors"] += 1; streak += 1
            if streak >= 3:  # stop early instead of burning quota on a broken setup
                break
            continue
        streak = 0
        out["summarized"] += 1
        out["memories"] += len(res.get("memory_ids", []))
    if cfg.get("curate_pairs", 0) and streak < 3:
        from . import curate
        out["curate"] = curate.run(conn, cfg, cfg["curate_pairs"], actor="claude:curate")
    out["deduped"] = len(memory.dedup(conn, actor=actor))
    out["exported"] = memory.export_markdown(conn, paths.RECORDS_DIR / "knowledge")
    out["committed"] = commit_knowledge(paths.ROOT)
    audit.log(conn, actor, "ingest.nightly", "ingest: %d summarized, %d memories, %d errors"
              % (out["summarized"], out["memories"], out["errors"]), detail=out)
    return out


def commit_knowledge(root):
    """Local commit of records/knowledge on main only; other paths and branches are never touched. No push."""
    import subprocess

    def git(*args):
        return subprocess.run(["git", "-C", str(root)] + list(args), capture_output=True, text=True, timeout=60)
    if git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != "main":
        return False
    if not git("status", "--porcelain", "--", "records/knowledge").stdout.strip():
        return False
    git("add", "--", "records/knowledge")
    p = git("commit", "-q", "-m", "chore: nightly knowledge export", "--only", "--", "records/knowledge")
    return p.returncode == 0


def stats(conn):
    return [dict(r) for r in conn.execute(
        "SELECT origin, status, count(*) AS n, sum(tokens) AS tokens FROM ingest_sources GROUP BY 1,2 ORDER BY 1,2")]
