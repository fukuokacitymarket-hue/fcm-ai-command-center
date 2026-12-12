"""Phase 2: quota breaker, unattended worker, morning report. No real AI calls."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import adapters, breaker, db, paths, report, tasks, usage, worker  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo

FUTURE = time.time() + 86400


def git(cwd, *args):
    subprocess.run(["git"] + list(args), cwd=str(cwd), check=True, capture_output=True)


def git_out(cwd, *args):
    return subprocess.run(["git"] + list(args), cwd=str(cwd), check=True, capture_output=True, text=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-worker-"))
        self.saved = (paths.ROOT, paths.DATA_DIR, paths.RECORDS_DIR, adapters.run, adapters.claude_auth,
                      usage.codex_latest_rate_limits)
        repo = self.tmp / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "t@example.invalid")
        git(repo, "config", "user.name", "test")
        (repo / "README.md").write_text("x\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        paths.ROOT, paths.DATA_DIR, paths.RECORDS_DIR = repo, self.tmp / "data", self.tmp / "records"
        self.conn = db.open_db(str(self.tmp / "t.db"))
        adapters.claude_auth = lambda: (True, "claude.ai")
        self.saved_avail = adapters.available_agents
        adapters.available_agents = lambda: {"claude": {"installed": True}, "codex": {"installed": True},
                                             "gemini": {"installed": False}, "local": {"installed": None}}
        self.rl = {"used_percent": 10.0, "resets_at": FUTURE}
        usage.codex_latest_rate_limits = lambda *a, **k: self.rl
        self.calls = []
        self.prompts = []

    def tearDown(self):
        (paths.ROOT, paths.DATA_DIR, paths.RECORDS_DIR, adapters.run, adapters.claude_auth,
         usage.codex_latest_rate_limits) = self.saved
        adapters.available_agents = self.saved_avail

    def fake(self, exec_text="やったこと：ファイル追加／検証：OK／未解決：なし", verdict=True, fail=None):
        def run(conn, agent, prompt, model=None, effort=None, cwd=None, task_id=None, live=False, timeout=0,
                actor="", extra_args=None, sandbox=None, permission_mode=None, codex_out=None):
            reviewing = "レビュー" in prompt.splitlines()[0]
            self.calls.append((agent, "review" if reviewing else "exec", sandbox, permission_mode, extra_args))
            self.prompts.append(prompt)
            if fail:
                return {"returncode": 1, "stdout": json.dumps({"is_error": True, "result": fail}), "stderr": ""}
            if reviewing:
                text = json.dumps({"accept": verdict, "notes": "テストが足りない" if not verdict else "良い"})
            else:
                (Path(cwd) / "out.txt").write_text("work\n")
                text = exec_text
            if agent == "codex":
                Path(codex_out).write_text(text, encoding="utf-8")
                return {"returncode": 0, "stdout": "", "stderr": ""}
            return {"returncode": 0, "stdout": json.dumps({"result": text}), "stderr": ""}
        adapters.run = run


class TestBreaker(Base):
    def test_codex_opens_until_reset_and_closes_after(self):
        budget = usage.load_budget()
        now = time.time()
        self.assertTrue(breaker.codex_decision({"used_percent": 100, "resets_at": now + 60}, budget, now)[0])
        self.assertFalse(breaker.codex_decision({"used_percent": 100, "resets_at": now - 60}, budget, now)[0])
        self.assertFalse(breaker.codex_decision({"used_percent": 50, "resets_at": now + 60}, budget, now)[0])
        self.rl = {"used_percent": 100.0, "resets_at": now + 3600}
        breaker.refresh(self.conn, now=now, rl=self.rl)
        self.assertEqual(breaker.quota_view(self.conn, now=now, rl=self.rl)["codex"], 100.0)
        breaker.refresh(self.conn, now=now + 7200, rl=self.rl)
        self.assertFalse(breaker.is_open(self.conn, "codex", now + 7200))

    def test_codex_used_for_routing(self):                                      # #37
        now = time.time()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))   # noqa: E731
        self.assertIsNone(breaker.codex_used(None, now))
        self.assertEqual(breaker.codex_used(None, now, unknown_as_full=True), 100.0)
        self.assertEqual(breaker.codex_used({"used_percent": 99, "resets_at": now - 1}, now, True), 0.0)  # reset
        old = {"used_percent": 70, "resets_at": now + 86400, "timestamp": iso(now - 7 * 3600)}
        self.assertEqual(breaker.codex_used(old, now), 70)                    # interactive views keep the figure
        self.assertEqual(breaker.codex_used(old, now, True), 100.0)           # stale and high: not trusted
        self.assertEqual(breaker.codex_used(dict(old, used_percent=30), now, True), 30)    # stale but low
        self.assertEqual(breaker.codex_used(dict(old, timestamp=iso(now - 600)), now, True), 70)  # fresh
        self.assertEqual(breaker.codex_used(dict(old, timestamp="?"), now, True), 100.0)          # age unknown
        self.assertEqual(breaker.codex_used(dict(old, timestamp="?", used_percent=10), now, True), 10)

    def test_codex_use_is_read_again_between_reviews(self):                   # #37
        a = tasks.add(self.conn, "一つ目", "")
        b = tasks.add(self.conn, "二つ目", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=2)                       # both executed by claude
        self.assertEqual([tasks.get(self.conn, t)["status"] for t in (a, b)], ["review", "review"])
        inner = adapters.run

        def run(*args, **kw):
            res = inner(*args, **kw)
            self.rl = {"used_percent": 99.0, "resets_at": FUTURE}          # the first review spends the rest
            return res
        adapters.run = run
        out = worker.run(self.conn, live=True, max_tasks=0)
        reviews = [s["review"] for s in out["steps"] if "review" in s]
        self.assertEqual(reviews[1], "waiting")
        self.assertEqual(sum(1 for c in self.calls if c[1] == "review"), 1)

    def test_error_after_the_task_was_set_aside_keeps_its_state(self):        # #41 (review)
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        saved = worker.commit_all

        def boom(path, message):
            tasks.block_for_approval(self.conn, tid, "worker", "x", "y")   # set aside, then an error
            raise RuntimeError("boom")
        worker.commit_all = boom
        try:
            out = worker.run(self.conn, live=True, max_tasks=1)
        finally:
            worker.commit_all = saved
        self.assertEqual([s["result"] for s in out["steps"] if "result" in s], ["failed"])
        self.assertEqual(tasks.get(self.conn, tid)["status"], "blocked_approval")

    def test_a_diff_cut_for_the_reviewer_is_not_passed_automatically(self):   # #43
        tid = tasks.add(self.conn, "大きな変更", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)                       # exec -> review
        saved = worker.DIFF_CHARS
        worker.DIFF_CHARS = 5
        try:
            out = worker.run(self.conn, live=True, max_tasks=1)
            out2 = worker.run(self.conn, live=True, max_tasks=1)
        finally:
            worker.DIFF_CHARS = saved
        self.assertEqual([s["review"] for s in out["steps"] + out2["steps"] if "review" in s], ["too-large"] * 2)
        self.assertNotIn("review", [c[1] for c in self.calls])              # no AI saw a partial diff
        t = tasks.get(self.conn, tid)
        self.assertEqual(t["status"], "review")
        self.assertIn(worker.TOO_LARGE_MARK, t["merge_note"])
        self.assertEqual(len([e for e in self.conn.execute(
            "SELECT id FROM events WHERE kind='task.review_too_large'")]), 1)   # logged once, not every night
        self.assertIn(worker.TOO_LARGE_MARK, report.daily(self.conn)[0])
        self.assertEqual([s["review"] for s in worker.run(self.conn, live=True, max_tasks=1)["steps"]
                          if "review" in s], ["accepted"])                  # small enough again: reviewed as usual

    def test_one_review_does_not_stop_the_others(self):                       # #36
        a = tasks.add(self.conn, "一つ目", "")
        b = tasks.add(self.conn, "二つ目", "")
        m = tasks.add(self.conn, "Muse 担当", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=2)                       # a, b -> review by codex
        self.conn.execute("UPDATE tasks SET status='review', reviewer='muse' WHERE id=?", (m,))
        inner, seen = adapters.run, []

        def run(*args, **kw):
            seen.append(kw.get("task_id"))
            if len(seen) == 1:
                raise RuntimeError("boom")                                  # the first review crashes
            return inner(*args, **kw)
        adapters.run = run
        out = worker.run(self.conn, live=True, max_tasks=1)
        reviews = {s["task"]: s["review"] for s in out["steps"] if "review" in s}
        self.assertTrue(reviews[a].startswith("error: boom"))
        self.assertEqual(reviews[b], "accepted")
        self.assertEqual(reviews[m], "external")                            # no CLI: left for `review import`
        self.assertEqual(tasks.get(self.conn, a)["status"], "review")       # retried next run
        self.assertEqual(tasks.get(self.conn, m)["status"], "review")

    def test_no_codex_record_means_no_work_for_codex(self):                   # #37
        self.rl = None
        tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)
        out = worker.run(self.conn, live=True, max_tasks=0)
        self.assertEqual([s["review"] for s in out["steps"] if "review" in s], ["waiting"])
        self.assertNotIn("codex", [c[0] for c in self.calls])

    def test_claude_cooldown_doubles_and_classify(self):
        now = time.time()
        u1 = breaker.trip(self.conn, "claude", "x", now=now)
        u2 = breaker.trip(self.conn, "claude", "x", now=now)
        self.assertAlmostEqual(u2 - now, 2 * (u1 - now), delta=1)
        self.assertEqual(breaker.classify_failure("Claude usage limit reached, resets 5pm"), "quota")
        self.assertEqual(breaker.classify_failure("Not logged in · Please run /login"), "auth")
        self.assertEqual(breaker.classify_failure("Please set an Auth method in your settings.json"), "auth")
        self.assertIsNone(breaker.classify_failure("SyntaxError"))

    def test_classify_reads_the_structured_result_first(self):                # #46
        c = breaker.classify_result
        j = lambda d: json.dumps(d)
        # the agent's own answer talks about quota / 401: not a quota or auth failure
        self.assertIsNone(c({"stdout": j({"is_error": False, "result": "quota の計算と 401 の扱いを直した"}),
                             "stderr": ""}))
        self.assertIsNone(c({"stdout": "\n".join([j({"type": "item.completed", "item": {
            "type": "agent_message", "text": "rate limit handling and 429 retry added"}}),
            j({"type": "turn.failed", "error": {"message": "sandbox denied write"}})]), "stderr": ""}))
        # real failures, from the error fields
        self.assertEqual(c({"stdout": j({"is_error": True, "result": "Claude AI usage limit reached|1797000000"}),
                            "stderr": ""}), "quota")
        self.assertEqual(c({"stdout": j({"is_error": True, "subtype": "error_during_execution",
                                         "api_error_status": 401, "result": "x"}), "stderr": ""}), "auth")
        self.assertEqual(c({"stdout": j({"error": {"code": 429, "message": "Resource exhausted"}}),
                            "stderr": ""}), "quota")                         # gemini
        self.assertEqual(c({"stdout": j({"type": "error", "message": "You've hit your usage limit"}),
                            "stderr": ""}), "quota")                         # codex --json event
        self.assertEqual(c({"stdout": j({"is_error": False, "result": "done"}),
                            "stderr": "Not logged in · Please run /login"}), "auth")   # stderr still counts
        # unstructured output: text matching as before (last resort)
        self.assertEqual(c({"stdout": "Claude usage limit reached", "stderr": ""}), "quota")
        self.assertIsNone(c({"stdout": "Traceback ... KeyError", "stderr": ""}))

    def test_tasks_waiting_forever_on_prerequisites_are_reported(self):      # #46
        a = tasks.add(self.conn, "前提A")
        b = tasks.add(self.conn, "Aを待つ", depends_on=[a])
        c2 = tasks.add(self.conn, "Bを待つ", depends_on=[b])
        d = tasks.add(self.conn, "無い番号を待つ", depends_on=[9999])
        e = tasks.add(self.conn, "普通に待つ", depends_on=[tasks.add(self.conn, "まだ待ち行列")])
        self.conn.execute("UPDATE tasks SET status='failed' WHERE id=?", (a,))
        stuck = {s["id"]: why for s, why in tasks.stuck_on_deps(self.conn)}
        self.assertEqual(set(stuck), {b, c2, d})
        self.assertIn("失敗", stuck[b][0])
        self.assertIn("前提待ち", stuck[c2][0])
        self.assertIn("存在しない", stuck[d][0])
        self.assertNotIn(e, stuck)
        text = report.daily(self.conn)[0]
        self.assertIn("前提が終わらないため待ち続けている", text)
        self.assertIn("#%d Aを待つ" % b, text)
        self.conn.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (a,))
        self.assertIn("取消", dict((s["id"], w) for s, w in tasks.stuck_on_deps(self.conn))[b][0])
        x = tasks.add(self.conn, "循環X")
        y = tasks.add(self.conn, "循環Y", depends_on=[x])
        z = tasks.add(self.conn, "Yを待つ", depends_on=[y])
        self.conn.execute("UPDATE tasks SET depends_on=? WHERE id=?", (json.dumps([y]), x))
        stuck = dict((s["id"], w) for s, w in tasks.stuck_on_deps(self.conn))
        self.assertEqual(stuck[x], ["前提が循環している"])
        self.assertEqual(stuck[y], ["前提が循環している"])
        self.assertIn(z, stuck)
        self.assertNotIn(e, stuck)


class TestWorker(Base):
    def test_full_cycle_exec_then_cross_vendor_review(self):
        tid = tasks.add(self.conn, "READMEに一行足す", "out.txt を作る", task_class="general")
        self.fake()
        out = worker.run(self.conn, live=True, max_tasks=2)
        self.assertEqual(out["steps"][0]["result"], "submitted")
        t = tasks.get(self.conn, tid)
        self.assertEqual((t["status"], t["claimed_by"], t["reviewer"]), ("review", "claude", "codex"))
        exec_call = self.calls[0]
        self.assertEqual(exec_call[3], "acceptEdits")
        log = subprocess.run(["git", "log", "--oneline", "task/%d" % tid], cwd=str(paths.ROOT),
                             capture_output=True, text=True).stdout
        self.assertIn("task #%d" % tid, log)
        out = worker.run(self.conn, live=True)
        self.assertEqual(out["steps"][0], {"task": tid, "review": "accepted"})
        self.assertEqual(tasks.get(self.conn, tid)["status"], "done")
        self.assertEqual(self.calls[-1][:3], ("codex", "review", "read-only"))
        main_log = subprocess.run(["git", "log", "--oneline", "main"], cwd=str(paths.ROOT),
                                  capture_output=True, text=True).stdout
        self.assertNotIn("task #", main_log)  # no remote in this test: nothing merged


class TestAutoMerge(Base):
    def setUp(self):
        super().setUp()
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        git(paths.ROOT, "remote", "add", "origin", str(origin))
        git(paths.ROOT, "push", "-q", "origin", "main")
        self.origin = origin
        self.saved_cfg = worker.load_config
        base = self.saved_cfg()
        self.cfg = dict(base, auto_merge=True, remote="origin", merge_test_cmd=["true"], confine_tests=False)
        worker.load_config = lambda: dict(self.cfg)

    def tearDown(self):
        worker.load_config = self.saved_cfg
        super().tearDown()

    def origin_log(self):
        return subprocess.run(["git", "log", "--oneline", "main"], cwd=str(self.origin),
                              capture_output=True, text=True).stdout

    def test_reviewed_branch_is_merged_pushed_and_checkout_follows(self):
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)          # exec -> review
        out = worker.run(self.conn, live=True, max_tasks=1)    # review accepted -> merge
        self.assertIn({"task": tid, "merge": "merged"}, out["steps"])
        self.assertIn("task #%d" % tid, self.origin_log())
        self.assertTrue((paths.ROOT / "out.txt").exists())     # clean main checkout fast-forwarded
        self.assertIsNotNone(tasks.get(self.conn, tid)["merged_at"])
        self.assertFalse((worker.worktree_root() / ("task-%d" % tid)).exists())
        self.assertNotIn("merge", json.dumps(worker.run(self.conn, live=True, max_tasks=1)["steps"]))  # once

    def merges_of(self, out):
        return [s["merge"] for s in out["steps"] if "merge" in s]

    def test_task_closed_with_done_after_submit_is_not_merged(self):          # #34
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)                       # exec -> review
        tasks.complete(self.conn, tid, "claude:session")                    # skips the review
        self.assertIsNone(tasks.get(self.conn, tid)["reviewer"])            # #41: closed by hand, never merged
        self.assertEqual(self.merges_of(worker.run(self.conn, live=True, max_tasks=1)), [])
        self.assertNotIn("task #%d" % tid, self.origin_log())
        # a 'done' row that still names a reviewer without a review (written around tasks.py) is refused too
        self.conn.execute("UPDATE tasks SET reviewer='codex' WHERE id=?", (tid,))
        self.assertEqual(self.merges_of(worker.run(self.conn, live=True, max_tasks=1)), ["not-reviewed"])
        t = tasks.get(self.conn, tid)
        self.assertEqual(t["status"], "review")
        self.assertIn("レビュー合格の記録が無い", t["merge_note"])
        self.assertNotIn("task #%d" % tid, self.origin_log())
        self.assertEqual(self.merges_of(worker.run(self.conn, live=True, max_tasks=1)), ["merged"])  # reviewed now

    def test_commit_added_after_the_review_is_not_merged_until_reviewed_again(self):   # #34
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)                       # exec -> review
        self.cfg["auto_merge"] = False
        worker.run(self.conn, live=True, max_tasks=1)                       # review accepted, not merged yet
        self.assertEqual(tasks.get(self.conn, tid)["status"], "done")
        wt = worker.worktree_root() / ("task-%d" % tid)
        (wt / "late.txt").write_text("not reviewed\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "late change")
        self.cfg["auto_merge"] = True
        out = worker.run(self.conn, live=True, max_tasks=1)
        self.assertEqual(self.merges_of(out), ["not-reviewed"])
        self.assertIn("コミットが 1 件足された", tasks.get(self.conn, tid)["merge_note"])
        self.assertNotIn("task #%d" % tid, self.origin_log())
        out = worker.run(self.conn, live=True, max_tasks=1)                 # the new head is reviewed, then merged
        self.assertEqual(self.merges_of(out), ["merged"])
        self.assertTrue((paths.ROOT / "late.txt").exists())

    def test_protected_files_wait_for_a_human(self):                            # #38
        tid = tasks.add(self.conn, "設定を変える", "")
        self.fake()
        saved_run = adapters.run

        def run(conn, agent, prompt, *a, **kw):
            res = saved_run(conn, agent, prompt, *a, **kw)
            if "レビュー" not in prompt.splitlines()[0]:
                (Path(kw["cwd"]) / "config").mkdir(exist_ok=True)
                (Path(kw["cwd"]) / "config" / "worker.json").write_text("{}\n")
            return res
        adapters.run = run
        worker.run(self.conn, live=True, max_tasks=1)                       # exec -> review
        self.assertEqual(self.merges_of(worker.run(self.conn, live=True, max_tasks=1)), ["needs-human"])
        self.assertEqual(self.merges_of(worker.run(self.conn, live=True, max_tasks=1)), ["needs-human"])
        reqs = self.conn.execute("SELECT * FROM approvals WHERE task_id=?", (tid,)).fetchall()
        self.assertEqual(len(reqs), 1)                                      # one request per reviewed commit
        self.assertIn("config/worker.json", reqs[0]["reason"])
        self.assertIn("人の承認待ち", tasks.get(self.conn, tid)["merge_note"])
        self.assertEqual(tasks.get(self.conn, tid)["status"], "done")
        self.assertNotIn("task #%d" % tid, self.origin_log())
        with self.assertRaises(PermissionError):
            tasks.decide_approval(self.conn, reqs[0]["id"], True, "claude:session")
        tasks.decide_approval(self.conn, reqs[0]["id"], True, "human:owner")
        self.assertEqual(tasks.get(self.conn, tid)["status"], "done")       # not sent back to the queue
        self.assertEqual(self.merges_of(worker.run(self.conn, live=True, max_tasks=1)), ["merged"])

    def test_moving_a_protected_file_away_is_caught(self):                      # #38 (review)
        (paths.ROOT / "config").mkdir()
        (paths.ROOT / "config" / "worker.json").write_text('{"a": 1}\n')
        git(paths.ROOT, "add", "-A")
        git(paths.ROOT, "commit", "-q", "-m", "config")
        git(paths.ROOT, "branch", "task/99")
        git(paths.ROOT, "checkout", "-q", "task/99")
        git(paths.ROOT, "mv", "config/worker.json", "notes.json")
        git(paths.ROOT, "commit", "-q", "-m", "move")
        git(paths.ROOT, "checkout", "-q", "main")
        tid = tasks.add(self.conn, "移動", "")
        self.assertFalse(worker.human_gate(self.conn, tasks.get(self.conn, tid), "task/99", "main", "t"))
        self.assertIn("config/worker.json", self.conn.execute("SELECT reason FROM approvals").fetchone()[0])

    def test_protected_paths(self):                                             # #38
        from fcmacc import protected
        self.assertEqual(protected.hits(["src/fcmacc/report.py", "docs/08-autonomous-worker.md", "tests/x.py"]), [])
        self.assertEqual(protected.hits([".claude/settings.json", "bin/fcmacc", "config/policy.json", "AGENTS.md",
                                         "src/fcmacc/protected.py", "src/fcmacc/confine.py"]),
                         [".claude/settings.json", "bin/fcmacc", "config/policy.json", "AGENTS.md",
                          "src/fcmacc/protected.py", "src/fcmacc/confine.py"])

    def test_merging_main_into_the_branch_after_the_review_is_allowed(self):   # #34
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)
        self.cfg["auto_merge"] = False
        worker.run(self.conn, live=True, max_tasks=1)
        self.push_from_elsewhere("other.txt", "x\n")
        wt = worker.worktree_root() / ("task-%d" % tid)
        git(wt, "fetch", "-q", "origin", "main")
        git(wt, "merge", "-q", "--no-edit", "origin/main")
        self.assertIsNone(worker.review_gate(self.conn, tid, "task/%d" % tid, mainline=["origin/main"]))
        self.assertIsNotNone(worker.review_gate(self.conn, tid, "task/%d" % tid))   # main's commits count without it

    def push_from_elsewhere(self, name, text):
        """Someone else's commit lands on origin/main."""
        other = self.tmp / ("other-%s" % name.replace("/", "-"))
        git(self.tmp, "clone", "-q", str(self.origin), str(other))
        (other / name).parent.mkdir(parents=True, exist_ok=True)
        (other / name).write_text(text)
        git(other, "add", "-A")
        git(other, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "elsewhere " + name)
        git(other, "push", "-q", "origin", "main")

    def track(self, name, text):
        (paths.ROOT / name).parent.mkdir(parents=True, exist_ok=True)
        (paths.ROOT / name).write_text(text)
        git(paths.ROOT, "add", "-A")
        git(paths.ROOT, "commit", "-q", "-m", "track " + name)
        git(paths.ROOT, "push", "-q", "origin", "main")

    def test_checkout_follows_when_only_records_are_edited(self):
        self.track("records/events/day.jsonl", "a\n")
        self.push_from_elsewhere("new.txt", "x\n")
        (paths.ROOT / "records/events/day.jsonl").write_text("a\nb\n")        # the audit mirror moved on
        self.assertTrue(worker.follow_main("origin", "main"))
        self.assertTrue((paths.ROOT / "new.txt").exists())
        self.assertEqual((paths.ROOT / "records/events/day.jsonl").read_text(), "a\nb\n")   # local edit kept

    def test_checkout_stays_when_other_files_are_edited(self):
        self.track("src.txt", "a\n")
        self.push_from_elsewhere("new.txt", "x\n")
        (paths.ROOT / "src.txt").write_text("someone is editing\n")
        self.assertFalse(worker.follow_main("origin", "main"))
        self.assertFalse((paths.ROOT / "new.txt").exists())

    def test_checkout_stays_when_the_incoming_commit_touches_an_edited_record(self):
        self.track("records/events/day.jsonl", "a\n")
        self.push_from_elsewhere("records/events/day.jsonl", "a\nfrom elsewhere\n")
        (paths.ROOT / "records/events/day.jsonl").write_text("a\nlocal\n")
        self.assertFalse(worker.follow_main("origin", "main"))                 # git refuses; nothing overwritten
        self.assertEqual((paths.ROOT / "records/events/day.jsonl").read_text(), "a\nlocal\n")

    def test_checkout_stays_with_local_commits_not_on_the_remote(self):
        self.push_from_elsewhere("new.txt", "x\n")
        (paths.ROOT / "mine.txt").write_text("m\n")
        git(paths.ROOT, "add", "-A")
        git(paths.ROOT, "commit", "-q", "-m", "local only")
        self.assertFalse(worker.follow_main("origin", "main"))
        self.assertTrue((paths.ROOT / "mine.txt").exists())

    def local_records_commit(self, name, text):
        (paths.ROOT / name).parent.mkdir(parents=True, exist_ok=True)
        (paths.ROOT / name).write_text(text)
        git(paths.ROOT, "add", name)
        git(paths.ROOT, "commit", "-q", "-m", "records " + name)

    def test_records_only_local_commits_are_rebased_onto_the_remote(self):         # #20
        self.track("records/events/day.jsonl", "a\n")
        self.push_from_elsewhere("new.txt", "x\n")
        self.local_records_commit("records/worklog/day.md", "log\n")
        (paths.ROOT / "records/events/day.jsonl").write_text("a\nb\n")        # still being mirrored
        self.assertTrue(worker.follow_main("origin", "main"))
        self.assertTrue((paths.ROOT / "new.txt").exists())
        self.assertEqual((paths.ROOT / "records/worklog/day.md").read_text(), "log\n")   # local commit kept
        self.assertEqual((paths.ROOT / "records/events/day.jsonl").read_text(), "a\nb\n")  # uncommitted edit kept
        self.assertEqual(git_out(paths.ROOT, "rev-list", "--count", "origin/main..HEAD").strip(), "1")
        self.assertNotIn("records/worklog/day.md", git_out(paths.ROOT, "ls-tree", "-r", "--name-only", "origin/main"))

    def test_records_rebase_is_skipped_when_the_incoming_commit_touches_an_edited_record(self):
        self.track("records/events/day.jsonl", "a\n")
        self.push_from_elsewhere("records/events/day.jsonl", "a\nfrom elsewhere\n")
        self.local_records_commit("records/worklog/day.md", "log\n")
        (paths.ROOT / "records/events/day.jsonl").write_text("a\nlocal\n")
        head = git_out(paths.ROOT, "rev-parse", "HEAD")
        self.assertFalse(worker.follow_main("origin", "main"))
        self.assertEqual(git_out(paths.ROOT, "rev-parse", "HEAD"), head)
        self.assertEqual((paths.ROOT / "records/events/day.jsonl").read_text(), "a\nlocal\n")

    def test_conflicting_records_rebase_is_aborted(self):
        self.track("records/worklog/day.md", "a\n")
        self.push_from_elsewhere("records/worklog/day.md", "from elsewhere\n")
        self.local_records_commit("records/worklog/day.md", "local\n")
        head = git_out(paths.ROOT, "rev-parse", "HEAD")
        self.assertFalse(worker.follow_main("origin", "main"))
        self.assertEqual(git_out(paths.ROOT, "rev-parse", "HEAD"), head)                 # back where it was
        self.assertFalse((paths.ROOT / ".git" / "rebase-merge").exists())
        self.assertEqual(git_out(paths.ROOT, "status", "--porcelain").strip(), "")

    def records_ahead_and_behind(self):
        self.track("records/events/day.jsonl", "a\n")
        self.push_from_elsewhere("new.txt", "x\n")
        self.local_records_commit("records/worklog/day.md", "log\n")
        return git_out(paths.ROOT, "rev-parse", "HEAD")

    def follow_problems(self):
        return [r["summary"] for r in self.conn.execute(
            "SELECT summary FROM events WHERE kind='worker.follow_problem' ORDER BY id")]

    def test_records_rebase_that_times_out_is_aborted_and_reported(self):        # #26 (1)
        self.track("records/worklog/day.md", "a\n")
        self.push_from_elsewhere("records/worklog/day.md", "from elsewhere\n")
        self.local_records_commit("records/worklog/day.md", "local\n")
        head = git_out(paths.ROOT, "rev-parse", "HEAD")
        saved = worker._run_rebase

        def stuck(target):                     # the rebase stops half way, then the time limit hits
            subprocess.run(["git", "rebase", "-q", target], cwd=str(paths.ROOT), capture_output=True)
            self.assertTrue((paths.ROOT / ".git" / "rebase-merge").exists())
            raise subprocess.TimeoutExpired("git rebase", worker.REBASE_TIMEOUT)
        worker._run_rebase = stuck
        try:
            self.assertFalse(worker.follow_main("origin", "main", self.conn))
        finally:
            worker._run_rebase = saved
        self.assertFalse((paths.ROOT / ".git" / "rebase-merge").exists())          # no half-done rebase left
        self.assertEqual(git_out(paths.ROOT, "rev-parse", "HEAD"), head)            # back where it was
        self.assertEqual((paths.ROOT / "records/worklog/day.md").read_text(), "local\n")
        self.assertIn("中止して元に戻した", self.follow_problems()[-1])
        self.assertIn("手元のmainで要確認", report.daily(self.conn)[0])

    def test_timeout_whose_abort_does_not_restore_says_so(self):                 # #28
        self.track("records/worklog/day.md", "a\n")
        self.push_from_elsewhere("records/worklog/day.md", "from elsewhere\n")
        self.local_records_commit("records/worklog/day.md", "local\n")
        saved_run, saved_git = worker._run_rebase, worker._git

        def stuck(target):
            subprocess.run(["git", "rebase", "-q", target], cwd=str(paths.ROOT), capture_output=True)
            raise subprocess.TimeoutExpired("git rebase", worker.REBASE_TIMEOUT)

        def abort_does_nothing(args, cwd, check=True):      # as if the abort could not undo it
            if args[:2] == ["rebase", "--abort"]:
                return ""
            return saved_git(args, cwd, check=check)
        worker._run_rebase, worker._git = stuck, abort_does_nothing
        try:
            self.assertFalse(worker.follow_main("origin", "main", self.conn))
        finally:
            worker._run_rebase, worker._git = saved_run, saved_git
            git(paths.ROOT, "rebase", "--abort")
        note = self.follow_problems()[-1]
        self.assertIn("元に戻っていない", note)
        self.assertNotIn("中止して元に戻した", note)
        self.assertIn("途中の状態が残っている", note)
        self.assertIn("要確認", report.daily(self.conn)[0])

    def test_autostash_conflict_is_not_a_success(self):                          # #26 (2)
        self.records_ahead_and_behind()
        saved = worker._unmerged
        worker._unmerged = lambda: ["records/events/day.jsonl"]   # as if the stash came back with conflicts
        try:
            self.assertFalse(worker.follow_main("origin", "main", self.conn))
        finally:
            worker._unmerged = saved
        self.assertIn("autostash", self.follow_problems()[-1])
        self.assertIn("records/events/day.jsonl", self.follow_problems()[-1])
        self.assertIn("stash に残っている", report.daily(self.conn)[0])

    def test_local_merge_commit_is_not_rebased(self):                            # #26 (3)
        self.track("records/events/day.jsonl", "a\n")
        self.push_from_elsewhere("new.txt", "x\n")
        git(paths.ROOT, "checkout", "-q", "-b", "side")
        self.local_records_commit("records/worklog/side.md", "side\n")
        git(paths.ROOT, "checkout", "-q", "main")
        self.local_records_commit("records/worklog/day.md", "log\n")
        git(paths.ROOT, "merge", "-q", "--no-ff", "--no-edit", "side")
        head = git_out(paths.ROOT, "rev-parse", "HEAD")
        self.assertFalse(worker.follow_main("origin", "main", self.conn))
        self.assertEqual(git_out(paths.ROOT, "rev-parse", "HEAD"), head)            # history untouched
        self.assertEqual(self.follow_problems(), [])                                 # left alone, quietly

    def test_failing_tests_after_merge_requeue_on_fresh_main(self):
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        self.cfg["merge_test_cmd"] = ["false"]
        worker.run(self.conn, live=True, max_tasks=1)
        out = worker.run(self.conn, live=True, max_tasks=1)
        self.assertIn({"task": tid, "merge": "tests-failed"}, out["steps"])
        self.assertIn({"task": tid, "result": "submitted"}, out["steps"])   # redone on a fresh branch
        t = tasks.get(self.conn, tid)
        self.assertEqual(t["attempts"], 2)
        self.assertIn("テストが不合格", t["merge_note"])
        self.assertNotIn("task", self.origin_log())

    def test_merge_waits_when_the_test_sandbox_is_unavailable(self):
        from fcmacc import confine
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)                  # exec -> review
        saved = dict(confine._probe)
        confine._probe["ok"] = False
        self.cfg["confine_tests"] = True
        try:
            out = worker.run(self.conn, live=True, max_tasks=1)
        finally:
            confine._probe.clear()
            confine._probe.update(saved)
        self.assertIn({"task": tid, "merge": "no-sandbox"}, out["steps"])
        t = tasks.get(self.conn, tid)
        self.assertIsNone(t["merged_at"])                                # not merged, not pushed
        self.assertEqual(t["attempts"], 1)                               # and not sent back to rework
        self.assertIn("テスト未実行", t["merge_note"])
        self.assertNotIn("task", self.origin_log())

    def conflicting_main(self):
        (paths.ROOT / "out.txt").write_text("someone else\n")   # main changes the same file meanwhile
        git(paths.ROOT, "add", "-A")
        git(paths.ROOT, "commit", "-q", "-m", "other")
        git(paths.ROOT, "push", "-q", "origin", "main")

    def test_conflict_with_newer_main_requeues_when_resolution_is_off(self):
        self.cfg["resolve_conflicts"] = False
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)
        self.conflicting_main()
        out = worker.run(self.conn, live=True, max_tasks=1)
        self.assertIn({"task": tid, "merge": "conflict"}, out["steps"])
        self.assertIn({"task": tid, "result": "submitted"}, out["steps"])
        self.assertIn("衝突", tasks.get(self.conn, tid)["merge_note"])

    def test_conflict_is_resolved_then_reviewed_again_and_merged(self):
        tid = tasks.add(self.conn, "作業", "")
        self.fake()                                    # the fake agent rewrites out.txt: conflict gone
        worker.run(self.conn, live=True, max_tasks=1)  # exec (claude) -> review by codex
        self.conflicting_main()
        out = worker.run(self.conn, live=True, max_tasks=1)
        self.assertIn({"task": tid, "merge": "resolved"}, out["steps"])
        t = tasks.get(self.conn, tid)
        self.assertEqual((t["status"], t["attempts"]), ("review", 1))      # not redone from scratch
        self.assertIn("衝突を解消（claude）", t["merge_note"])
        self.assertIn("衝突しました", self.prompts[-1])
        out = worker.run(self.conn, live=True, max_tasks=1)                 # re-review -> merge
        self.assertIn({"task": tid, "merge": "merged"}, out["steps"])
        self.assertIn("task #%d" % tid, self.origin_log())

    def test_resolved_conflict_without_sandbox_goes_to_review_not_redo(self):
        from fcmacc import confine
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)
        self.conflicting_main()
        saved = dict(confine._probe)
        confine._probe["ok"] = False
        self.cfg["confine_tests"] = True
        try:
            out = worker.run(self.conn, live=True, max_tasks=1)
        finally:
            confine._probe.clear()
            confine._probe.update(saved)
        self.assertIn({"task": tid, "merge": "resolved"}, out["steps"])
        t = tasks.get(self.conn, tid)
        self.assertEqual((t["status"], t["attempts"]), ("review", 1))      # same as merge_one: no redo
        self.assertIn("テスト未実行", t["merge_note"])
        self.assertIsNone(t["merged_at"])
        self.assertNotIn("task", self.origin_log())                        # nothing untested is pushed

    def test_unresolved_conflict_falls_back_to_redo(self):
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=1)
        self.conflicting_main()
        fake = adapters.run

        def lazy(conn, agent, prompt, **kw):           # the resolver leaves the markers in place
            if "衝突しました" in prompt:
                return {"returncode": 0, "stdout": json.dumps({"result": "できませんでした"}), "stderr": ""}
            return fake(conn, agent, prompt, **kw)
        adapters.run = lazy
        out = worker.run(self.conn, live=True, max_tasks=1)
        self.assertIn({"task": tid, "merge": "conflict"}, out["steps"])
        self.assertIn("衝突が残った", tasks.get(self.conn, tid)["merge_note"])
        self.assertEqual(tasks.get(self.conn, tid)["attempts"], 2)

    def test_rejection_requeues_with_notes(self):
        tid = tasks.add(self.conn, "作業", "")
        self.fake(verdict=False)
        worker.run(self.conn, live=True, max_tasks=1)
        # second run reviews (reject) and immediately retries the task with the notes (attempt 2)
        out = worker.run(self.conn, live=True, max_tasks=1)
        self.assertEqual(out["steps"][0]["review"], "rejected")
        self.assertEqual(out["steps"][1]["result"], "submitted")
        self.assertIn("テストが足りない", self.prompts[-1])
        self.assertEqual(tasks.get(self.conn, tid)["attempts"], 2)

    def test_quota_failure_trips_breaker_and_releases(self):
        tid = tasks.add(self.conn, "作業", "")
        self.fake(fail="Claude AI usage limit reached")
        out = worker.run(self.conn, live=True, max_tasks=1)
        self.assertEqual(out["steps"][0]["result"], "deferred")
        t = tasks.get(self.conn, tid)
        self.assertEqual((t["status"], t["attempts"]), ("queued", 0))
        self.assertTrue(breaker.is_open(self.conn, "claude"))

    def test_l2_text_is_parked_and_l2_risk_not_claimed(self):
        a = tasks.add(self.conn, "本番にdeployする", "")
        b = tasks.add(self.conn, "契約変更", "", risk="L2")
        self.fake()
        worker.run(self.conn, live=True, max_tasks=3)
        self.assertEqual(tasks.get(self.conn, a)["status"], "blocked_approval")
        self.assertEqual(tasks.get(self.conn, b)["status"], "queued")
        self.assertEqual(self.calls, [])

    def test_l2_words_in_japanese_and_fewer_false_hits(self):                   # #42
        for text in ["Instagram に投稿する", "有料プランに切り替える", "振込の明細を作る", "ＡＰＩキーを設定ファイルに書く",
                     "古いログをファイル削除する", "本番環境の設定を変える", "メールを送る機能を動かす",
                     "サービスを解約する", "post to Instagram"]:
            self.assertTrue(worker.looks_l2(text), text)
        for text in ["token_count の集計を直す", "POST request のテストを足す", "file permission のチェックを足す",
                     "credit の表示を整える", "テストを足す", "朝の報告の英語を日本語にする", "引数エラーの本文"]:
            self.assertEqual(worker.looks_l2(text), [], text)
        self.assertEqual(worker.looks_l2("Send Email to the owner"), ["send email"])

    def test_needs_approval_marker_blocks(self):
        tid = tasks.add(self.conn, "設定の確認", "")
        self.fake(exec_text="調べた。\nNEEDS_APPROVAL: 既存サイトの設定変更が必要")
        worker.run(self.conn, live=True, max_tasks=1)
        self.assertEqual(tasks.get(self.conn, tid)["status"], "blocked_approval")

    def test_dry_run_changes_nothing(self):
        tid = tasks.add(self.conn, "作業", "")
        self.fake()
        out = worker.run(self.conn, live=False)
        self.assertEqual(out["steps"][0]["plan"]["agent"], "claude")
        self.assertEqual(tasks.get(self.conn, tid)["status"], "queued")
        self.assertEqual(self.calls, [])

    def test_missing_agent_is_excluded(self):
        tid = tasks.add(self.conn, "調べもの", "", task_class="research")
        breaker.trip(self.conn, "claude", "test")
        self.rl = {"used_percent": 100.0, "resets_at": FUTURE}
        self.fake()
        out = worker.run(self.conn, live=True, max_tasks=1)
        # claude stopped, codex over quota, gemini enabled but not installed -> nobody runs it
        self.assertEqual(out["steps"][0]["result"], "deferred")
        self.assertEqual(tasks.get(self.conn, tid)["status"], "queued")
        self.assertEqual(self.calls, [])

    def test_report(self):
        tasks.add(self.conn, "作業", "")
        sent = []
        path, short = report.write_and_notify(self.conn, notifier=lambda t, m: sent.append(m))
        self.assertTrue(path.exists())
        self.assertIn("承認待ち", path.read_text(encoding="utf-8"))
        self.assertEqual(sent, [short])

    def test_report_shows_merged_waiting_and_redone(self):
        now = time.time()
        a = tasks.add(self.conn, "取り込んだ作業", "")
        b = tasks.add(self.conn, "合格した作業", "")
        c = tasks.add(self.conn, "衝突した作業", "")
        self.conn.execute("UPDATE tasks SET status='done', merged_at=?, merge_note='merged 1a2b3c4d5e', updated_at=? "
                          "WHERE id=?", (now, now, a))
        d = tasks.add(self.conn, "解消して再レビュー中の作業", "")
        e = tasks.add(self.conn, "テストで戻った作業", "")
        self.conn.execute("UPDATE tasks SET status='review', merge_note='衝突を解消（claude）：x。再レビュー待ち', "
                          "updated_at=? WHERE id=?", (now, d))
        self.conn.execute("UPDATE tasks SET status='queued', merge_note='取り込み後のテストが不合格：E', updated_at=? "
                          "WHERE id=?", (now, e))
        self.conn.execute("UPDATE tasks SET status='done', reviewer='codex', updated_at=? WHERE id=?", (now, b))
        f = tasks.add(self.conn, "置き換えた作業", "")                  # closed with `task done`, never reviewed
        self.conn.execute("UPDATE tasks SET status='done', updated_at=? WHERE id=?", (now, f))
        self.conn.execute("UPDATE tasks SET status='queued', merge_note='mainと衝突', updated_at=? WHERE id=?", (now, c))
        text, _ = report.daily(self.conn, now=now)
        self.assertIn("mainへ取り込み済み：\n- #%d 取り込んだ作業（コミット 1a2b3c4d5e）" % a, text)
        self.assertIn("取り込み待ち（夜のワーカーがテスト後に取り込む）：\n- #%d 合格した作業" % b, text)
        self.assertIn("取り込めず作り直し：\n- #%d 衝突した作業 — mainと衝突" % c, text)
        self.assertIn("- #%d テストで戻った作業 — 取り込み後のテストが不合格" % e, text)
        self.assertNotIn("解消して再レビュー中の作業 —", text)          # a resolved conflict is not a redo
        self.assertNotIn("置き換えた作業", text.split("取り込み待ち")[1].split("##")[0])   # #29: not waiting
        self.assertIn("完了（done）", text)                                # #29: status words in Japanese
        self.assertNotRegex(text.split("## 実績")[0], r"(?<![（(])\b(done|queued|review) \d+件")

    def test_report_shows_breaker_reasons_in_japanese(self):            # #29
        now = time.time()
        breaker.trip(self.conn, "codex", "Codex weekly usage 100% >= 95% (paid credits beyond 100%)",
                     until=now + 3600, now=now)
        text, _ = report.daily(self.conn, now=now)
        self.assertIn("Codex の週の使用率 100%（停止の基準 95%", text)
        self.assertNotIn("Codex weekly usage", text)
        self.assertTrue(breaker.get(self.conn, "codex")["reason"].startswith("Codex weekly"))   # record unchanged
        self.assertEqual(breaker.reason_ja("quota failure during task #7"), "タスク #7 の実行中に失敗（quota）")
        self.assertEqual(breaker.reason_ja("something new"), "something new")


if __name__ == "__main__":
    unittest.main()
