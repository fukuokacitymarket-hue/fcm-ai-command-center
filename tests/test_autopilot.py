"""Interactive-session autopilot: continue/stop decisions, blocked tasks, hand-off, completion gate."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import audit, autopilot, breaker, db, paths, tasks, usage, worker  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo

CFG = {"verify_cmd": ["true"], "verify_timeout": 60, "max_continuations_per_session": 5, "max_stall": 2,
       "reviewer": "codex", "body_chars": 200}


def git(cwd, *args):
    subprocess.run(["git"] + list(args), cwd=str(cwd), check=True, capture_output=True)


class TestAutopilot(unittest.TestCase):
    def setUp(self):
        self.env = os.environ.pop("FCMACC_NO_AUTOPILOT", None)
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-ap-"))
        self.saved = (paths.ROOT, paths.DATA_DIR, paths.RECORDS_DIR, usage.collect, worker.load_config)
        repo = self.tmp / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "t@example.invalid")
        git(repo, "config", "user.name", "test")
        (repo / "README.md").write_text("x\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        paths.ROOT, paths.DATA_DIR, paths.RECORDS_DIR = repo, self.tmp / "data", self.tmp / "records"
        usage.collect = lambda *a, **k: (None, None, [])
        worker.load_config = lambda: {"base_branch": "main"}
        self.conn = db.open_db(str(self.tmp / "t.db"))
        self.ev = {"session_id": "s1", "last_assistant_message": "途中です"}

    def tearDown(self):
        paths.ROOT, paths.DATA_DIR, paths.RECORDS_DIR, usage.collect, worker.load_config = self.saved
        if self.env is not None:
            os.environ["FCMACC_NO_AUTOPILOT"] = self.env

    def hook(self, **kw):
        return autopilot.stop_hook(self.conn, dict(self.ev, **kw), cfg=CFG, verify=lambda cfg: (True, ""))

    def test_no_goal_lets_session_stop(self):
        tasks.add(self.conn, "a", "")
        self.assertIsNone(self.hook())

    def test_continues_while_progress_then_hands_off_when_stalled(self):
        a = tasks.add(self.conn, "作業A", "本文A")
        autopilot.set_goal(self.conn, "テスト目標")
        out = self.hook()
        self.assertEqual(out["decision"], "block")
        self.assertIn("#%d 作業A" % a, out["reason"])
        (paths.ROOT / "new.txt").write_text("progress\n")       # progress -> keeps going
        self.assertEqual(self.hook()["decision"], "block")
        self.assertEqual(self.hook()["decision"], "block")       # stall 1
        self.assertIsNone(self.hook())                           # stall 2 -> hand-off, stop
        t = tasks.get(self.conn, a)
        self.assertEqual((t["status"], t["avoid_agent"]), ("queued", "claude"))
        self.assertNotIn(a, autopilot.get_goal(self.conn)["tasks"])

    def test_blocked_marker_sets_task_aside_and_moves_on(self):
        a = tasks.add(self.conn, "作業A", "", priority=60)
        b = tasks.add(self.conn, "作業B", "", priority=50)
        autopilot.set_goal(self.conn, "g")
        out = self.hook(last_assistant_message="BLOCKED: #%d 認証情報が必要" % a)
        self.assertIn("#%d 作業B" % b, out["reason"])
        self.assertEqual(tasks.get(self.conn, a)["status"], "blocked_approval")

    def test_all_blocked_is_not_reported_as_complete(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "g")
        self.assertIsNone(self.hook(last_assistant_message="BLOCKED: #%d 無理" % a))
        kinds = [r[0] for r in self.conn.execute("SELECT summary FROM events WHERE kind='autopilot.goal_cleared'")]
        self.assertTrue(kinds and "set aside" in kinds[-1])

    def test_goal_done_requires_passing_tests(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "g")
        tasks.submit_for_review(self.conn, a, "claude:session", "", "", "codex")
        out = autopilot.stop_hook(self.conn, self.ev, cfg=CFG, verify=lambda cfg: (False, "FAILED (errors=1)"))
        self.assertIn("テストが不合格", out["reason"])
        self.assertIsNone(self.hook())                           # tests pass -> goal cleared, stop
        self.assertIsNone(autopilot.get_goal(self.conn))

    def test_quota_breaker_and_cap_stop(self):
        tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "g")
        breaker.trip(self.conn, "claude", "usage limit")
        self.assertIsNone(self.hook())
        breaker.close(self.conn, "claude")
        n = 0
        while self.hook() is not None:
            (paths.ROOT / ("p%d" % n)).write_text("x")           # keep "progress" so only the cap stops it
            n += 1
            self.assertLess(n, 20)
        self.assertEqual(n, CFG["max_continuations_per_session"])

    def test_unattended_runs_are_never_steered(self):
        tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "g")
        os.environ["FCMACC_NO_AUTOPILOT"] = "1"
        try:
            self.assertIsNone(self.hook())
            self.assertEqual(autopilot.session_context(self.conn, source="compact"), "")
        finally:
            del os.environ["FCMACC_NO_AUTOPILOT"]

    def test_start_submit_goes_to_cross_vendor_review(self):
        a = tasks.add(self.conn, "作業A", "")
        path, branch = autopilot.start_task(self.conn, a, "claude:session")
        self.assertEqual(tasks.get(self.conn, a)["status"], "claimed")
        ok, msg = autopilot.submit_task(self.conn, a, "claude:session", cfg=CFG)
        self.assertFalse(ok)                                     # nothing changed yet
        (path / "f.txt").write_text("done\n")
        failing = dict(CFG, verify_cmd=["false"])
        self.assertFalse(autopilot.submit_task(self.conn, a, "claude:session", cfg=failing)[0])
        ok, msg = autopilot.submit_task(self.conn, a, "claude:session", cfg=CFG)
        self.assertTrue(ok, msg)
        t = tasks.get(self.conn, a)
        self.assertEqual((t["status"], t["reviewer"]), ("review", "codex"))

    def test_context_and_compact_text(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "目標X")
        ctx = autopilot.session_context(self.conn, source="compact")
        self.assertIn("目標X", ctx)
        self.assertIn("#%d" % a, ctx)
        self.assertIn("目標X", autopilot.compact_instructions(self.conn))


if __name__ == "__main__":
    unittest.main()
