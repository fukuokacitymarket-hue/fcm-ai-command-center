"""Guard: running the tests must not write test events into the repository's records/events.

12/11 some test modules, when run on their own, mirrored their audit events into the real
records/events (79 lines had to be removed). Two checks:
- every test module redirects paths.RECORDS_DIR to a temporary folder at import time
  (so a single-module run is safe too);
- after the whole suite (this module sorts last), any line added to records/events since the
  modules were imported must belong to the real database: the live system (launchd jobs) may
  log while the tests run, the tests may not.
"""

import json
import re
import sqlite3
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVENTS = REPO / "records" / "events"
MARK = "keep test events out of the repo"


def _snapshot():
    return {p.name: len(p.read_text(encoding="utf-8").splitlines()) for p in sorted(EVENTS.glob("*.jsonl"))}


BEFORE = _snapshot()   # taken when discovery imports this module, before any test runs


class TestRecordsGuard(unittest.TestCase):
    def test_every_test_module_redirects_records_at_import(self):
        missing = []
        for p in sorted(Path(__file__).parent.glob("test_*.py")):
            if p.name == Path(__file__).name:
                continue
            s = p.read_text(encoding="utf-8")
            if not re.search(r"^_?paths\.RECORDS_DIR = .*" + re.escape(MARK), s, re.M):
                missing.append(p.name)
        self.assertEqual(missing, [], "these test modules can write into records/events when run alone")

    def test_no_test_events_were_mirrored_into_the_repository(self):
        added = []
        for p in sorted(EVENTS.glob("*.jsonl")):
            lines = p.read_text(encoding="utf-8").splitlines()
            added += [l for l in lines[BEFORE.get(p.name, 0):] if l.strip()]
        if not added:
            return
        db = REPO / "data" / "fcmacc.db"
        real = set()
        if db.exists():
            con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            try:
                real = {h[:16] for (h,) in con.execute("SELECT hash FROM events")}
            finally:
                con.close()
        stray = [l[:120] for l in added if json.loads(l).get("hash", "")[:16] not in real]
        self.assertEqual(stray, [], "test events leaked into records/events")


if __name__ == "__main__":
    unittest.main()
