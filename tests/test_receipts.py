"""Receipt capture: masking, parsing, pipeline, human confirmation, rules, export. No real AI calls."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import db, paths, receipts  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo

FIXTURE = Path(__file__).parent / "fixtures" / "receipt_sample.png"
OCR_TEXT = "\n".join(["サンプル文具店天神店", "2026年12月10日（木） 14:32", "合計 ¥1,100", "カード番号 4111111111111111",
                      "会員番号：1234567890", "登録番号 T1234567890123"])


class TestReceipts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-rcpt-"))
        self.saved = (paths.ROOT, paths.CONFIG_DIR, paths.DATA_DIR)
        cfgdir = self.tmp / "config"
        cfgdir.mkdir()
        shutil.copy(Path(__file__).resolve().parents[1] / "config" / "receipts.json", cfgdir)
        paths.ROOT, paths.CONFIG_DIR, paths.DATA_DIR = self.tmp, cfgdir, self.tmp / "data"
        self.conn = db.open_db(str(self.tmp / "t.db"))
        self.sent = []

    def tearDown(self):
        paths.ROOT, paths.CONFIG_DIR, paths.DATA_DIR = self.saved

    def fake_suggest(self, conn, text, cfg, actor=""):
        self.sent.append(text)
        return receipts.parse_suggestion(json.dumps({
            "date": "2026-12-10", "vendor": "サンプル文具店 天神店", "total": "1,100", "tax": 100, "tax_rate": "10%",
            "payment": "クレジット", "invoice_no": "T1234567890123", "account": "消耗品費", "memo": "コピー用紙・ペン",
            "confidence": "high"}), receipts.load_config()["accounts"])

    def drop(self, name="r1.png"):
        inbox = self.tmp / "data" / "receipts" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        shutil.copy(FIXTURE, inbox / name)

    def test_mask_card_and_member_numbers(self):
        m = receipts.mask(OCR_TEXT)
        self.assertNotIn("4111111111111111", m)
        self.assertNotIn("1234567890\n", m + "\n")
        self.assertIn("会員番号：<REDACTED>", m)
        self.assertIn("¥1,100", m)

    def test_parse_suggestion_validates(self):
        accts = receipts.load_config()["accounts"]
        s = receipts.parse_suggestion('```json\n{"date": "12/10", "total": "¥1,100", "account": "謎科目"}\n```', accts)
        self.assertEqual((s["date"], s["total"], s["account"], s["confidence"]), ("", 1100, "", "low"))
        self.assertIsNone(receipts.parse_suggestion("no json", accts))

    def test_scan_confirm_learn_export(self):
        self.drop()
        out = receipts.scan(self.conn, ocr_fn=lambda p: OCR_TEXT, suggest_fn=self.fake_suggest)
        self.assertEqual((out["new"], out["suggested"]), (1, 1))
        self.assertNotIn("4111111111111111", self.sent[0])          # only masked text leaves the Mac
        r = self.conn.execute("SELECT * FROM receipts").fetchone()
        self.assertEqual((r["status"], r["total"], r["account"]), ("suggested", 1100, "消耗品費"))
        self.assertTrue(Path(r["file"]).exists())
        self.assertEqual(oct(os.stat(r["file"]).st_mode & 0o777), "0o600")
        with self.assertRaises(PermissionError):
            receipts.confirm(self.conn, r["id"], "claude:x")        # AI cannot confirm
        receipts.confirm(self.conn, r["id"], "human:owner", account="会議費")
        self.assertEqual(receipts.load_config()["rules"], {"サンプル文具店 天神店": "会議費"})
        path, n = receipts.export_month(self.conn, "2026-12")
        text = path.read_text(encoding="utf-8-sig")
        self.assertEqual(n, 1)
        self.assertIn("2026-12-10,サンプル文具店 天神店,会議費,1100,100", text)
        # same file again -> duplicate, not a second entry; rule now decides the account
        self.drop("again.png")
        self.assertEqual(receipts.scan(self.conn, ocr_fn=lambda p: OCR_TEXT, suggest_fn=self.fake_suggest)["duplicate"], 1)

    def test_rule_overrides_ai(self):
        receipts.save_rules({"サンプル文具店": "研修費"})
        self.drop()
        out = receipts.scan(self.conn, ocr_fn=lambda p: OCR_TEXT, suggest_fn=self.fake_suggest)
        self.assertEqual(out["by_rule"], 1)
        self.assertEqual(self.conn.execute("SELECT account FROM receipts").fetchone()[0], "研修費")

    @unittest.skipUnless(shutil.which("swiftc"), "needs swiftc (macOS)")
    @unittest.skipIf(os.environ.get("SANDBOX_RUNTIME") or os.environ.get("FCMACC_CONFINED"),
                     "Vision cannot reach its system service inside the Claude Code sandbox (#21), and the "
                     "test sandbox of task branches (confine.py, #23) forbids swiftc's cache writes; "
                     "launchd runs the real OCR outside both")
    def test_real_ocr_on_fixture(self):
        paths.ROOT = Path(__file__).resolve().parents[1]  # tools/ocr.swift
        receipts.OCR_SRC = paths.ROOT / "tools" / "ocr.swift"
        text = receipts.ocr(FIXTURE)
        self.assertIn("合計", text)
        self.assertIn("1,100", text)


if __name__ == "__main__":
    unittest.main()
