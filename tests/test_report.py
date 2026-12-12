"""Morning report sections built from the task table and the audit log. No AI calls."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import audit, db, paths, report, tasks  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


class TestReport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-rep-"))
        self.saved = paths.DATA_DIR
        paths.DATA_DIR = self.tmp
        self.conn = db.open_db(str(self.tmp / "t.db"))

    def tearDown(self):
        paths.DATA_DIR = self.saved

    def test_report_shows_held_and_handed_off_tasks(self):
        a = tasks.add(self.conn, "保留した作業", "")
        b = tasks.add(self.conn, "引き継いだ作業", "")
        c = tasks.add(self.conn, "承認待ちの作業", "", risk="L2")
        self.conn.execute("UPDATE tasks SET status='blocked_approval' WHERE id=?", (a,))
        audit.log(self.conn, "autopilot:x", "autopilot.task_blocked", "task #%d set aside: 権限で拒否" % a, task_id=a)
        self.conn.execute("UPDATE tasks SET avoid_agent='claude' WHERE id=?", (b,))
        audit.log(self.conn, "autopilot:x", "autopilot.handoff", "task #%d handed to another agent: 停滞3回" % b, task_id=b)
        tasks.block_for_approval(self.conn, c, "worker", "deploy", "本番")
        text, _ = report.daily(self.conn)
        self.assertIn("- 保留 #%d 保留した作業 — 権限で拒否" % a, text)
        self.assertIn("- 引き継ぎ #%d 引き継いだ作業（claude以外が担当）— 停滞3回" % b, text)
        self.assertNotIn("保留 #%d" % c, text)          # L2 waiting for approval is listed under approvals only

    def test_an_approval_is_decided_once_and_every_decision_is_reported(self):      # #39
        a = tasks.add(self.conn, "本番に出す", "", risk="L2")
        b = tasks.add(self.conn, "消す", "", risk="L2")
        pa = tasks.block_for_approval(self.conn, a, "worker", "deploy", "本番")
        pb = tasks.block_for_approval(self.conn, b, "worker", "delete", "削除")
        tasks.decide_approval(self.conn, pa, True, "human:owner")
        tasks.decide_approval(self.conn, pb, False, "human:someone")
        with self.assertRaises(ValueError):             # a decided one cannot be flipped
            tasks.decide_approval(self.conn, pb, True, "human:owner")
        with self.assertRaises(ValueError):
            tasks.decide_approval(self.conn, pa, False, "human:owner")
        with self.assertRaises(ValueError):
            tasks.decide_approval(self.conn, 999, True, "human:owner")
        self.assertEqual(tasks.get(self.conn, a)["status"], "queued")
        self.assertEqual(tasks.get(self.conn, b)["status"], "cancelled")   # not brought back by the second try
        text, _ = report.daily(self.conn)
        self.assertIn("承認#%d（タスク#%d）deploy：承認（human:owner" % (pa, a), text)
        self.assertIn("承認#%d（タスク#%d）delete：却下（human:someone" % (pb, b), text)



if __name__ == "__main__":
    unittest.main()
