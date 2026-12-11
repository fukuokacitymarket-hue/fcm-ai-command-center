"""Statement CSV import (bank and card layouts, cp932) and receipt matching."""

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import paths as _paths, db, statements  # noqa: E402
_paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo

BANK = ("口座番号,0000000\n"
        "取引日,摘要,出金金額(円),入金金額(円),残高(円)\n"
        "2026/12/09,ﾌﾘｺﾐ ｻﾝﾌﾟﾙｼﾖｳｼﾞ,,50000,150000\n"
        "2026/12/10,カード サンプル文具,\"1,100\",,148900\n"
        "2026/12/10,カード サンプル文具,\"1,100\",,147800\n").encode("cp932")
CARD = "ご利用日,ご利用店名,ご利用金額,支払区分\n20261211,サンプルカフェ,650,1回払い\n2026年12月12日,交通IC,0,\n".encode("utf-8-sig")


class TestStatements(unittest.TestCase):
    def setUp(self):
        self.conn = db.open_db(tempfile.mktemp(suffix=".db"))

    def test_parse_bank_and_card(self):
        b = statements.parse_csv(BANK)
        self.assertEqual([(r["date"], r["amount"]) for r in b],
                         [("2026-12-09", 50000), ("2026-12-10", -1100), ("2026-12-10", -1100)])
        self.assertEqual(b[0]["balance"], 150000)
        c = statements.parse_csv(CARD)
        self.assertEqual([(r["date"], r["description"], r["amount"]) for r in c], [("2026-12-11", "サンプルカフェ", -650)])
        with self.assertRaises(ValueError):
            statements.parse_csv("a,b\n1,2\n".encode())

    def test_import_is_idempotent_and_keeps_same_day_duplicates(self):
        self.assertEqual(statements.import_csv(self.conn, BANK, "サンプル銀行")["added"], 3)
        again = statements.import_csv(self.conn, BANK, "サンプル銀行")
        self.assertEqual((again["added"], again["duplicate"]), (0, 3))

    def test_match_closest_receipt_once(self):
        statements.import_csv(self.conn, BANK, "サンプル銀行")
        now = time.time()
        for sha, d in (("a", "2026-12-08"), ("b", "2026-12-10"), ("c", "2026-12-20")):
            self.conn.execute("INSERT INTO receipts(sha256, file, status, date, total, created_at, updated_at) "
                              "VALUES (?,?,?,?,?,?,?)", (sha, "f", "confirmed", d, 1100, now, now))
        res = statements.match(self.conn)
        self.assertEqual(res, {"matched": 2, "unmatched_outgoing": 0})
        ids = [r[0] for r in self.conn.execute("SELECT receipt_id FROM statements WHERE amount<0 ORDER BY id")]
        self.assertEqual(sorted(ids), [1, 2])   # 12-10 receipt and the 12-08 one (within 3 days); 12-20 not used


if __name__ == "__main__":
    unittest.main()
