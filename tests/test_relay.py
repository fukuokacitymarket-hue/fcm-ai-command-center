"""Review relay for reviewers without an API (Muse): packet and verdict import. No git, no AI."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import db, paths, relay, tasks  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


class TestRelay(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-relay-"))
        self.saved = paths.DATA_DIR
        paths.DATA_DIR = self.tmp
        self.conn = db.open_db(str(self.tmp / "t.db"))
        self.a = tasks.add(self.conn, "作業A", "仕様A")
        self.b = tasks.add(self.conn, "作業B", "仕様B")
        self.c = tasks.add(self.conn, "まだ待ち行列", "")
        for tid in (self.a, self.b):
            self.conn.execute("UPDATE tasks SET status='review', reviewer='codex', claimed_by='claude:session', "
                              "handoff='メモ' WHERE id=?", (tid,))

    def tearDown(self):
        paths.DATA_DIR = self.saved

    def diff(self, tid):
        return " x | 1 +\n", "+line for task %d\n+api_key=abcdefghijklmnopqrstuvwx1234\n" % tid

    def test_packet_has_spec_diff_and_masks_secrets(self):
        path, ids = relay.packet(self.conn, diff_fn=self.diff)
        self.assertEqual(ids, [self.a, self.b])
        text = path.read_text(encoding="utf-8")
        self.assertIn("## タスク #%d 作業A\n仕様A" % self.a, text)
        self.assertIn("+line for task %d" % self.b, text)
        self.assertNotIn("abcdefghijklmnopqrstuvwx1234", text)          # secret-looking value masked
        self.assertNotIn("まだ待ち行列", text)
        self.assertIn('"task": 番号', text)
        only, ids = relay.packet(self.conn, [self.b], diff_fn=self.diff)
        self.assertEqual(ids, [self.b])
        self.assertEqual(relay.packet(self.conn, [self.c], diff_fn=self.diff), (None, []))

    def test_previous_review_is_included(self):
        self.conn.execute("UPDATE tasks SET reviewer='muse' WHERE id=?", (self.a,))
        tasks.review(self.conn, self.a, "muse", False, "コミットIDが出ていない")
        self.conn.execute("UPDATE tasks SET status='review' WHERE id=?", (self.a,))
        path, _ = relay.packet(self.conn, [self.a], diff_fn=self.diff)
        self.assertIn("## 前回の指摘\nコミットIDが出ていない", path.read_text(encoding="utf-8"))

    def test_import_records_verdicts_and_ignores_unknown(self):
        answer = ('8件読みました。\n```json\n[{"task": %d, "accept": true, "notes": "良い"},\n'
                  ' {"task": %d, "accept": false, "notes": "テストが足りない"},\n'
                  ' {"task": %d, "accept": true, "notes": "x"}, {"task": 999, "accept": true}]\n```'
                  % (self.a, self.b, self.c))
        res = relay.import_verdicts(self.conn, answer)
        self.assertEqual(res, {"accepted": [self.a], "rejected": [self.b], "ignored": [self.c, 999]})
        a, b = tasks.get(self.conn, self.a), tasks.get(self.conn, self.b)
        self.assertEqual((a["status"], a["reviewer"]), ("done", "muse"))
        self.assertEqual(b["status"], "queued")
        self.assertIn("レビュー不合格（muse）：テストが足りない", b["result"])
        self.assertEqual(relay.import_verdicts(self.conn, answer)["accepted"], [])   # already decided: ignored

    def test_no_self_review_and_unparseable_answers(self):
        self.conn.execute("UPDATE tasks SET claimed_by='muse' WHERE id=?", (self.a,))
        res = relay.import_verdicts(self.conn, '[{"task": %d, "accept": true}]' % self.a)
        self.assertEqual(res["ignored"], [self.a])
        self.assertEqual(relay.parse_verdicts("判定できませんでした"), [])
        self.assertEqual(relay.parse_verdicts('[{"task": "x", "accept": true}]'), [])

    def test_same_vendor_counts_as_self_review(self):
        self.assertEqual(tasks.vendor_of("claude:session"), "anthropic")
        self.assertEqual(tasks.vendor_of("Codex"), "openai")
        self.assertEqual(tasks.vendor_of("muse"), "meta")
        self.assertEqual(tasks.vendor_of("local"), "local")
        self.assertFalse(tasks.same_vendor("", "claude"))
        res = relay.import_verdicts(self.conn, '[{"task": %d, "accept": true}]' % self.a, reviewer="claude")
        self.assertEqual(res["ignored"], [self.a])                      # claude:session's work, claude reviewer
        self.conn.execute("UPDATE tasks SET reviewer='claude:opus-5.5' WHERE id=?", (self.b,))
        with self.assertRaises(ValueError):
            tasks.review(self.conn, self.b, "claude:opus-5.5", True)
        self.assertEqual(relay.import_verdicts(self.conn, '[{"task": %d, "accept": true}]' % self.a)["accepted"],
                         [self.a])                                       # muse is another vendor


if __name__ == "__main__":
    unittest.main()
