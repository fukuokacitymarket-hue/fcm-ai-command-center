"""The sandbox the tests of an unreviewed task branch run in (src/fcmacc/confine.py, #23)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import confine, paths  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


class TestProfile(unittest.TestCase):
    def test_profile_denies_network_and_writes_then_allows_only_the_given_folders(self):
        with tempfile.TemporaryDirectory() as d:
            text = confine.profile([d], home="/Users/someone")
        lines = text.splitlines()
        self.assertEqual(lines[:4], ["(version 1)", "(allow default)", "(deny network*)", "(deny file-write*)"])
        self.assertIn('(subpath "%s")' % os.path.realpath(d), lines[4])      # /var -> /private/var
        self.assertTrue(lines[4].startswith("(allow file-write*"))
        self.assertIn('(subpath "/Users/someone/.ssh")', lines[-1])
        self.assertIn('(literal "/Users/someone/.codex/auth.json")', lines[-1])
        self.assertTrue(lines[-1].startswith("(deny file-read*"))            # secrets: last, so nothing re-allows

    def test_home_is_unreadable_except_the_given_folders_and_git_settings(self):   # #31
        with tempfile.TemporaryDirectory() as d:
            text = confine.profile([d], home="/Users/someone", readable=["/Users/someone/repo/.git"])
        lines = text.splitlines()
        deny = lines.index('(deny file-read-data (subpath "/Users/someone"))')
        allow = lines[deny + 1]
        self.assertTrue(allow.startswith("(allow file-read-data"))
        for p in (os.path.realpath(d), "/Users/someone/repo/.git", "/Users/someone/.gitconfig",
                  "/Users/someone/.config/git"):
            self.assertIn('(subpath "%s")' % p, allow)
        self.assertNotIn(".codex", allow)
        self.assertGreater(lines.index(lines[-1]), deny + 1)                    # secrets denied after the allow

    def test_quotes_are_escaped(self):
        self.assertEqual(confine._q('/a"b'), '"/a\\"b"')


def fake_suite(d, ok):
    """A tiny project with one passing (or failing) test, to run confine.suite on (#32)."""
    (Path(d) / "tests").mkdir()
    (Path(d) / "tests" / "test_x.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(%s)\n"
        "    def test_b(self):\n        pass\n" % ok, encoding="utf-8")
    return d


class TestUnavailable(unittest.TestCase):
    def setUp(self):
        self.saved = dict(confine._probe)
        confine._probe["ok"] = False

    def tearDown(self):
        confine._probe.clear()
        confine._probe.update(self.saved)

    def test_tests_are_not_run_when_the_sandbox_cannot_be_applied(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "ran"
            p = confine.run_tests(["touch", str(marker)], d, 30)
            self.assertEqual(p.returncode, confine.UNAVAILABLE)
            self.assertFalse(marker.exists())                                  # never run unconfined
            self.assertIn("sandbox-exec", p.stderr)
            self.assertEqual(confine.selfcheck(d), {"available": False, "ok": False})

    def test_suite_is_not_run_when_the_sandbox_cannot_be_applied(self):          # #32
        with tempfile.TemporaryDirectory() as d:
            res = confine.suite(fake_suite(d, ok=True))
        self.assertEqual((res["available"], res["ok"]), (False, False))
        self.assertIn("sandbox-exec", res["reason"])

    def test_suite_timeout_is_reported_as_a_failure(self):                      # #33, runs anywhere
        import subprocess
        saved = confine.run

        def too_long(cmd, cwd, timeout):
            raise subprocess.TimeoutExpired(cmd, timeout)
        confine.run = too_long
        try:
            res = confine.suite("/nowhere", timeout=7)
        finally:
            confine.run = saved
        self.assertEqual((res["available"], res["ok"], res["ran"]), (True, False, 0))
        self.assertEqual(res["reason"], "テスト一式が7秒で終わらなかった")

    def test_confine_off_runs_plainly(self):
        with tempfile.TemporaryDirectory() as d:
            p = confine.run_tests(["touch", "ran"], d, 30, confine=False)
            self.assertEqual(p.returncode, 0)
            self.assertTrue((Path(d) / "ran").exists())


@unittest.skipUnless(confine.available(), "sandbox-exec cannot be applied here (not macOS, or already sandboxed)")
class TestRealSandbox(unittest.TestCase):
    def test_writes_only_inside_and_no_network(self):
        out = confine.selfcheck(tempfile.mkdtemp())
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["write_inside"], out["write_home"], out["network"]), ("allowed", "blocked", "blocked"))
        self.assertEqual((out["read_home"], out["git_runs"]), ("blocked", "allowed"))   # #31

    def test_suite_runs_inside_and_reports(self):                               # #32
        with tempfile.TemporaryDirectory() as d:
            res = confine.suite(fake_suite(d, ok=True))
        self.assertEqual((res["available"], res["ok"], res["ran"]), (True, True, 2), res)
        with tempfile.TemporaryDirectory() as d:
            res = confine.suite(fake_suite(d, ok=False))
        self.assertEqual((res["ok"], res["ran"]), (False, 2))
        self.assertIn("FAILED", res["tail"])

    def test_suite_that_runs_too_long_is_a_failure_not_a_traceback(self):      # #33
        with tempfile.TemporaryDirectory() as d:
            fake_suite(d, ok=True)
            (Path(d) / "tests" / "test_slow.py").write_text(
                "import time, unittest\nclass S(unittest.TestCase):\n    def test_s(self):\n        time.sleep(30)\n",
                encoding="utf-8")
            res = confine.suite(d, timeout=3)
        self.assertEqual((res["available"], res["ok"]), (True, False))
        self.assertIn("3秒で終わらなかった", res["reason"])


if __name__ == "__main__":
    unittest.main()
