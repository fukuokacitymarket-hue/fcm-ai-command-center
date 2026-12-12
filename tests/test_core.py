"""Core tests. Run: python3 -m unittest discover -s tests"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="fcmacc-test-")
os.environ["FCMACC_DATA"] = TMP
os.environ["FCMACC_DB"] = os.path.join(TMP, "t.db")
os.environ["FCMACC_BACKUPS"] = os.path.join(TMP, "bk")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import adapters, audit, db, memory, paths, router, tasks, usage  # noqa: E402
from fcmacc.redact import redact  # noqa: E402

paths.RECORDS_DIR = Path(TMP) / "records"  # keep test events out of the repo


def fresh():
    p = os.path.join(TMP, "t-%f.db" % time.time())
    return db.open_db(p)


class TestRedact(unittest.TestCase):
    def test_masks_keys(self):
        s = "key sk-ant-abcdefghijklmnopqrstuv and ghp_abcdefghijklmnopqrstuvwxyz123 password=hunter2 card 4111 1111 1111 1111"
        r = redact(s)
        for leak in ["sk-ant-abc", "ghp_abc", "hunter2", "4111 1111"]:
            self.assertNotIn(leak, r)

    def test_masks_aws_access_key_id(self):
        # AWS公式ドキュメントのサンプル値（実在の鍵ではない）
        for key in ["AKIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE"]:
            r = redact(f"aws id {key} end")
            self.assertNotIn(key, r)
            self.assertIn("<REDACTED>", r)
        for keep in ["AKIAIOSFODNN7EXAMP", "ASIA1234", "ASIAN markets", "Asia pacific", "AKIAIOSFODNN7EXAMPLEX"]:
            self.assertEqual(redact(keep), keep)

    def test_plain_text_unchanged(self):
        self.assertEqual(redact("FCMサイトのレビュー"), "FCMサイトのレビュー")

    def test_leaks_found_by_the_audit_are_masked(self):                     # #35 (independent audit)
        cases = {
            '{"password": "hunter2 pass"}': "hunter2",                        # quoted key and value with a space
            "{'api_key': 'abcd1234'}": "abcd1234",
            "git clone https://alice:s3cr3tpw@github.com/x/y": "s3cr3tpw",
            "Authorization: Basic dXNlcjpwYXNzd29yZA==": "dXNlcjpwYXNz",
            "aws_secret_access_key = wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY": "wJalrXUtnFEMI",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAabc\nMIIEow": "MIIEowIBAAKC",   # cut before END
            "パスワード：hunter2": "hunter2",
            "暗証番号: 1234": "1234",
            "マイナンバー：123412341234": "123412341234",
            "番号は 1234-5678-9012 です": "1234-5678-9012",
            "DB_PASSWORD=hunter2x": "hunter2x",                                # prefixed key (review)
            "export MY-APP_API_KEY: abcdef99": "abcdef99",
            "https://abcdefghij0123456789xyz@github.com/x/y": "abcdefghij0123456789",   # bare token user
        }
        for text, leak in cases.items():
            r = redact(text)
            self.assertNotIn(leak, r, text)
            self.assertIn("<REDACTED>", r, text)
        self.assertEqual(redact('{"password": "x y"}'), '{"password": "<REDACTED>"}')   # quotes kept
        self.assertIn("https://alice:<REDACTED>@github.com", redact("https://alice:pw@github.com"))

    def test_ordinary_text_is_kept(self):                                    # #35: no over-masking
        sha = "5812ec9baf54cc15a868879903b7bb7173b70b3f"
        for keep in ["merged " + sha, "basic settings and authorization rules", "https://github.com/x/y",
                     "電話 090-1234-5678", "2026-12-12 15:21", "secret santa", "パスワードを変更してください",
                     "mailto:user@example.com", "ssh://git@github.com/x/y", "password_hint = 誕生日",
                     "https://alice@example.com/"]:
            self.assertEqual(redact(keep), keep)


class TestAudit(unittest.TestCase):
    def test_chain_and_append_only(self):
        c = fresh()
        audit.log(c, "a", "k", "one")
        audit.log(c, "b", "k", "two token=sk-proj-aaaaaaaaaaaaaaaaaaaa")
        ok, _ = audit.verify(c)
        self.assertTrue(ok)
        self.assertNotIn("sk-proj", audit.tail(c)[-1]["summary"])
        with self.assertRaises(Exception):
            c.execute("UPDATE events SET summary='x' WHERE id=1")
        with self.assertRaises(Exception):
            c.execute("DELETE FROM events")

    def test_tamper_detected(self):
        c = fresh()
        audit.log(c, "a", "k", "one")
        audit.log(c, "a", "k", "two")
        c.execute("DROP TRIGGER events_no_update")
        c.execute("UPDATE events SET summary='forged' WHERE id=1")
        ok, msg = audit.verify(c)
        self.assertFalse(ok)

    def test_rebuilt_chain_is_caught_by_the_git_mirror(self):                   # #40
        import subprocess
        repo = Path(tempfile.mkdtemp(prefix="fcmacc-mirror-"))
        run = lambda *a: subprocess.run(["git"] + list(a), cwd=str(repo), check=True, capture_output=True)  # noqa
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.invalid")
        run("config", "user.name", "test")
        saved = paths.ROOT, paths.RECORDS_DIR
        paths.ROOT, paths.RECORDS_DIR = repo, repo / "records"
        try:
            self.assertIsNone(audit.verify_mirror(fresh())[0])               # nothing committed yet
            c = fresh()
            audit.log(c, "a", "k", "one")
            audit.log(c, "a", "task.reviewed", "two")
            run("add", "-A")
            run("commit", "-q", "-m", "mirror")
            self.assertTrue(audit.mirror_applies())
            self.assertEqual(audit.verify_mirror(c), (True, "git の写し（HEAD）の 2 件がすべて DB にある"))
            # someone rebuilds the whole DB with a consistent chain that leaves out the review
            forged = fresh()
            audit.log(forged, "a", "k", "one", mirror=False)
            self.assertTrue(audit.verify(forged)[0])                          # the chain alone looks fine
            ok, msg = audit.verify_mirror(forged)
            self.assertFalse(ok)
            self.assertIn("2 件中 2 件が DB に無い", msg)
            # editing the local mirror file does not help: the committed copy is read
            for f in (repo / "records" / "events").iterdir():
                f.write_text("")
            self.assertFalse(audit.verify_mirror(forged)[0])
        finally:
            paths.ROOT, paths.RECORDS_DIR = saved
        self.assertFalse(audit.mirror_applies())                              # tests write elsewhere

    def test_mirror_write_failures_are_counted(self):                           # #40 (review)
        saved = paths.RECORDS_DIR
        blocker = Path(tempfile.mkdtemp(prefix="fcmacc-nomirror-")) / "file"
        blocker.write_text("x")
        paths.RECORDS_DIR = blocker                                             # a file: mkdir fails
        try:
            c = fresh()
            audit.log(c, "a", "k", "one")
            audit.log(c, "a", "k", "two")
            audit.log(c, "a", "k", "three", mirror=False)                      # not mirrored on purpose: not counted
        finally:
            paths.RECORDS_DIR = saved
        self.assertEqual(audit.mirror_failures(c)["count"], 2)
        self.assertTrue(audit.verify(c)[0])


class TestTasks(unittest.TestCase):
    def test_lifecycle_with_independent_review(self):
        c = fresh()
        t1 = tasks.add(c, "design", task_class="architecture")
        t2 = tasks.add(c, "build", depends_on=[t1])
        got = tasks.claim(c, "claude")
        self.assertEqual(got["id"], t1)               # t2 blocked by dependency
        self.assertIsNone(tasks.claim(c, "codex"))
        with self.assertRaises(ValueError):
            tasks.submit_for_review(c, t1, "claude", "r", "h", reviewer="claude")
        tasks.submit_for_review(c, t1, "claude", "r", "h", reviewer="codex")
        tasks.review(c, t1, "codex", accept=True)
        self.assertEqual(tasks.get(c, t1)["status"], "done")
        self.assertEqual(tasks.claim(c, "codex")["id"], t2)

    def test_transitions_need_the_right_state_and_owner(self):                  # #41
        c = fresh()
        t = tasks.add(c, "作業")
        with self.assertRaises(ValueError):
            tasks.submit_for_review(c, t, "claude", "", "", "codex")          # not worked on
        with self.assertRaises(ValueError):
            tasks.review(c, t, "codex", True)                                 # not in review
        with self.assertRaises(ValueError):
            tasks.fail(c, t, "claude", "x")                                   # nothing running
        tasks.claim_for_session(c, t, "claude:session", "sess-A")
        with self.assertRaises(tasks.TaskOwned):                              # another live session
            tasks.complete(c, t, "claude:session", session_id="sess-B")
        with self.assertRaises(tasks.TaskOwned):
            tasks.set_progress(c, t, "x", "claude:session", session_id="sess-B")
        tasks.set_progress(c, t, "途中", "claude:session", session_id="sess-A")
        tasks.submit_for_review(c, t, "claude:session", "", "", "codex", session_id="sess-A")
        tasks.submit_for_review(c, t, "claude:session", "", "", "codex")      # a resubmission is fine
        tasks.review(c, t, "codex", True)
        with self.assertRaises(ValueError):
            tasks.review(c, t, "codex", False)                                # no second verdict
        with self.assertRaises(ValueError):
            tasks.complete(c, t, "claude:session")                            # already done
        l2 = tasks.add(c, "本番", risk="L2")
        self.assertIsNone(tasks.claim(c, "worker"))                           # L2 is not handed out by default
        self.assertEqual(tasks.claim(c, "human:x", risks=("L2",))["id"], l2)

    def test_lease_expiry_requeues(self):
        c = fresh()
        t = tasks.add(c, "x")
        tasks.claim(c, "w1", lease_seconds=-1)
        self.assertEqual(tasks.requeue_expired(c), 1)
        self.assertEqual(tasks.get(c, t)["status"], "queued")

    def test_idempotency(self):
        c = fresh()
        a = tasks.add(c, "x", idempotency_key="k1")
        b = tasks.add(c, "x", idempotency_key="k1")
        self.assertEqual(a, b)

    def test_only_humans_approve(self):
        c = fresh()
        t = tasks.add(c, "deploy", risk="L2")
        ap = tasks.block_for_approval(c, t, "codex", "deploy production", "release")
        with self.assertRaises(PermissionError):
            tasks.decide_approval(c, ap, True, "claude")
        tasks.decide_approval(c, ap, True, "human:owner")
        self.assertEqual(tasks.get(c, t)["status"], "queued")


class TestMemory(unittest.TestCase):
    def test_japanese_search(self):
        c = fresh()
        memory.add(c, "レシート登録", "LINEで撮影したレシートを経理に登録する", kind="decision", source="test")
        memory.add(c, "other", "unrelated")
        self.assertEqual(len(memory.search(c, "レシート")), 1)
        self.assertEqual(len(memory.search(c, "経理")), 1)   # 2 chars -> LIKE fallback


class TestMemoryCuration(unittest.TestCase):
    def test_dedup_keeps_confident_entry(self):
        c = fresh()
        a = memory.add(c, "新サイトの正本はGitHub", "新サイトのコードはGitHubを正本にする", kind="decision", confidence="medium")
        b = memory.add(c, "新サイトの正本はGitHub", "新サイトのコードはGitHubを正本にする。", kind="decision", confidence="high")
        memory.add(c, "別の話", "LINEのレシート登録は無料枠で始める", kind="decision")
        pairs = memory.dedup(c)
        self.assertEqual(pairs, [(a, b)])
        self.assertEqual(len(memory.search(c, "正本はGitHub")), 1)

    def test_export_markdown(self):
        c = fresh()
        memory.add(c, "教訓A", "本文", kind="lesson", source="codex:x")
        out = Path(TMP) / "knowledge"
        self.assertEqual(memory.export_markdown(c, out), {"lesson": 1})
        self.assertIn("codex:x", (out / "lesson.md").read_text(encoding="utf-8"))


class TestAgents(unittest.TestCase):
    def test_prompt_text_is_not_a_flag(self):
        pol = adapters.load_policy()
        adapters._check(adapters.build_claude("確認：danger-full-access や --yolo を使っていないか"), pol)
        with self.assertRaises(adapters.PolicyError):
            adapters._check(adapters.build_gemini("x") [:-2] + ["--yolo", "--prompt", "x"], pol)
        with self.assertRaises(adapters.PolicyError):
            adapters._check(["gemini", "-y", "x"], pol)
        self.assertIn("plan", adapters.build_gemini("x"))
        with self.assertRaises(adapters.PolicyError):
            adapters._check(adapters.build_gemini("x", approval="yolo"), pol)

    def test_disabled_agents_are_skipped_and_refused(self):
        routes = router.load_routes()
        self.assertNotEqual(router.choose("bulk", routes=routes)["agent"], "local")
        on = json.loads(json.dumps(routes)); on["agents"]["local"]["enabled"] = True
        self.assertEqual(router.choose("bulk", routes=on)["agent"], "local")
        self.assertEqual(router.choose("bulk", routes=on)["reviewer_agent"], "claude")
        with self.assertRaises(adapters.PolicyError):
            adapters.run(fresh(), "local", "x", live=True)
        old, old_cfg = adapters.paths.GEMINI_CLI, adapters.agent_config
        adapters.paths.GEMINI_CLI = "/nonexistent/gemini"
        adapters.agent_config = lambda agent: {"enabled": True}
        try:  # a missing CLI is a failed run, not a crash
            self.assertEqual(adapters.run(fresh(), "gemini", "x", live=True)["returncode"], 127)
        finally:
            adapters.paths.GEMINI_CLI, adapters.agent_config = old, old_cfg

    def test_timeout_is_a_failed_run_not_a_crash(self):                        # #36
        import subprocess as sp
        saved = adapters.subprocess.run

        def slow(argv, **kw):
            raise sp.TimeoutExpired(argv, kw.get("timeout"), output=b"partial", stderr=None)
        adapters.subprocess.run = slow
        try:
            res = adapters.run(fresh(), "claude", "x", live=True, timeout=5)
        finally:
            adapters.subprocess.run = saved
        self.assertEqual(res["returncode"], 124)
        self.assertIn("timed out after 5s", res["stderr"])
        self.assertIn("partial", res["stdout"])

    def test_local_adapter_is_loopback_only(self):
        with self.assertRaises(adapters.PolicyError):
            adapters.call_local("x", "m", "http://example.com/v1", 5)


class TestRedactOutput(unittest.TestCase):
    def test_json_numbers_survive_and_strings_are_masked(self):
        raw = json.dumps({"total_cost_usd": 0.0123456789012345, "result": "key sk-ant-abcdefghijklmnopqrstuv"})
        d = json.loads(adapters.redact_output(raw))
        self.assertEqual(d["total_cost_usd"], 0.0123456789012345)
        self.assertNotIn("sk-ant-abc", d["result"])
        lines = adapters.redact_output('{"a": 1234567890123456}\n{"b": "password=hunter2"}')
        self.assertIn("1234567890123456", lines)
        self.assertNotIn("hunter2", lines)
        self.assertNotIn("4111 1111", adapters.redact_output("plain card 4111 1111 1111 1111"))


class TestCurate(unittest.TestCase):
    def test_replaced_entry_is_superseded_once(self):
        from fcmacc import curate
        c = fresh()
        old = memory.add(c, "共有サイトの置き場所はMacの一時中継", "Quick Tunnelで公開する", kind="decision",
                         source="codex:a", observed_at="2026-12-01")
        new = memory.add(c, "共有サイトの置き場所はLightsail", "Macの一時中継をやめLightsailへ移す", kind="decision",
                         source="codex:b", observed_at="2026-12-10")
        memory.add(c, "別件", "LINEのレシート登録", kind="fact", source="codex:c")
        pairs = curate.candidates(c)
        self.assertEqual([(o["id"], n["id"]) for o, n in pairs][:1], [(old, new)])
        seen = []

        def judge(conn, batch, cfg, actor=""):
            seen.append(len(batch))
            return [{"pair": i, "relation": "replaces" if (o["id"], n["id"]) == (old, new) else "keep"}
                    for i, (o, n) in enumerate(batch, 1)]
        out = curate.run(c, {}, judge_fn=judge)
        self.assertEqual(out["replaced"], 1)
        self.assertEqual(c.execute("SELECT superseded_by FROM memory WHERE id=?", (old,)).fetchone()[0], new)
        self.assertEqual(curate.run(c, {}, judge_fn=judge)["pairs"], 0)  # never asked twice
        self.assertEqual(curate.parse('組[1]を見た。```json\n[{"pair": 1, "relation": "keep"}, {"pair": 2, "relation": "x"}]\n```'),
                         [{"pair": 1, "relation": "keep"}])


class TestBackup(unittest.TestCase):
    def test_backup_restore(self):
        c = fresh()
        tasks.add(c, "keep me")
        f = db.backup(c, dest_dir=os.path.join(TMP, "bk"))
        target = os.path.join(TMP, "restored.db")
        r = db.restore(f, target)
        self.assertEqual(r.execute("SELECT title FROM tasks").fetchone()[0], "keep me")
        self.assertIsNone(r.kept)                                            # nothing was there before

    def test_restore_keeps_the_replaced_db_and_files_are_owner_only(self):    # #44
        import stat
        c = fresh()
        tasks.add(c, "古いバックアップの内容")
        f = db.backup(c, dest_dir=os.path.join(TMP, "bk3"))
        live_path = os.path.join(TMP, "live44.db")
        live = db.open_db(live_path)
        tasks.add(live, "復元で消えるはずの今の内容")
        tasks.add(live, "もう一件")
        self.assertEqual(stat.S_IMODE(os.stat(live_path).st_mode), 0o600)
        keep = os.path.join(TMP, "keep44")
        r = db.restore(f, live_path, keep_dir=keep)
        self.assertEqual([x[0] for x in r.execute("SELECT title FROM tasks")], ["古いバックアップの内容"])
        self.assertTrue(r.kept.name.startswith("prerestore-fcmacc-"))
        self.assertEqual(stat.S_IMODE(os.stat(r.kept).st_mode), 0o600)
        old = db.connect(r.kept)
        self.assertEqual(old.execute("SELECT count(*) FROM tasks").fetchone()[0], 2)   # undo is possible
        for side in ("-wal", "-shm", "-journal"):
            p = live_path + side
            if os.path.exists(p):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode) & 0o077, 0, p)
        from fcmacc import cli
        a = cli.build_parser().parse_args(["--actor", "claude:session", "backup", "restore", "--file", str(f)])
        with self.assertRaises(SystemExit) as e:                            # an AI does not replace the live DB
            cli.cmd_backup(a, live)
        self.assertEqual(e.exception.code, 3)
        os.chmod(live_path, 0o644)                                          # an old DB left readable
        db.connect(live_path)
        self.assertEqual(stat.S_IMODE(os.stat(live_path).st_mode), 0o600)

    def test_restore_drill(self):
        c = fresh()
        tasks.add(c, "keep me")
        f = db.backup(c, dest_dir=os.path.join(TMP, "bk2"))
        ok, d = db.drill(f, c)
        self.assertTrue(ok, d)
        self.assertEqual(d["counts"]["tasks"], 1)
        import sqlite3
        raw = sqlite3.connect(f)
        raw.execute("DROP TRIGGER IF EXISTS events_no_update")
        raw.execute("UPDATE events SET summary='tampered' WHERE id=1")
        raw.commit(); raw.close()
        ok, d = db.drill(f, c)
        self.assertFalse(ok)
        self.assertFalse(d["audit_ok"])


class TestRouterAndPolicy(unittest.TestCase):
    def test_route_and_quota(self):
        r = router.choose("implementation", {"codex": 10})
        self.assertEqual(r["agent"], "codex")
        self.assertEqual(r["reviewer_agent"], "claude")
        r = router.choose("implementation", {"codex": 97})
        self.assertEqual(r["agent"], "claude")
        self.assertNotEqual(r["reviewer_agent"], r["agent"])   # review stays independent after fallback
        self.assertIn("review_note", r)                        # reviewer (codex) is over quota
        r = router.choose("implementation", {"codex": 85})
        self.assertIn("effort lowered", r.get("note", ""))

    def test_forbidden_flags(self):
        pol = adapters.load_policy()
        with self.assertRaises(adapters.PolicyError):
            adapters._check(["codex", "exec", "--sandbox", "danger-full-access", "x"], pol)

    def test_dry_run_default(self):
        c = fresh()
        res = adapters.run(c, "codex", "hello", model="gpt-6-astra", effort="low")
        self.assertTrue(res["dry_run"])

    def test_budget_alerts(self):
        b = usage.load_budget()
        al = usage.evaluate({"used_percent": 100, "credits_balance": 92.2, "has_credits": True}, b, last_balance=17.9)
        levels = [l for l, _ in al]
        self.assertEqual(levels.count("critical"), 2)   # >=95% and balance increase
        self.assertEqual(levels.count("warn"), 1)       # exhausted: next use draws credits

    def test_budget_credit_consumption(self):
        b = usage.load_budget()
        rl = {"used_percent": 40, "credits_balance": 8.70, "has_credits": True}
        self.assertEqual(usage.evaluate(rl, b, last_balance=8.70), [])  # held, not spent
        al = usage.evaluate(dict(rl, credits_balance=7.10), b, last_balance=8.70)
        self.assertEqual([l for l, _ in al], ["critical"])


if __name__ == "__main__":
    unittest.main()
