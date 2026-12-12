"""Track record per implementing agent, from the audit log. No AI calls."""

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import audit, db, paths, report, tasks  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


class TestTrackRecord(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-rr-"))
        self.saved = paths.DATA_DIR
        paths.DATA_DIR = self.tmp
        self.conn = db.open_db(str(self.tmp / "t.db"))

    def tearDown(self):
        paths.DATA_DIR = self.saved

    def submit(self, tid, who, reviewer="codex"):
        if tasks.get(self.conn, tid)["status"] == "queued":            # #41: submitted from work, not the queue
            self.conn.execute("UPDATE tasks SET status='claimed' WHERE id=?", (tid,))
        tasks.submit_for_review(self.conn, tid, who, "branch", "メモ", reviewer)

    def test_outcomes_count_for_the_last_submitter(self):
        self.assertEqual(report.track_record(self.conn), {})
        a = tasks.add(self.conn, "A", "")
        b = tasks.add(self.conn, "B", "")
        self.submit(a, "claude")
        tasks.review(self.conn, a, "codex", False, "直して")
        self.submit(a, "claude")
        tasks.review(self.conn, a, "codex", True, "良い")
        audit.log(self.conn, "worker", "task.merged", "task #%d merged" % a, task_id=a)
        self.submit(b, "codex", reviewer="claude")
        tasks.fail(self.conn, b, "worker", "conflict")
        rec = report.track_record(self.conn)
        self.assertEqual(rec["claude"], {"提出": 2, "合格": 1, "不合格": 1, "取り込み": 1, "失敗": 0})
        self.assertEqual(rec["codex"], {"提出": 1, "合格": 0, "不合格": 0, "取り込み": 0, "失敗": 1})
        self.assertNotIn("worker", rec)
        text, _ = report.daily(self.conn)
        self.assertIn("## 実績（直近7日、実装担当ごと）\n- claude：提出 2、合格 1、不合格 1、取り込み 1、失敗 0", text)

    def test_old_events_are_left_out(self):
        a = tasks.add(self.conn, "A", "")
        self.submit(a, "claude")
        self.assertEqual(report.track_record(self.conn, now=time.time() + 8 * 86400), {})
        text, _ = report.daily(self.conn, now=time.time() + 8 * 86400)
        self.assertIn("## 実績（直近7日、実装担当ごと）\nなし", text)

    def test_verdict_comes_from_detail_with_fallback_for_old_events(self):
        a = tasks.add(self.conn, "A", "")
        self.submit(a, "claude")
        tasks.review(self.conn, a, "codex", True, "良い")
        row = self.conn.execute("SELECT detail FROM events WHERE kind='task.reviewed'").fetchone()
        self.assertIn('"accept": true', row["detail"])
        b = tasks.add(self.conn, "B", "")
        self.submit(b, "claude")
        # an old-style event (no accept in detail) and one whose summary wording changed
        audit.log(self.conn, "codex", "task.reviewed", "task #%d rejected" % b, task_id=b, detail={"notes": "x"})
        audit.log(self.conn, "codex", "task.reviewed", "task #%d: 判定済み" % b, task_id=b,
                  detail={"notes": "y", "accept": True})
        self.assertEqual(report.track_record(self.conn)["claude"]["合格"], 2)
        self.assertEqual(report.track_record(self.conn)["claude"]["不合格"], 1)


if __name__ == "__main__":
    unittest.main()
