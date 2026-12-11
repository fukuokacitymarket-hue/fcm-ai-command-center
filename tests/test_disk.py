"""Disk watch and approval-gated backup clean-up. Uses temp folders only."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import db, disk, paths, tasks  # noqa: E402
paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo

DAY = 86400.0


class TestDisk(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fcmacc-disk-"))
        self.saved = paths.DATA_DIR
        paths.DATA_DIR = self.tmp / "data"
        self.conn = db.open_db(str(self.tmp / "t.db"))
        self.now = time.mktime((2026, 12, 11, 12, 0, 0, 0, 0, -1))

    def tearDown(self):
        paths.DATA_DIR = self.saved

    def test_alert_levels(self):
        cfg = {"warn_gb": 25, "critical_gb": 12}
        self.assertEqual(disk.alerts(cfg, free=30 * disk.GB), [])
        self.assertEqual(disk.alerts(cfg, free=20 * disk.GB)[0][0], "warn")
        self.assertEqual(disk.alerts(cfg, free=5 * disk.GB)[0][0], "critical")

    def test_snapshot_time(self):
        self.assertAlmostEqual(disk.snapshot_time("before-x-1796921038686-uuid", 0, self.now), 1796921038.686)
        self.assertEqual(disk.snapshot_time("before-y-1794833563", 0, self.now), 1794833563)
        self.assertEqual(disk.snapshot_time("odd-9999999999999", 123.0, self.now), 123.0)  # future -> mtime

    def test_retention(self):
        es = [("s%03d" % i, self.now - i * 0.25 * DAY, 100) for i in range(400)]  # 4 a day for 100 days
        keep, remove = disk.plan_backups(es, self.now, keep_days=7, daily_days=30, keep_latest=10)
        kept = {e[0] for e in keep}
        self.assertTrue(all("s%03d" % i in kept for i in range(29)))       # last 7 days kept whole
        days = {time.strftime("%Y-%m-%d", time.localtime(e[1])) for e in keep if self.now - e[1] > 7 * DAY}
        self.assertEqual(len(days), len([e for e in keep if self.now - e[1] > 7 * DAY]))  # at most 1 per day
        self.assertEqual(len(keep) + len(remove), 400)
        self.assertLess(len(keep), 80)

    def _backups(self, n):
        root = self.tmp / "backups"
        for i in range(n):
            (root / ("before-t-%d" % int((self.now - i * 2 * DAY) * 1000))).mkdir(parents=True)
        return {"backups_dir": str(root), "keep_days": 3, "daily_days": 10, "keep_latest": 2,
                "warn_gb": 25, "critical_gb": 12, "survey": []}

    def test_plan_request_approve_apply(self):
        cfg = self._backups(20)
        _m, _j, data = disk.plan(self.conn, cfg, now=self.now)
        self.assertTrue(data["remove"])
        aid = disk.request(self.conn)
        self.assertEqual(disk.request(self.conn), aid)                       # no duplicate request
        trash = self.tmp / "Trash"
        trash.mkdir()
        with self.assertRaises(PermissionError):
            disk.apply(self.conn, aid, trash_root=str(trash))                # not approved yet
        with self.assertRaises(PermissionError):
            tasks.decide_approval(self.conn, aid, True, "claude:disk")       # an AI cannot approve
        tasks.decide_approval(self.conn, aid, True, "human:owner")
        out = disk.apply(self.conn, aid, trash_root=str(trash))
        self.assertEqual(out["moved"], len(data["remove"]))
        left = set(os.listdir(cfg["backups_dir"]))
        self.assertEqual(left, set(data["keep"]))

    def test_changed_plan_is_refused(self):
        cfg = self._backups(20)
        mpath, jpath, data = disk.plan(self.conn, cfg, now=self.now)
        aid = disk.request(self.conn)
        tasks.decide_approval(self.conn, aid, True, "human:owner")
        data["remove"].append(["before-keep-me", 1])
        jpath.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(PermissionError):
            disk.apply(self.conn, aid, trash_root=str(self.tmp))


if __name__ == "__main__":
    unittest.main()
