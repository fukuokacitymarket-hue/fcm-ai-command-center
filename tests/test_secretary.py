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

    def test_tonight_plan_lists_up_to_5_tasks_with_times_from_the_schedule(self):
        from fcmacc import breaker, schedule, tasks
        self.assertIn("## 今夜のAIの作業予定\nなし", secretary.tonight_plan(self.conn))
        ids = [tasks.add(self.conn, "作業%d" % i, "", priority=60 - i) for i in range(6)]
        tasks.add(self.conn, "人の承認が要る作業", "", risk="L2", priority=99)
        self.conn.execute("UPDATE tasks SET status='blocked_approval' WHERE risk='L2'")
        self.conn.execute("UPDATE tasks SET status='review', reviewer='codex' WHERE id=?", (ids[1],))
        breaker.trip(self.conn, "codex", "weekly limit")
        plan = secretary.tonight_plan(self.conn)
        self.assertIn("- #%d 作業0（実装待ち）" % ids[0], plan)
        self.assertIn("- #%d 作業1（レビュー待ち・codexの枠切れで保留）" % ids[1], plan)
        self.assertIn("作業4", plan)
        self.assertNotIn("作業5", plan)                       # at most 5, by priority
        self.assertNotIn("人の承認が要る作業", plan)
        self.assertIn("利用枠で停止中：codex", plan)
        self.assertIn("無人作業 00:30・04:00、夜間取り込み 02:15、バックアップ 03:30", plan)
        saved = schedule.JOBS["backup"]
        schedule.JOBS["backup"] = dict(saved, StartCalendarInterval={"Hour": 5, "Minute": 5})
        try:
            self.assertIn("バックアップ 05:05", secretary.tonight_plan(self.conn))   # follows the schedule
        finally:
            schedule.JOBS["backup"] = saved
        self.assertIn("## 今夜のAIの作業予定", secretary.build_context(self.conn))

    def test_renamed_job_does_not_break_the_plan(self):
        from fcmacc import schedule
        saved = dict(schedule.JOBS)
        try:
            schedule.JOBS["backup-v2"] = schedule.JOBS.pop("backup")
            plan = secretary.tonight_plan(self.conn)
            self.assertIn("無人作業 00:30・04:00", plan)
            self.assertNotIn("バックアップ", plan)
            for job in ("worker", "ingest", "backup-v2"):
                schedule.JOBS.pop(job)
            self.assertNotIn("時刻：", secretary.tonight_plan(self.conn))
            self.assertIn("## 今夜のAIの作業予定", secretary.build_context(self.conn))
        finally:
            schedule.JOBS.clear()
            schedule.JOBS.update(saved)


if __name__ == "__main__":
    unittest.main()
