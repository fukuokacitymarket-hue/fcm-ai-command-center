"""handoff/CURRENT.md の2,000トークン上限チェック。"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import handoff, paths  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


class TestHandoff(unittest.TestCase):
    def _file(self, text):
        p = Path(tempfile.mkdtemp(prefix="fcmacc-ho-")) / "CURRENT.md"
        p.write_text(text, encoding="utf-8")
        return p

    def test_estimate(self):
        self.assertEqual(handoff.estimate_tokens("あいう"), 3)
        self.assertEqual(handoff.estimate_tokens("abcd"), 1)

    def test_small_ok(self):
        p = self._file("あ" * 100)
        self.assertEqual(handoff.check(p), (100, 2000, False))
        self.assertIsNone(handoff.warning(p))

    def test_over_warns(self):
        p = self._file("あ" * 2500)
        n, lim, over = handoff.check(p)
        self.assertTrue(over)
        self.assertIn("超えている", handoff.warning(p))

    def test_real_current_within_limit(self):
        n, lim, over = handoff.check(paths.ROOT / "handoff" / "CURRENT.md")
        self.assertFalse(over, "handoff/CURRENT.md が %d トークン（上限%d）。経緯は docs へ移す" % (n, lim))


if __name__ == "__main__":
    unittest.main()
