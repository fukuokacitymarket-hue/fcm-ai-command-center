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
        self.assertIn('(subpath "/Users/someone/.ssh")', lines[5])
        self.assertIn('(literal "/Users/someone/.codex/auth.json")', lines[5])
        self.assertTrue(lines[5].startswith("(deny file-read*"))

    def test_quotes_are_escaped(self):
        self.assertEqual(confine._q('/a"b'), '"/a\\"b"')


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


if __name__ == "__main__":
    unittest.main()
