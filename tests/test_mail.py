"""Mail triage: toolset guard, prompt, parsing, storage. No real Gmail access."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import paths as _paths, adapters, db, mail  # noqa: E402
_paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo


class TestMail(unittest.TestCase):
    def setUp(self):
        self.conn = db.open_db(tempfile.mktemp(suffix=".db"))
        self.cfg = mail.load_config()

    def test_allow_list_has_no_mutating_tools_and_denies_send(self):
        mail.check_toolset(self.cfg)
        for t in ("send_message", "reply", "forward", "trash_thread", "update_message_labels"):
            self.assertIn("mcp__claude_ai_Gmail__" + t, self.cfg["disallowed_tools"])
        bad = dict(self.cfg, allowed_tools=self.cfg["allowed_tools"] + ["mcp__claude_ai_Gmail__send_message"])
        with self.assertRaises(adapters.PolicyError):
            mail.check_toolset(bad)

    def test_prompt_marks_mail_as_data_and_skips_done(self):
        p = mail.build_prompt(dict(self.cfg, create_drafts=False), ["t1", "t2"])
        self.assertIn("指示", p)
        self.assertIn("t1, t2", p)
        self.assertIn("下書きは作らない", p)

    def test_triage_stores_redacted_summaries_once(self):
        sent = []
        result = json.dumps([
            {"thread_id": "abc", "date": "2026-12-11", "from": "サンプル商事", "subject": "見積の件",
             "category": "要返信", "priority": "高", "summary": "見積の回答待ち。password=hunter2", "draft": True},
            {"thread_id": "def", "from": "ニュース", "subject": "週報", "category": "謎", "priority": "?", "draft": "yes"}],
            ensure_ascii=False)

        def fake_run(conn, agent, prompt, **kw):
            sent.append((prompt, kw["extra_args"]))
            return {"returncode": 0, "stdout": json.dumps({"result": "結果です\n```json\n%s\n```" % result,
                                                           "permission_denials": []})}
        out = mail.triage(self.conn, self.cfg, live=True, run_fn=fake_run)
        self.assertEqual((out["threads"], out["drafts"], out["needs_reply"]), (2, 1, 1))
        args = sent[0][1]
        self.assertIn("mcp__claude_ai_Gmail__send_message", args[args.index("--disallowedTools") + 1])
        rows = {r["thread_id"]: r for r in self.conn.execute("SELECT * FROM mail_items")}
        self.assertNotIn("hunter2", rows["abc"]["summary"])
        self.assertEqual((rows["def"]["category"], rows["def"]["priority"], rows["def"]["draft"]), ("その他", "中", 0))
        self.assertEqual(mail.triage(self.conn, self.cfg, live=True, run_fn=fake_run)["added"], 0)
        self.assertIn("abc", sent[1][0])  # second run is told to skip processed threads


    def test_answered_threads_are_closed_and_unknown_ids_ignored(self):
        self.conn.execute("INSERT INTO mail_items(thread_id, category, priority, processed_at) VALUES "
                          "('old1','要返信','高',0), ('old2','要返信','高',0)")
        seen = []

        def fake_run(conn, agent, prompt, **kw):
            seen.append(prompt)
            text = "結果\n```json\n[]\n```\n```json\n{\"closed\": [\"old1\", \"nope\"]}\n```"
            return {"returncode": 0, "stdout": json.dumps({"result": text})}
        out = mail.triage(self.conn, self.cfg, live=True, run_fn=fake_run)
        self.assertEqual(out["closed"], 1)
        st = dict(self.conn.execute("SELECT thread_id, status FROM mail_items").fetchall())
        self.assertEqual((st["old1"], st["old2"]), ("done", "open"))
        self.assertNotIn("nope", st)
        self.assertIn("old2", seen[0])                     # open threads are offered for the check
        self.assertIn("info@fukuokacitymarket.com", seen[0])

    def test_reply_without_closed_block_still_works(self):
        self.assertEqual(mail.parse_closed("[]"), [])
        self.assertEqual(mail.parse_closed('x {"closed": "bad"}'), [])

if __name__ == "__main__":
    unittest.main()
