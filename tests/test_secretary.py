"""Secretary brief: context assembly, deadlines window, AI fallback. No real AI calls."""

import datetime
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import db, paths, secretary  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


class TestSecretary(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-sec-"))
        self.saved = paths.DATA_DIR
        paths.DATA_DIR = self.tmp
        self.conn = db.open_db(str(self.tmp / "t.db"))
        self.now = time.mktime((2026, 12, 11, 8, 0, 0, 0, 0, -1))
        for tid, due in (("a", "2026-12-13"), ("b", "2026-12-30"), ("c", "")):
            self.conn.execute("INSERT INTO mail_items(thread_id, sender, subject, category, priority, summary, due, "
                              "processed_at) VALUES (?,?,?,?,?,?,?,?)",
                              (tid, "出店者", "件名" + tid, "要返信", "高", "要約" + tid, due, self.now))

    def tearDown(self):
        paths.DATA_DIR = self.saved

    def test_context_has_only_deadlines_within_7_days(self):
        ctx = secretary.build_context(self.conn, now=self.now)
        self.assertIn("2026-12-13", ctx)
        self.assertNotIn("2026-12-30", ctx)
        self.assertIn("朝の報告", ctx)

    def test_brief_uses_ai_and_falls_back(self):
        seen = []

        def ok(conn, agent, prompt, **kw):
            seen.append((prompt, kw["extra_args"]))
            return {"returncode": 0, "stdout": json.dumps({"result": "今日は12/13の件を最優先に。"})}
        sent = []
        path, used = secretary.write_and_notify(self.conn, "morning", now=self.now, run_fn=ok,
                                                notifier=lambda t, m: sent.append(m))
        self.assertTrue(used)
        self.assertEqual(sent, ["今日は12/13の件を最優先に。"])
        self.assertIn("--strict-mcp-config", seen[0][1])        # no tools for the brief
        self.assertIn("件名a", seen[0][0])
        fail = lambda conn, agent, prompt, **kw: {"returncode": 1, "stdout": ""}
        text, used = secretary.brief(self.conn, "evening", now=self.now, run_fn=fail)
        self.assertFalse(used)
        self.assertIn("期限・予定", text)                       # plain report instead


if __name__ == "__main__":
    unittest.main()
