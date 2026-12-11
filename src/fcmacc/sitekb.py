"""Official-site rule book (phase 3, docs/12-site-rules.md).

Reads the public pages of the FCM official site (FAQ, cancellation policy,
payment guide, terms, each event's recruitment page) into a local, searchable
copy with the source URL kept on every passage. Mail drafts may state a rule
to a vendor only if it is found here; everything else becomes 【要確認】.

Read-only and polite: GET requests to the configured host only, robots.txt is
respected, one request per `delay` seconds, nothing is ever posted. The site's
code and settings are not touched.
"""

import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from html.parser import HTMLParser

from . import audit, paths

UA = "fcmacc-sitekb/1.0 (FCM owner's own read-only rule index)"
CONFIG = paths.ROOT / "config" / "site.json"
_BLOCK = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "iframe"}
_HEAD = {"h1", "h2", "h3", "h4", "h5", "summary", "dt"}
_BREAK = {"p", "br", "li", "tr", "div", "dd", "section", "table", "ul", "ol", "details", "figure"}


def load_config():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


class _Text(HTMLParser):
    """Main-content text with headings marked as '\\n## heading\\n'."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.head = 0
        self.out = []
        self.title = []
        self.in_title = False
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)
        if tag == "title":
            self.in_title = True
        if tag in _BLOCK:
            self.skip += 1
        elif tag in _HEAD:
            self.head += 1
            self.out.append("\n## ")
        elif tag in _BREAK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in _BLOCK and self.skip:
            self.skip -= 1
        elif tag in _HEAD and self.head:
            self.head -= 1
            self.out.append("\n")
        elif tag in _BREAK:
            self.out.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        if not self.skip:
            self.out.append(data.replace("\n", " ") if self.head else data)


def extract(html):
    """Return (title, text, links). Uses <main> when the page has one."""
    links_p = _Text()
    links_p.feed(html)
    m = re.search(r"<main\b[\s\S]*?</main>", html, re.I)
    p = _Text()
    p.feed(m.group(0) if m else html)
    lines = []
    for line in "".join(p.out).splitlines():
        line = re.sub(r"[ \t　]+", " ", line).strip()
        if line and line != "##":
            lines.append(line)
    title = re.sub(r"\s+", " ", "".join(links_p.title)).strip()
    title = re.split(r"\s+[|│｜–-]\s+", title)[0] if title else ""
    return title, "\n".join(lines), links_p.links


def chunks(text, max_chars=700):
    """Split page text at headings, then long sections at line breaks. Yields (heading, body)."""
    heading, buf, out = "", [], []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            piece = []
            for line in body.splitlines():
                if piece and sum(len(x) for x in piece) + len(line) > max_chars:
                    out.append((heading, "\n".join(piece)))
                    piece = []
                piece.append(line)
            if piece:
                out.append((heading, "\n".join(piece)))

    for line in text.splitlines():
        if line.startswith("## "):
            flush()
            heading, buf = line[3:].strip()[:120], []
        else:
            buf.append(line)
    flush()
    return out


def _norm(url, base):
    url = urllib.parse.urljoin(base, url).split("#")[0].split("?")[0]
    if not url.endswith("/") and "." not in url.rsplit("/", 1)[-1]:
        url += "/"
    return url


def wanted(url, cfg):
    host = urllib.parse.urlparse(cfg["base"]).netloc
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or u.netloc != host:
        return False
    path = urllib.parse.unquote(u.path)
    if any(path.startswith(x) for x in cfg["exclude_prefixes"]):
        return False
    return not re.search(r"\.(xml|json|css|js|png|jpe?g|webp|gif|svg|pdf|zip)$", path, re.I)


def _fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if "html" not in r.headers.get("Content-Type", "html"):
            return None
        return r.read(3_000_000).decode("utf-8", "ignore")


def refresh(conn, cfg=None, fetch=None, actor="scheduler", sleep=time.sleep):
    """Crawl the configured pages; update changed ones and drop pages that vanished."""
    cfg = cfg or load_config()
    fetch = fetch or _fetch
    robots = urllib.robotparser.RobotFileParser()
    try:
        robots.parse((fetch(urllib.parse.urljoin(cfg["base"], "/robots.txt")) or "").splitlines())
    except Exception:  # no robots.txt: only our own exclusions apply
        robots.parse([])
    queue = [_norm(p, cfg["base"]) for p in cfg["start_pages"]]
    seen, stats, failed = set(), {"pages": 0, "changed": 0, "removed": 0, "failed": 0}, []
    now = time.time()
    initial = conn.execute("SELECT count(*) FROM site_pages").fetchone()[0] == 0
    changes = []
    while queue and len(seen) < cfg["max_pages"]:
        url = queue.pop(0)
        if url in seen or not wanted(url, cfg) or not robots.can_fetch(UA, url):
            continue
        seen.add(url)
        if stats["pages"] + stats["failed"]:
            sleep(cfg.get("delay", 1.0))
        try:
            html = fetch(url)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):  # a broken link on the site, not a crawl failure
                stats.setdefault("broken_links", []).append(urllib.parse.unquote(url))
                continue
            stats["failed"] += 1
            failed.append("%s (%s)" % (urllib.parse.unquote(url), str(e)[:80]))
            continue
        except Exception as e:  # noqa: BLE001
            stats["failed"] += 1
            failed.append("%s (%s)" % (urllib.parse.unquote(url), str(e)[:80]))
            continue
        if not html:
            continue
        title, text, links = extract(html)
        for link in links:
            n = _norm(link, url)
            if n not in seen and wanted(n, cfg) and n not in queue:
                queue.append(n)
        stats["pages"] += 1
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        row = conn.execute("SELECT hash FROM site_pages WHERE url=?", (url,)).fetchone()
        if row and row["hash"] == digest:
            conn.execute("UPDATE site_pages SET fetched_at=? WHERE url=?", (now, url))
            continue
        stats["changed"] += 1
        changes.append({"ts": now, "url": url, "title": title, "change": "changed" if row else "added"})
        conn.execute("DELETE FROM site_chunks WHERE url=?", (url,))
        conn.execute("INSERT INTO site_pages(url, title, hash, fetched_at, chars) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(url) DO UPDATE SET title=excluded.title, hash=excluded.hash, "
                     "fetched_at=excluded.fetched_at, chars=excluded.chars", (url, title, digest, now, len(text)))
        for heading, body in chunks(text):
            conn.execute("INSERT INTO site_chunks(url, title, heading, text) VALUES (?,?,?,?)",
                         (url, title, heading, body))
    # a page is dropped only after a complete, failure-free crawl, so a network hiccup never erases rules
    if not queue and not stats["failed"] and stats["pages"]:
        for r in conn.execute("SELECT url, title FROM site_pages").fetchall():
            if r["url"] not in seen:
                changes.append({"ts": now, "url": r["url"], "title": r["title"], "change": "removed"})
                conn.execute("DELETE FROM site_chunks WHERE url=?", (r["url"],))
                conn.execute("DELETE FROM site_pages WHERE url=?", (r["url"],))
                stats["removed"] += 1
    if changes and not initial:  # the first import is not news
        log = recent_changes(conn) + changes
        conn.execute("INSERT INTO meta(key, value) VALUES ('site_changes', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (json.dumps(log[-50:], ensure_ascii=False),))
    conn.execute("INSERT INTO meta(key, value) VALUES ('site_refreshed_at', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(now),))
    audit.log(conn, actor, "site.refresh", "official site rules: %(pages)d pages, %(changed)d changed, "
              "%(removed)d removed, %(failed)d failed" % stats, mirror=False)
    if failed:
        audit.log(conn, actor, "site.refresh_failed", "; ".join(failed)[:1000], mirror=False)
    return dict(stats, failed_urls=failed)


def recent_changes(conn, since=None):
    """Changes of the official site recorded by refresh (newest last), optionally since a timestamp."""
    row = conn.execute("SELECT value FROM meta WHERE key='site_changes'").fetchone()
    log = json.loads(row["value"]) if row else []
    return [c for c in log if since is None or c["ts"] >= since]


def refresh_if_stale(conn, max_age=20 * 3600, **kw):
    row = conn.execute("SELECT value FROM meta WHERE key='site_refreshed_at'").fetchone()
    if row and time.time() - float(row["value"]) < max_age:
        return None
    return refresh(conn, **kw)


def search(conn, query, limit=8):
    """All words must match. Event pages come before site-wide pages for the same hit quality."""
    terms = [t for t in re.split(r"[\s　]+", query.strip()) if t][:6]
    if not terms:
        return []
    if all(len(t) >= 3 for t in terms):
        match = " ".join('"%s"' % t.replace('"', '""') for t in terms)
        rows = conn.execute("SELECT c.id, c.url, c.title, c.heading, c.text FROM site_chunks_fts f "
                            "JOIN site_chunks c ON c.id=f.rowid WHERE site_chunks_fts MATCH ? "
                            "ORDER BY rank LIMIT ?", (match, limit * 3)).fetchall()
    else:
        where = " AND ".join(["(heading || ' ' || text || ' ' || title) LIKE ?"] * len(terms))
        rows = conn.execute("SELECT id, url, title, heading, text FROM site_chunks WHERE " + where +
                            " ORDER BY id LIMIT 300", ["%" + t + "%" for t in terms]).fetchall()
        # no FTS rank for short words: a hit in the heading, then more mentions, count as better
        rows = sorted(rows, key=lambda r: (-sum(t in r["heading"] for t in terms),
                                           -sum((r["heading"] + r["text"]).count(t) for t in terms)))
    return sorted(rows, key=lambda r: _rank(r["url"]))[:limit]


_POLICY = ("/faq/", "/cancel-policy/", "/terms/", "/payment-guide/", "/service-terms/", "/tokushoho/")


def _rank(url):
    """Event recruitment pages first (they override the common policy), then policy pages, then the rest."""
    path = urllib.parse.urlparse(url).path
    if re.fullmatch(r"/events/[^/]+/", path):
        return 0
    return 1 if path.endswith(_POLICY) else 2
