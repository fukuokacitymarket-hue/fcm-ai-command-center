"""Tests for the quota watch, launchd job definitions and the MCP server."""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="fcmacc-test-ops-")
os.environ.setdefault("FCMACC_DATA", TMP)
os.environ.setdefault("FCMACC_DB", os.path.join(TMP, "t.db"))
os.environ.setdefault("FCMACC_BACKUPS", os.path.join(TMP, "bk"))
os.environ["FCMACC_LAUNCH_AGENTS"] = os.path.join(TMP, "LaunchAgents")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fcmacc import db, mcp_server, paths, schedule, watch  # noqa: E402

paths.RECORDS_DIR = Path(TMP) / "records"  # keep test events out of the repo

CRIT = ("critical", "Codex weekly usage 100% >= 95%: stop non-critical Codex work")
PAID = ("critical", "Codex is drawing on paid credits (balance 8.70). Policy: ...")


def fresh():
    return db.open_db(os.path.join(TMP, "o-%f.db" % time.time()))


class TestWatch(unittest.TestCase):
    def test_new_alert_notifies_once(self):
        should, st = watch.decide([CRIT], {}, now=1000)
        self.assertTrue(should)
        should, st = watch.decide([CRIT], st, now=1000 + 3600)
        self.assertFalse(should)                       # unchanged -> quiet

    def test_number_drift_is_not_new(self):
        _, st = watch.decide([PAID], {}, now=0)
        drifted = ("critical", PAID[1].replace("8.70", "3.15"))
        self.assertFalse(watch.decide([drifted], st, now=60)[0])

    def test_reminder_after_quiet_period(self):
        _, st = watch.decide([CRIT], {}, now=0)
        self.assertTrue(watch.decide([CRIT], st, now=watch.REMIND_HOURS * 3600 + 1)[0])

    def test_info_only_is_silent_and_resets(self):
        _, st = watch.decide([CRIT], {}, now=0)
        should, st = watch.decide([("notice", "Codex weekly usage 61%")], st, now=10)
        self.assertFalse(should)
        self.assertTrue(watch.decide([CRIT], st, now=20)[0])   # comes back -> notify again

    def test_run_uses_notifier_and_dedups(self):
        c = fresh()
        sent = []
        orig = watch.usage.collect
        watch.usage.collect = lambda conn, actor, mirror: (None, None, [CRIT])
        try:
            watch.run(c, notifier=lambda t, m: sent.append(m), now=100)
            watch.run(c, notifier=lambda t, m: sent.append(m), now=200)
        finally:
            watch.usage.collect = orig
        self.assertEqual(len(sent), 1)


class TestSchedule(unittest.TestCase):
    def test_plist_runs_repo_cli_without_exec_bit(self):
        p = schedule.build_plist("usage-watch")
        self.assertEqual(p["Label"], "local.fcmacc.usage-watch")
        self.assertEqual(p["ProgramArguments"][:2], ["/bin/sh", str(paths.ROOT / "bin" / "fcmacc")])
        self.assertEqual(p["ProgramArguments"][-2:], ["usage", "watch"])
        self.assertEqual(p["StartInterval"], 3600)
        b = schedule.build_plist("backup")
        self.assertEqual(b["StartCalendarInterval"], {"Hour": 3, "Minute": 30})

    def test_plist_path_is_overridable(self):
        self.assertEqual(str(schedule.plist_path("backup").parent), os.environ["FCMACC_LAUNCH_AGENTS"])


class TestMcp(unittest.TestCase):
    def rpc(self, conn, lines):
        out = io.StringIO()
        mcp_server.serve(conn, io.StringIO("\n".join(json.dumps(l) for l in lines) + "\n"), out)
        return [json.loads(x) for x in out.getvalue().splitlines()]

    def test_handshake_and_tools(self):
        c = fresh()
        r = self.rpc(c, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        self.assertEqual(len(r), 2)                    # notification gets no reply
        self.assertEqual(r[0]["result"]["protocolVersion"], "2025-06-18")
        names = {t["name"] for t in r[1]["result"]["tools"]}
        self.assertTrue({"memory_search", "memory_add", "handoff_current", "task_list", "audit_log"} <= names)

    def test_memory_round_trip(self):
        c = fresh()
        call = lambda i, n, a: {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": n, "arguments": a}}
        r = self.rpc(c, [
            call(1, "memory_add", {"title": "週次リセット", "body": "Codexの週次枠は日曜に戻る token=sk-proj-aaaaaaaaaaaaaaaaaaaa",
                                   "source": "test", "author": "codex:test"}),
            call(2, "memory_search", {"query": "週次リセット"}),
            call(3, "memory_add", {"title": "x"}),
        ])
        self.assertFalse(r[0]["result"]["isError"])
        found = json.loads(r[1]["result"]["content"][0]["text"])
        self.assertEqual(found[0]["title"], "週次リセット")
        self.assertNotIn("sk-proj", found[0]["body"])  # redacted before storage
        self.assertTrue(r[2]["result"]["isError"])     # missing fields reported as tool error

    def test_unknown_method_and_bad_json(self):
        c = fresh()
        out = io.StringIO()
        mcp_server.serve(c, io.StringIO('{"jsonrpc":"2.0","id":9,"method":"nope"}\nnot json\n'), out)
        r = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(r[0]["error"]["code"], -32601)
        self.assertEqual(r[1]["error"]["code"], -32700)


if __name__ == "__main__":
    unittest.main()
