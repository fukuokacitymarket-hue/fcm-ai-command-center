"""Official-site rule book: extraction, chunking, crawl scope, change detection, search. No network."""

import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import paths as _paths, db, mcp_server, sitekb  # noqa: E402
_paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo

CFG = {"base": "https://example.test/", "start_pages": ["/"], "max_pages": 20, "delay": 0,
       "exclude_prefixes": ["/wp-admin", "/login"]}
TOP = """<html><head><title>トップ | FCM</title><script>var x=1</script></head><body>
<nav><a href="/faq/">FAQ</a></nav><main><h1>ようこそ</h1><p>フリマです。</p>
<a href="/events/a/">A</a><a href="https://other.test/x/">外部</a><a href="/login/">ログイン</a>
<a href="/gone/">切れたリンク</a></main></body></html>"""
FAQ = """<html><head><title>FAQ</title></head><body><main>
<details><summary>雨の日は開催しますか？</summary><p>雨天・荒天時は中止となる場合があります。</p></details>
<h3>振替はできますか？</h3><p>振替は1回限りです。</p></main></body></html>"""
EVENT = """<html><head><title>12/13 舞鶴公園フリマ</title></head><body><main><h2>天候判断</h2>
<p>前日に1時間1mm以上の降雨予報なら中止を判断します。</p></main></body></html>"""


class TestSiteKB(unittest.TestCase):
    def setUp(self):
        self.conn = db.open_db(tempfile.mktemp(suffix=".db"))
        self.pages = {"https://example.test/robots.txt": "User-agent: *\nDisallow: /wp-admin/\n",
                      "https://example.test/": TOP, "https://example.test/faq/": FAQ,
                      "https://example.test/events/a/": EVENT}
        self.fetched = []

    def fetch(self, url):
        self.fetched.append(url)
        if url not in self.pages:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return self.pages[url]

    def refresh(self):
        return sitekb.refresh(self.conn, CFG, fetch=self.fetch, sleep=lambda s: None)

    def test_extract_and_chunks(self):
        title, text, links = sitekb.extract(FAQ)
        self.assertEqual(title, "FAQ")
        parts = sitekb.chunks(text)
        self.assertIn(("雨の日は開催しますか？", "雨天・荒天時は中止となる場合があります。"), parts)
        self.assertNotIn("var x", sitekb.extract(TOP)[1])

    def test_crawl_scope_change_detection_and_removal(self):
        st = self.refresh()
        self.assertEqual((st["pages"], st["changed"], st["failed"]), (3, 3, 0))
        self.assertEqual(st["broken_links"], ["https://example.test/gone/"])
        self.assertFalse(any("other.test" in u or "/login" in u for u in self.fetched))
        self.assertEqual(self.refresh()["changed"], 0)
        del self.pages["https://example.test/events/a/"]
        self.pages["https://example.test/"] = TOP.replace('<a href="/events/a/">A</a>', "")
        st = self.refresh()
        self.assertEqual(st["removed"], 1)
        self.assertEqual(sitekb.search(self.conn, "降雨予報"), [])

    def test_network_failure_never_erases(self):
        self.refresh()
        self.pages = {}
        def boom(url):
            raise OSError("offline")
        st = sitekb.refresh(self.conn, CFG, fetch=boom, sleep=lambda s: None)
        self.assertEqual(st["removed"], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM site_pages").fetchone()[0], 3)

    def test_search_ranks_event_pages_first_and_mcp_tool(self):
        self.refresh()
        rows = sitekb.search(self.conn, "雨")
        self.assertEqual(rows[0]["url"], "https://example.test/events/a/")
        self.assertEqual(sitekb.search(self.conn, "振替 1回限り")[0]["heading"], "振替はできますか？")
        out = mcp_server.call_tool(self.conn, "site_search", {"query": "荒天時"})
        self.assertEqual(out[0]["url"], "https://example.test/faq/")


    def test_changes_are_recorded_after_the_first_import_and_reported(self):
        from fcmacc import report
        self.refresh()
        self.assertEqual(sitekb.recent_changes(self.conn), [])                 # first import is not news
        self.pages["https://example.test/faq/"] = FAQ.replace("1回限り", "2回まで")
        del self.pages["https://example.test/events/a/"]
        self.pages["https://example.test/"] = TOP.replace('<a href="/events/a/">A</a>', '<a href="/new/">N</a>')
        self.pages["https://example.test/new/"] = "<html><head><title>新ページ</title></head><body><main>x</main></body></html>"
        self.refresh()
        got = {(c["change"], c["url"].rsplit("/", 2)[-2]) for c in sitekb.recent_changes(self.conn)}
        self.assertTrue({("changed", "faq"), ("added", "new"), ("removed", "a")} <= got)
        text, _ = report.daily(self.conn)
        self.assertIn("## 公式サイトの更新", text)
        self.assertIn("[更新] FAQ", text)
        self.assertIn("[削除]", text)

if __name__ == "__main__":
    unittest.main()
