"""Interactive-session autopilot (docs/14): roles, per-session goals, task ownership, Stop-hook decisions.

The ten scenarios required after the 2026-12-12 incident are the test_sNN_* methods.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import audit, autopilot, breaker, db, paths, tasks, usage, worker  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo

CFG = {"verify_cmd": ["true"], "verify_timeout": 60, "max_continuations_per_session": 5,
       "max_continuations_per_day": 80, "max_stall": 2, "max_same_answer": 1, "repeat_similarity": 0.9,
       "max_verify_failures": 2, "reviewer": "codex", "body_chars": 200,
       "confine_tests": False}                       # test_confine.py covers the sandbox itself
MAIN, SIDE, OTHER = "main-session-0001", "side-session-0002", "other-session-0003"


def git(cwd, *args):
    subprocess.run(["git"] + list(args), cwd=str(cwd), check=True, capture_output=True)


class AutopilotCase(unittest.TestCase):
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
        self.db_path = str(self.tmp / "t.db")
        self.conn = db.open_db(self.db_path)
        self.n = 0

    def tearDown(self):
        paths.ROOT, paths.DATA_DIR, paths.RECORDS_DIR, usage.collect, worker.load_config = self.saved
        if self.env is not None:
            os.environ["FCMACC_NO_AUTOPILOT"] = self.env

    def hook(self, sid=MAIN, msg=None, verify=(True, ""), now=None):
        self.n += 1
        ev = {"session_id": sid, "last_assistant_message": msg if msg is not None else "作業報告：" + "".join(chr(0x3042 + (self.n * 7 + i * 3) % 80) for i in range(30))}
        return autopilot.stop_hook(self.conn, ev, cfg=CFG, now=now, verify=lambda cfg: verify)

    def start(self, tid, sid=MAIN, now=None):
        return tasks.claim_for_session(self.conn, tid, "claude:session", sid, now=now)

    def progress(self, tid):
        wt, _ = worker.ensure_worktree(tid, worker.load_config())   # a real git worktree, new untracked file
        (wt / ("p%d.txt" % self.n)).write_text("x")

    def events(self, kind):
        return [r[0] for r in self.conn.execute("SELECT summary FROM events WHERE kind=? ORDER BY id", (kind,))]


class TestScenarios(AutopilotCase):
    def test_s01_side_question_while_main_session_develops(self):
        a = tasks.add(self.conn, "作業A", "本文A")
        autopilot.set_goal(self.conn, "A を仕上げる", [a], MAIN)
        self.start(a)
        self.assertEqual(self.hook(MAIN)["decision"], "block")          # the worker keeps going
        for _ in range(5):                                               # the side chat answers and ends
            self.assertIsNone(self.hook(SIDE, msg="質問への回答です"))
        self.assertIsNone(autopilot.get_session(self.conn, SIDE))        # no role was forced on it
        autopilot.set_role(self.conn, SIDE, "consult")
        self.assertIsNone(self.hook(SIDE))
        with self.assertRaises(ValueError):                              # a consult session cannot get a dev goal
            autopilot.set_goal(self.conn, "g", [a], SIDE)
        continues = [r for r in self.conn.execute("SELECT actor FROM events WHERE kind='autopilot.continue'")]
        self.assertTrue(all(r[0] == "autopilot:" + MAIN[:8] for r in continues))
        ctx = autopilot.session_context(self.conn, source="startup", session_id=SIDE)
        self.assertIn("自動継続なし", ctx)

    def test_s02_two_sessions_cannot_take_the_same_task(self):
        a = tasks.add(self.conn, "作業A", "")
        self.start(a, MAIN)
        with self.assertRaises(tasks.TaskOwned):
            self.start(a, OTHER)
        self.assertEqual(self.start(a, MAIN)[0]["owner_session_id"], MAIN)  # the owner may re-enter
        b = tasks.add(self.conn, "作業B", "")                                # a real race: two connections
        results = []
        gate = threading.Barrier(2)

        def grab(sid):
            c = db.connect(self.db_path)
            gate.wait()
            try:
                tasks.claim_for_session(c, b, "claude:session", sid)
                results.append(("ok", sid))
            except tasks.TaskOwned:
                results.append(("owned", sid))
        th = [threading.Thread(target=grab, args=(s,)) for s in (MAIN, OTHER)]
        [t.start() for t in th]
        [t.join() for t in th]
        self.assertEqual(sorted(r[0] for r in results), ["ok", "owned"])
        self.assertEqual(tasks.get(self.conn, b)["attempts"], 1)
        # the session that lost is not told to continue with the other's task
        loser = OTHER if ("ok", MAIN) in results else MAIN
        autopilot.set_goal(self.conn, "B", [b], loser)
        self.assertIsNone(self.hook(loser))
        self.assertIn("他のセッションが作業中", self.events("autopilot.stop")[-1])

    def test_s03_independent_tasks_run_in_parallel(self):
        a = tasks.add(self.conn, "作業A", "", priority=60)
        b = tasks.add(self.conn, "作業B", "", priority=50)
        autopilot.set_goal(self.conn, "AとB", [a, b], MAIN)
        autopilot.set_goal(self.conn, "AとB", [a, b], OTHER)
        self.start(a, MAIN)
        out = self.hook(OTHER)
        self.assertIn("#%d 作業B" % b, out["reason"])                     # offered the free one, never A
        self.start(b, OTHER)
        self.assertIn("#%d 作業A" % a, self.hook(MAIN)["reason"])
        self.assertIn("所有している", self.hook(OTHER)["reason"])
        self.assertEqual(tasks.get(self.conn, a)["owner_session_id"], MAIN)
        self.assertEqual(tasks.get(self.conn, b)["owner_session_id"], OTHER)

    def test_s04_crashed_session_is_taken_over_with_its_work(self):
        a = tasks.add(self.conn, "作業A", "")
        t0 = time.time()
        self.start(a, MAIN, now=t0)
        path, _ = worker.ensure_worktree(a, worker.load_config())
        (path / "half.txt").write_text("途中まで\n")                     # unsaved work in the worktree
        tasks.set_progress(self.conn, a, "半分まで実装")
        with self.assertRaises(tasks.TaskOwned):                         # alive: no takeover
            self.start(a, OTHER, now=t0 + 60)
        later = t0 + tasks.SESSION_LEASE_SECONDS + 1                     # MAIN died: no heartbeat
        autopilot.set_goal(self.conn, "A", [a], OTHER)
        out = self.hook(OTHER, now=later)
        self.assertIn("task start %d" % a, out["reason"])                # offered for takeover
        t, prev = self.start(a, OTHER, now=later)
        self.assertEqual((prev, t["owner_session_id"], t["progress"]), (MAIN, OTHER, "半分まで実装"))
        path2, _ = autopilot.start_task(self.conn, a, "claude:session", OTHER)
        self.assertEqual((path2 / "half.txt").read_text(), "途中まで\n")  # state restored
        self.assertTrue(self.events("task.takeover"))
        # an expired lease also goes back to the queue for the nightly worker
        b = tasks.add(self.conn, "作業B", "")
        tasks.claim_for_session(self.conn, b, "claude:session", MAIN, lease_seconds=1, now=time.time() - 10)
        tasks.requeue_expired(self.conn)
        self.assertEqual((tasks.get(self.conn, b)["status"], tasks.get(self.conn, b)["owner_session_id"]),
                         ("queued", None))

    def test_s05_quota_limit_stops(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        breaker.trip(self.conn, "claude", "usage limit")
        self.assertIsNone(self.hook())
        self.assertIsNone(self.hook())
        self.assertEqual(len([s for s in self.events("autopilot.stop") if "利用枠" in s]), 1)  # logged once

    def test_s06_open_tasks_blocked_by_dependencies(self):
        a = tasks.add(self.conn, "前提", "")
        b = tasks.add(self.conn, "後続", "", depends_on=[a])
        autopilot.set_goal(self.conn, "後続だけ", [b], MAIN)
        self.assertIsNone(self.hook())
        self.assertIn("依存待ち #%d" % b, self.events("autopilot.stop")[-1])
        with self.assertRaises(ValueError):
            self.start(b)
        tasks.complete(self.conn, a, "codex")
        self.assertEqual(self.hook()["decision"], "block")              # dependency met -> runnable

    def test_s07_no_runnable_task(self):
        a = tasks.add(self.conn, "人の承認が要る", "", risk="L2")
        autopilot.set_goal(self.conn, "L2", [a], MAIN)
        self.assertIsNone(self.hook())                                   # nothing to do: normal end
        self.assertIsNone(autopilot.get_goal(self.conn, MAIN))
        with self.assertRaises(ValueError):                              # a goal with no tasks is refused
            autopilot.set_goal(self.conn, "g", [], MAIN)
        self.assertIsNone(self.hook(sid="never-registered"))

    def test_s08_same_answer_repeated(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        self.start(a)
        self.progress(a)
        self.assertEqual(self.hook(msg="#%d には手を付けません。別の会話が作業中です。" % a)["decision"], "block")
        self.progress(a)                                                 # even with "progress"
        self.assertIsNone(self.hook(msg="#%d には手を付けません。別の会話が作業中です。" % a))
        self.assertIn("同じ内容", self.events("autopilot.stop")[-1])

    def test_s09_user_stops_explicitly(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        self.start(a)
        autopilot.prompt_hook(self.conn, {"session_id": MAIN, "prompt": "この件の背景を止めてから教えて"})
        self.assertEqual(self.hook()["decision"], "block")              # a long prompt is not a stop
        autopilot.prompt_hook(self.conn, {"session_id": MAIN, "prompt": "止めて"})
        self.assertIsNone(self.hook())
        self.assertIsNone(autopilot.get_goal(self.conn, MAIN))
        self.assertEqual(tasks.get(self.conn, a)["status"], "queued")   # released, worktree kept
        b = tasks.add(self.conn, "作業B", "")
        autopilot.set_goal(self.conn, "B", [b], OTHER)
        self.assertEqual(autopilot.request_stop(self.conn, everyone=True), 1)
        self.assertIsNone(self.hook(OTHER))

    def test_session_end_releases_owned_tasks(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        self.start(a)
        tasks.set_progress(self.conn, a, "途中まで")
        self.assertEqual(autopilot.session_end_hook(self.conn, {"session_id": OTHER}), 0)
        self.assertEqual(tasks.get(self.conn, a)["status"], "claimed")
        self.assertEqual(autopilot.session_end_hook(self.conn, {"session_id": MAIN}), 1)
        t = tasks.get(self.conn, a)
        self.assertEqual((t["status"], t["owner_session_id"]), ("queued", None))
        self.assertTrue(t["progress"])                                   # progress kept

    def test_prompt_resets_same_counter(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        self.start(a)
        self.progress(a)
        same = "#%d の実装を続けます。テストを足して、レビューに出します。" % a
        self.assertEqual(self.hook(msg=same)["decision"], "block")
        self.progress(a)
        autopilot.prompt_hook(self.conn, {"session_id": MAIN, "prompt": "状況は？"})
        st = autopilot.get_session(self.conn, MAIN)["state"]
        self.assertEqual((st.get("same"), st.get("last_msg")), (0, ""))
        self.assertEqual(self.hook(msg=same)["decision"], "block")     # answering the owner the same way is not idling
        self.progress(a)
        self.assertIsNone(self.hook(msg=same))                          # but saying it again unprompted is

    def test_session_end_leaves_a_task_taken_over_by_another_session(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        autopilot.set_goal(self.conn, "A", [a], OTHER)
        self.start(a, now=time.time() - 3 * 3600)                       # MAIN's lease ran out long ago
        self.start(a, sid=OTHER)                                         # OTHER took it over
        self.assertEqual(autopilot.session_end_hook(self.conn, {"session_id": MAIN}), 0)
        self.assertEqual(tasks.get(self.conn, a)["owner_session_id"], OTHER)
        self.assertEqual(autopilot.session_end_hook(self.conn, {"session_id": "never-registered"}), 0)

    def test_s10_all_tasks_complete(self):
        a = tasks.add(self.conn, "作業A", "")
        b = tasks.add(self.conn, "作業B", "")
        autopilot.set_goal(self.conn, "AとB", [a, b], MAIN)
        tasks.claim_for_session(self.conn, a, "claude:session", MAIN)
        tasks.submit_for_review(self.conn, a, "claude:session", "", "", "codex")
        tasks.complete(self.conn, b, "claude:session")
        out = self.hook(verify=(False, "FAILED (errors=1)"))
        self.assertIn("テストが不合格", out["reason"])
        self.assertIsNone(self.hook(verify=(True, "")))                  # tests pass -> goal cleared, stop
        self.assertIsNone(autopilot.get_goal(self.conn, MAIN))
        self.assertIn("goal complete", self.events("autopilot.goal_cleared")[-1])


class TestMechanics(AutopilotCase):
    def test_progress_is_only_this_sessions_work(self):
        a = tasks.add(self.conn, "作業A", "")
        b = tasks.add(self.conn, "作業B", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        self.start(b, OTHER)
        self.assertEqual(self.hook()["decision"], "block")
        self.progress(b)                                                 # someone else's edits
        self.assertEqual(self.hook()["decision"], "block")               # stall 1
        self.progress(b)
        self.assertIsNone(self.hook())                                   # stall 2 -> stop (not owned: no hand-off)
        self.assertEqual(tasks.get(self.conn, a)["status"], "queued")

    def test_owned_task_without_progress_is_handed_off(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        self.start(a)
        self.progress(a)
        self.assertEqual(self.hook()["decision"], "block")
        self.progress(a)
        self.assertEqual(self.hook()["decision"], "block")
        self.assertEqual(self.hook()["decision"], "block")               # stall 1
        self.assertIsNone(self.hook())                                   # stall 2 -> hand-off
        t = tasks.get(self.conn, a)
        self.assertEqual((t["status"], t["avoid_agent"], t["owner_session_id"]), ("queued", "claude", None))

    def test_blocked_marker_sets_task_aside_and_moves_on(self):
        a = tasks.add(self.conn, "作業A", "", priority=60)
        b = tasks.add(self.conn, "作業B", "", priority=50)
        autopilot.set_goal(self.conn, "g", [a, b], MAIN)
        out = self.hook(msg="BLOCKED: #%d 認証情報が必要" % a)
        self.assertIn("#%d 作業B" % b, out["reason"])
        self.assertEqual(tasks.get(self.conn, a)["status"], "blocked_approval")
        self.assertIsNone(self.hook(msg="BLOCKED: #%d 無理" % b))         # all set aside: not "complete"
        self.assertIn("set aside", self.events("autopilot.goal_cleared")[-1])

    def test_a_task_set_aside_with_blocked_can_be_resumed(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "g", [a], MAIN)
        self.hook(msg="BLOCKED: #%d 設定の差し替え待ち" % a)
        self.assertEqual(tasks.get(self.conn, a)["status"], "blocked_approval")
        tasks.resume(self.conn, a, "claude:session", "設定が入った")
        t = tasks.get(self.conn, a)
        self.assertEqual((t["status"], t["owner_session_id"]), ("queued", None))
        self.assertIn("設定が入った", self.events("task.resume")[-1])
        with self.assertRaises(ValueError):                              # only a task that is set aside
            tasks.resume(self.conn, a, "claude:session")

    def test_resume_leaves_pending_approvals_and_l2_to_a_human(self):
        a = tasks.add(self.conn, "送信", "")
        aid = tasks.block_for_approval(self.conn, a, "claude", "send", "外部送信")
        with self.assertRaises(ValueError) as cm:
            tasks.resume(self.conn, a, "claude:session")
        self.assertIn("approval approve %d" % aid, str(cm.exception))
        self.assertEqual(tasks.get(self.conn, a)["status"], "blocked_approval")
        b = tasks.add(self.conn, "本番", "", risk="L2")
        self.conn.execute("UPDATE tasks SET status='blocked_approval' WHERE id=?", (b,))
        with self.assertRaises(PermissionError):
            tasks.resume(self.conn, b, "claude:session")
        tasks.resume(self.conn, b, "human:owner")
        self.assertEqual(tasks.get(self.conn, b)["status"], "queued")

    def test_session_and_daily_caps(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "A", [a], MAIN)
        self.start(a)
        n = 0
        while True:
            self.progress(a)
            if self.hook() is None:
                break
            n += 1
            self.assertLess(n, 20)
        self.assertEqual(n, CFG["max_continuations_per_session"])
        autopilot.set_goal(self.conn, "A", [a], OTHER)
        autopilot._meta_set(self.conn, autopilot.DAILY_KEY, {"date": time.strftime("%Y-%m-%d"), "count": 80})
        self.assertIsNone(self.hook(OTHER))

    def test_unattended_runs_are_never_steered(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_goal(self.conn, "g", [a], MAIN)
        os.environ["FCMACC_NO_AUTOPILOT"] = "1"
        try:
            self.assertIsNone(self.hook())
            self.assertEqual(autopilot.session_context(self.conn, source="compact", session_id=MAIN), "")
        finally:
            del os.environ["FCMACC_NO_AUTOPILOT"]

    def test_heartbeat_renews_only_own_leases(self):
        a = tasks.add(self.conn, "作業A", "")
        b = tasks.add(self.conn, "作業B", "")
        autopilot.set_role(self.conn, MAIN, "worker")
        t0 = time.time() - 3600
        self.start(a, MAIN, now=t0)
        self.start(b, OTHER, now=t0)
        autopilot.heartbeat_hook(self.conn, {"session_id": MAIN}, min_interval=0)
        self.assertGreater(tasks.get(self.conn, a)["lease_until"], time.time())
        self.assertLess(tasks.get(self.conn, b)["lease_until"], time.time())

    def test_start_submit_goes_to_cross_vendor_review(self):
        a = tasks.add(self.conn, "作業A", "")
        path, branch = autopilot.start_task(self.conn, a, "claude:session", MAIN)
        self.assertEqual(tasks.get(self.conn, a)["owner_session_id"], MAIN)
        with self.assertRaises(tasks.TaskOwned):
            autopilot.submit_task(self.conn, a, "claude:session", cfg=CFG, session_id=OTHER)
        ok, msg = autopilot.submit_task(self.conn, a, "claude:session", cfg=CFG, session_id=MAIN)
        self.assertFalse(ok)                                             # nothing changed yet
        (path / "f.txt").write_text("done\n")
        self.assertFalse(autopilot.submit_task(self.conn, a, "claude:session", cfg=dict(CFG, verify_cmd=["false"]),
                                               session_id=MAIN)[0])
        ok, msg = autopilot.submit_task(self.conn, a, "claude:session", cfg=CFG, session_id=MAIN)
        self.assertTrue(ok, msg)
        t = tasks.get(self.conn, a)
        self.assertEqual((t["status"], t["reviewer"], t["owner_session_id"]), ("review", "codex", None))

    def test_context_and_compact_text(self):
        a = tasks.add(self.conn, "作業A", "")
        autopilot.set_project_goal(self.conn, "無人で開発が回る")
        autopilot.set_goal(self.conn, "目標X", [a], MAIN)
        ctx = autopilot.session_context(self.conn, source="compact", session_id=MAIN)
        self.assertIn("目標X", ctx)
        self.assertIn("#%d" % a, ctx)
        self.assertIn("無人で開発が回る", autopilot.session_context(self.conn, session_id=SIDE))
        self.assertNotIn("目標X", autopilot.session_context(self.conn, session_id=SIDE))
        self.assertIn("目標X", autopilot.compact_instructions(self.conn, MAIN))

    def test_requeue_does_not_undo_a_takeover_that_won_the_race(self):
        a = tasks.add(self.conn, "作業A", "")
        tasks.claim_for_session(self.conn, a, "claude:session", MAIN, lease_seconds=1, now=time.time() - 10)
        other = db.connect(self.db_path)
        real = self.conn

        class Racy:                     # OTHER takes the task over between requeue's SELECT and UPDATE
            raced = False

            def execute(self, sql, params=()):
                if sql.startswith("UPDATE tasks SET status=?") and not Racy.raced:
                    Racy.raced = True
                    tasks.claim_for_session(other, a, "claude:session", OTHER)
                return real.execute(sql, params)
        self.assertEqual(tasks.requeue_expired(Racy()), 0)
        t = tasks.get(self.conn, a)
        self.assertEqual((t["status"], t["owner_session_id"]), ("claimed", OTHER))

    def test_cli_goal_and_session_commands_without_a_goal(self):
        from fcmacc import cli
        import contextlib
        import io
        os.environ["FCMACC_SESSION_ID"] = "cli-session"
        saved_db = paths.DB_PATH
        paths.DB_PATH = Path(self.db_path)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["goal", "status"])
                cli.main(["session", "show"])
                cli.main(["goal", "clear"])
            self.assertIn("会話 cli-session にゴールはありません", out.getvalue())
            self.assertIn("には役割がありません（相談）", out.getvalue())
        finally:
            del os.environ["FCMACC_SESSION_ID"]
            paths.DB_PATH = saved_db

    def test_cli_start_on_a_task_that_is_not_open_says_why(self):
        from fcmacc import cli
        import contextlib
        import io
        a = tasks.add(self.conn, "作業A", "")
        self.conn.execute("UPDATE tasks SET status='blocked_approval' WHERE id=?", (a,))
        saved_db = paths.DB_PATH
        paths.DB_PATH = Path(self.db_path)
        try:
            for tid, expect in ((a, "approval list"), (9999, "タスク #9999 はありません")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                    cli.main(["task", "start", str(tid), "--session", MAIN])
                self.assertEqual(cm.exception.code, 3)
                self.assertIn("開始できません：", out.getvalue())
                self.assertIn(expect, out.getvalue())
        finally:
            paths.DB_PATH = saved_db

    def test_status_words_are_japanese_with_the_raw_value(self):
        self.assertEqual(tasks.status_ja("review"), "レビュー待ち（review）")
        self.assertEqual(tasks.status_ja("blocked_approval"), "保留・承認待ち（blocked_approval）")
        self.assertEqual(tasks.status_ja("something_new"), "something_new")       # unknown: as is

    def test_cli_results_and_refusals_are_japanese(self):
        from fcmacc import cli
        import contextlib
        import io
        saved_db = paths.DB_PATH
        paths.DB_PATH = Path(self.db_path)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["task", "add", "日本語化の確認"])
            tid = int(out.getvalue().split("#")[1].split()[0])
            self.assertEqual(out.getvalue().strip(), "タスク #%d を積みました" % tid)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                cli.main(["task", "resume", str(tid)])                        # queued: nothing to resume
            self.assertEqual(cm.exception.code, 3)
            self.assertEqual(out.getvalue().strip(),
                             "戻せません：タスク #%d は保留ではありません（状態：待ち行列（queued））。" % tid)
            self.conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                cli.main(["task", "start", str(tid), "--session", MAIN])
            self.assertIn("開いていません（状態：レビュー待ち（review））", out.getvalue())
            self.assertIn("別ベンダーのレビュー待ちです", out.getvalue())
            self.assertNotRegex(out.getvalue(), r"NOT |Waiting|is not open")
        finally:
            paths.DB_PATH = saved_db

    def test_ownership_view(self):
        a = tasks.add(self.conn, "作業A", "")
        self.start(a)
        r = self.conn.execute("SELECT * FROM task_ownership WHERE task_id=?", (a,)).fetchone()
        self.assertEqual((r["owner_session_id"], r["worker_id"], r["status"], r["retry_count"]),
                         (MAIN, "claude:session", "claimed", 1))
        for col in ("claimed_at", "heartbeat_at", "lease_expires_at", "progress", "dependencies"):
            self.assertIn(col, r.keys())


if __name__ == "__main__":
    unittest.main()
