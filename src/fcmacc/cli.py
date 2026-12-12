"""Command line entry point: `bin/fcmacc <command> ...`"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import (adapters, audit, autopilot, breaker, confine, curate, db, handoff, ingest, mail, mcp_server, memory, paths, disk, receipts, report, router, schedule, secretary, sitekb, statements, tasks,
               usage, watch, worker)


def _actor(a):
    return a.actor or "human:owner"


def _print_rows(rows, cols):
    for r in rows:
        print(" | ".join(str(r[c]) if r[c] is not None else "-" for c in cols))


def cmd_init(a, conn):
    paths.ensure_dirs()
    print("初期化しました：", paths.DB_PATH, "整合性：", db.integrity_check(conn))
    audit.log(conn, _actor(a), "system.init", "database initialized")


START_HINTS = {
    "blocked_approval": "人の判断待ち（bin/fcmacc approval list）か、BLOCKED で保留中です。"
                        "理由がなくなったら `task resume <番号>` で戻せます。",
    "review": "別ベンダーのレビュー待ちです（docs/08）。",
    "done": "完了済みです。",
    "failed": "再試行の上限で失敗しました。まだ必要なら新しいタスクを積んでください。",
}


MERGE_RESULTS = {"merged": "取り込みました", "resolved": "衝突を解消して再レビューに回しました",
                 "conflict": "衝突のため作り直しに回しました", "tests-failed": "テスト不合格のため作り直しに回しました",
                 "no-sandbox": "サンドボックスが使えずテスト未実行（次回再試行）",
                 "push-failed": "push に失敗（次回再試行）", "no-branch": "ブランチがありません",
                 "not-reviewed": "レビューを経ていないため取り込まず、レビューに戻しました",
                 "needs-human": "設定・実行系のファイルを変えるため、人の承認を待っています（`approval list`）"}


def _status(conn, task_id):
    r = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    return r["status"] if r else None


def cmd_task(a, conn):
    if a.sub == "add":
        deps = [int(x) for x in a.after.split(",")] if a.after else None
        tid = tasks.add(conn, a.title, a.body or "", a.cls, a.priority, a.risk, depends_on=deps, actor=_actor(a))
        print("タスク #%d を積みました" % tid)
    elif a.sub == "list":
        rows = [dict(r, owner=(r["owner_session_id"] or "-")[:8]) for r in tasks.listing(conn, a.status)]
        _print_rows(rows, ["id", "status", "risk", "task_class", "priority", "claimed_by", "owner", "title"])
    elif a.sub == "claim":
        t = tasks.claim(conn, _actor(a), a.cls.split(",") if a.cls else None)
        print(json.dumps(dict(t), ensure_ascii=False, indent=1) if t else "進められるタスクはありません")
    elif a.sub in ("done", "review-request", "review", "fail", "progress"):
        try:                                                    # #41: refused transitions say why, exit 3
            if a.sub == "done":
                tasks.complete(conn, a.id, _actor(a), a.result or "", a.handoff or "", session_id=_session(a))
            elif a.sub == "review-request":
                tasks.submit_for_review(conn, a.id, _actor(a), a.result or "", a.handoff or "", a.reviewer,
                                        session_id=_session(a))
            elif a.sub == "review":
                tasks.review(conn, a.id, _actor(a), a.accept, a.notes or "")
            elif a.sub == "fail":
                tasks.fail(conn, a.id, _actor(a), a.error, session_id=_session(a))
            else:
                tasks.set_progress(conn, a.id, a.text, _actor(a), session_id=_session(a))
        except (tasks.TaskOwned, ValueError, PermissionError) as e:
            print("できません：%s" % e)
            raise SystemExit(3)
    elif a.sub == "show":
        print(json.dumps(dict(tasks.get(conn, a.id)), ensure_ascii=False, indent=1))
    elif a.sub == "start":
        try:
            path, branch = autopilot.start_task(conn, a.id, _actor(a), _session(a))
        except tasks.TaskOwned as e:
            print("開始できません：%s。所有者に任せてください。" % e)
            raise SystemExit(3)
        except (ValueError, PermissionError) as e:            # not open, waiting, L2: say why, no traceback
            print("開始できません：%s。%s" % (e, START_HINTS.get(_status(conn, a.id), "")))
            raise SystemExit(3)
        print("作業場所：%s（ブランチ %s）" % (path, branch))
    elif a.sub == "resume":
        try:
            tasks.resume(conn, a.id, _actor(a), a.reason or "")
        except (ValueError, PermissionError) as e:
            print("戻せません：%s。" % e)
            raise SystemExit(3)
        print("タスク #%d を待ち行列に戻しました" % a.id)
    elif a.sub == "merge":
        t = tasks.get(conn, a.id)
        res = worker.merge_one(conn, t, worker.load_config(), _actor(a))
        print("タスク #%d の取り込み：%s（%s）" % (a.id, MERGE_RESULTS.get(res, res), tasks.get(conn, a.id)["merge_note"] or "-"))
    elif a.sub == "submit":
        ok, msg = autopilot.submit_task(conn, a.id, _actor(a), a.summary or "", session_id=_session(a))
        print(msg if ok else "提出できません：" + msg)
        if not ok:
            raise SystemExit(1)


def _session(a):
    return getattr(a, "session", None) or autopilot.current_session_id()


def cmd_goal(a, conn):
    sid = _session(a)
    if a.sub == "set":
        ids = [int(x) for x in a.tasks.split(",")] if a.tasks else None
        print(json.dumps(autopilot.set_goal(conn, a.text or "", ids, sid, actor=_actor(a)), ensure_ascii=False))
    elif a.sub == "clear":
        autopilot.clear_goal(conn, sid, _actor(a), "cleared by command")
        print("ゴールを消しました")
    elif a.sub == "project":
        if a.text:
            autopilot.set_project_goal(conn, a.text, _actor(a))
        print(json.dumps(autopilot.get_project_goal(conn), ensure_ascii=False))
    else:
        g = autopilot.get_goal(conn, sid)
        print(json.dumps(g, ensure_ascii=False) if g else "会話 %s にゴールはありません" % (sid or "-"))
        for t in autopilot.goal_tasks(conn, g):
            print("#%d [%s] 所有 %s %s" % (t["id"], t["status"], (t["owner_session_id"] or "-")[:8], t["title"]))


def cmd_session(a, conn):
    sid = _session(a)
    if a.sub == "role":
        s = autopilot.set_role(conn, sid, a.role, actor=_actor(a))
        print("会話 %s の役割を %s にしました" % (sid[:8], s["role"]))
    elif a.sub == "stop":
        n = autopilot.request_stop(conn, sid, actor=_actor(a), everyone=a.all)
        print("停止を要求しました（%d 件の会話）" % n)
    elif a.sub == "list":
        for r in conn.execute("SELECT session_id, role, goal_text, goal_tasks, stop_requested, heartbeat_at "
                              "FROM sessions ORDER BY heartbeat_at DESC LIMIT 20"):
            print("%s | %s | %s | %s | stop=%d | %s" % (r["session_id"][:8], r["role"], r["goal_text"] or "-",
                                                         r["goal_tasks"], r["stop_requested"],
                                                         time.strftime("%m-%d %H:%M", time.localtime(r["heartbeat_at"]))))
    else:
        s = autopilot.get_session(conn, sid)
        print(json.dumps(s, ensure_ascii=False, default=str) if s else "会話 %s には役割がありません（相談）" % (sid or "-"))


def cmd_hook(a, conn):
    """Claude Code hooks (project .claude/settings.json). Never raise: a broken hook must not trap a session."""
    import sys
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        event = {}
    try:
        if a.event == "stop":
            out = autopilot.stop_hook(conn, event)
            if out:
                print(json.dumps(out, ensure_ascii=False))
        elif a.event == "prompt":
            autopilot.prompt_hook(conn, event)
        elif a.event == "heartbeat":
            autopilot.heartbeat_hook(conn, event)
        elif a.event == "session-end":
            autopilot.session_end_hook(conn, event)
        elif a.event == "session-start":
            ctx = autopilot.session_context(conn, source=event.get("source", ""), session_id=event.get("session_id"))
            if ctx:
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                         "additionalContext": ctx}}, ensure_ascii=False))
        elif a.event == "pre-compact":
            if not os.environ.get("FCMACC_NO_AUTOPILOT"):
                print(autopilot.compact_instructions(conn, event.get("session_id")))
        elif a.event == "task-completed":
            s = autopilot.get_session(conn, event.get("session_id"))
            if os.environ.get("FCMACC_NO_AUTOPILOT") or not s or s["role"] not in autopilot.AUTO_ROLES:
                return                         # consultations and unknown sessions: no test run, no cost
            ok, tail = autopilot.run_verify(autopilot.load_config())
            if not ok:
                sys.stderr.write("完成条件（テスト）が不合格です。直してから完了にしてください：%s\n%s"
                                 % (event.get("task_subject", ""), tail))
                raise SystemExit(2)
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        audit.log(conn, "autopilot", "autopilot.hook_error", "%s: %s" % (a.event, str(e)[:300]))


def cmd_log(a, conn):
    audit.log(conn, _actor(a), a.kind, a.summary, task_id=a.task)


def cmd_audit(a, conn):
    if a.sub == "verify":
        ok, msg = audit.verify(conn)
        print(("正常：" if ok else "改ざんか破損の疑い：") + msg)
        mok = None
        if audit.mirror_applies():                              # #40
            mok, mmsg = audit.verify_mirror(conn)
            print({True: "git の写しと一致：", False: "git の写しと不一致：", None: "git の写しとの照合なし："}[mok] + mmsg)
        sys.exit(0 if ok and mok is not False else 1)
    for e in audit.tail(conn, a.n):
        print(time.strftime("%m-%d %H:%M:%S", time.localtime(e["ts"])), e["actor"], e["kind"], e["summary"])


def cmd_memory(a, conn):
    if a.sub == "dedup":
        pairs = memory.dedup(conn, a.threshold, actor=a.actor or "claude:dedup", apply=not a.dry_run)
        print("ほぼ重複 %d 件を%s" % (len(pairs), "見つけました" if a.dry_run else "古い側として整理しました"))
        return
    if a.sub == "curate":
        if a.dry_run:
            for o, n in curate.candidates(conn, a.max):
                print("#%d %s  ->  #%d %s" % (o["id"], o["title"], n["id"], n["title"]))
            return
        print(json.dumps(curate.run(conn, ingest.load_config(), a.max, actor=a.actor or "claude:curate"), ensure_ascii=False))
        return
    if a.sub == "export":
        print(json.dumps(memory.export_markdown(conn, paths.RECORDS_DIR / "knowledge"), ensure_ascii=False))
        return
    if a.sub == "add":
        print("記憶 #%s を追加しました" % memory.add(conn, a.title, a.body, a.kind, a.source or "", _actor(a), a.confidence))
    else:
        for r in memory.search(conn, a.query, a.limit):
            print("#%d [%s/%s]%s %s — %s (src: %s, %s)" % (
                r["id"], r["kind"], r["confidence"], "【未検証の抽出】" if memory.is_extracted(conn, r) else "",
                r["title"], r["body"][:160].replace("\n", " "), r["source"], r["observed_at"]))


def _ref(s):
    origin, _, ext = s.partition(":")
    if origin not in ("codex", "claude") or not ext:
        raise SystemExit("codex:<ID> か claude:<ID> の形で指定してください（指定：%r）" % s)
    return origin, ext


def cmd_ingest(a, conn):
    if a.sub == "catalog":
        print(json.dumps(ingest.catalog(conn, actor=_actor(a)), ensure_ascii=False))
    elif a.sub == "nightly":
        print(time.strftime("%Y-%m-%d %H:%M:%S"),
              json.dumps(ingest.nightly(conn, actor=a.actor or "scheduler", limit=a.top or None), ensure_ascii=False))
    elif a.sub == "stats":
        _print_rows(ingest.stats(conn), ["origin", "status", "n", "tokens"])
    elif a.sub == "list":
        sql, args = "SELECT * FROM ingest_sources WHERE 1=1", []
        for col in ("origin", "status"):
            if getattr(a, col):
                sql += " AND %s=?" % col; args.append(getattr(a, col))
        if a.project:
            sql += " AND project LIKE ?"; args.append("%" + a.project + "%")
        sql += " ORDER BY %s DESC LIMIT ?" % ("tokens" if a.order == "tokens" else "updated_at")
        for r in conn.execute(sql, args + [a.limit]):
            print("%s:%s  %s  %5.1fM tok  %-10s  %s  | %s" % (r["origin"], r["ext_id"], str(r["updated_at"])[:10],
                  r["tokens"] / 1e6, r["status"], Path(r["project"] or "-").name, r["title"][:60]))
    elif a.sub == "extract":
        refs = [_ref(x) for x in a.refs]
        if a.top:
            sql, args = "SELECT origin, ext_id FROM ingest_sources WHERE status='cataloged' AND note=''", []
            if a.project:
                sql += " AND project LIKE ?"; args.append("%" + a.project + "%")
            refs += [(r[0], r[1]) for r in conn.execute(sql + " ORDER BY tokens DESC LIMIT ?", args + [a.top])]
        done = [f for f in (ingest.extract(conn, o, e) for o, e in refs) if f]
        audit.log(conn, _actor(a), "ingest.extract", "%d digest(s) written, %d skipped" % (len(done), len(refs) - len(done)))
        print("抽出 %d / %d 件（要約の元は %s）" % (len(done), len(refs), ingest.INGEST_DIR))
    elif a.sub == "summarize":
        refs = [_ref(x) for x in a.refs]
        if a.top:
            refs += [(r[0], r[1]) for r in conn.execute(
                "SELECT origin, ext_id FROM ingest_sources WHERE status='extracted' AND note=''"
                " ORDER BY tokens DESC LIMIT ?", (a.top,))]
        for o, e in refs:
            try:
                res = ingest.summarize(conn, o, e, live=a.live)
            except (adapters.PolicyError, ValueError) as err:
                res = {"skipped": str(err)}
            print("%s:%s" % (o, e), json.dumps(res, ensure_ascii=False)[:200], flush=True)


def cmd_usage(a, conn):
    if a.sub == "collect":
        rl, cl, alerts = usage.collect(conn)
        print(json.dumps({"codex_rate_limits": rl, "alerts": alerts}, ensure_ascii=False, indent=1))
        sys.exit(2 if any(l == "critical" for l, _ in alerts) else 0)
    elif a.sub == "codex":
        print(json.dumps(usage.codex_threads_summary(a.days), ensure_ascii=False, indent=1))
    elif a.sub == "claude":
        print(json.dumps(usage.claude_summary(a.days), ensure_ascii=False, indent=1))
    elif a.sub == "watch":
        notified, alerts = watch.run(conn, actor=a.actor or "scheduler")
        print(time.strftime("%Y-%m-%d %H:%M:%S"), "alerts=%d" % len(alerts), "notified=%s" % notified)


def cmd_schedule(a, conn):
    jobs = [a.job] if a.job else list(schedule.JOBS)
    for j in jobs:
        if a.sub == "install":
            print("登録しました：", schedule.install(j))
            audit.log(conn, _actor(a), "schedule.install", "launchd job %s installed" % schedule.label(j))
        elif a.sub == "uninstall":
            print("外しました：", schedule.uninstall(j))
            audit.log(conn, _actor(a), "schedule.uninstall", "launchd job %s removed" % schedule.label(j))
        elif a.sub == "status":
            print(json.dumps(schedule.status(j), ensure_ascii=False))
        else:
            print(json.dumps(schedule.build_plist(j), ensure_ascii=False, indent=1))


def cmd_mcp(a, conn):
    mcp_server.serve(conn)


def cmd_worker(a, conn):
    if a.sub == "run":
        live = True if a.live else (False if a.dry_run else None)
        out = worker.run(conn, live=live, max_tasks=a.max, actor=a.actor or "worker")
        print(time.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(out, ensure_ascii=False))
    elif a.sub == "status":
        rl = usage.codex_latest_rate_limits()
        st = breaker.refresh(conn, actor=_actor(a), rl=rl)
        print(json.dumps({"breakers": st, "quota": breaker.quota_view(conn, rl=rl)}, ensure_ascii=False, indent=1))
    elif a.sub == "reset":
        breaker.close(conn, a.agent, actor=_actor(a), reason="manual reset")
        print("回路遮断を解除しました：", a.agent)


def cmd_receipt(a, conn):
    if a.sub == "scan":
        print(time.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(receipts.scan(conn, actor=a.actor or "claude:receipts"),
                                                            ensure_ascii=False))
    elif a.sub == "list":
        sql = "SELECT id, status, date, vendor, total, account, confidence FROM receipts"
        rows = conn.execute(sql + (" WHERE status=?" if a.status else "") + " ORDER BY id DESC LIMIT 100",
                            (a.status,) if a.status else ()).fetchall()
        _print_rows(rows, ["id", "status", "date", "vendor", "total", "account", "confidence"])
    elif a.sub == "show":
        r = conn.execute("SELECT * FROM receipts WHERE id=?", (a.id,)).fetchone()
        print(json.dumps(dict(r), ensure_ascii=False, indent=1) if r else "見つかりません")
    elif a.sub == "confirm":
        receipts.confirm(conn, a.id, _actor(a), date=a.date, vendor=a.vendor, total=a.total, tax=a.tax,
                         account=a.account, memo=a.memo)
        print("レシート #%d を確定しました" % a.id)
    elif a.sub == "reject":
        receipts.reject(conn, a.id, _actor(a), a.memo or "")
        print("レシート #%d を却下しました" % a.id)
    elif a.sub == "export":
        path, n = receipts.export_month(conn, a.month or time.strftime("%Y-%m"))
        print(path, "（%d 行）" % n)


def cmd_statement(a, conn):
    if a.sub == "import":
        if not a.account:
            sys.exit("--account を指定してください（例：--account 楽天カード）")
        with open(a.file, "rb") as f:
            res = statements.import_csv(conn, f.read(), a.account, source_file=os.path.basename(a.file), actor=_actor(a))
        res.update(statements.match(conn))
        print(json.dumps(res, ensure_ascii=False))
    elif a.sub == "match":
        print(json.dumps(statements.match(conn), ensure_ascii=False))
    elif a.sub == "list":
        sql = "SELECT id, account, date, amount, status, receipt_id, description FROM statements"
        where = " WHERE status='unmatched' AND amount < 0" if a.missing else ""
        _print_rows(conn.execute(sql + where + " ORDER BY date DESC LIMIT 200").fetchall(),
                    ["id", "account", "date", "amount", "status", "receipt_id", "description"])


def cmd_mail(a, conn):
    if a.sub == "triage":
        cfg = mail.load_config()
        if a.no_drafts:
            cfg["create_drafts"] = False
        if a.max:
            cfg["max_threads"] = a.max
        live = False if a.dry_run else None
        print(time.strftime("%Y-%m-%d %H:%M:%S"),
              json.dumps(mail.triage(conn, cfg, live=live, actor=a.actor or "claude:mail"), ensure_ascii=False))
    elif a.sub == "list":
        where = " WHERE status='open'" if a.open else ""
        rows = conn.execute("SELECT id, date, priority, category, draft, sender, subject, summary FROM mail_items" + where +
                            " ORDER BY CASE priority WHEN '高' THEN 0 WHEN '中' THEN 1 ELSE 2 END, id DESC LIMIT 100").fetchall()
        _print_rows(rows, ["id", "date", "priority", "category", "draft", "sender", "subject", "summary"])
    elif a.sub == "done":
        conn.execute("UPDATE mail_items SET status='done' WHERE id=?", (a.id,))
        print("メール #%d を対応済みにしました" % a.id)


def cmd_site(a, conn):
    if a.sub == "refresh":
        print(json.dumps(sitekb.refresh(conn, actor=a.actor or "scheduler"), ensure_ascii=False))
    elif a.sub == "search":
        for r in sitekb.search(conn, " ".join(a.words), a.limit):
            print("== %s ｜ %s\n%s\n%s\n" % (r["title"], r["heading"], r["url"], r["text"][:400]))
    elif a.sub == "pages":
        _print_rows(conn.execute("SELECT url, title, chars, datetime(fetched_at,'unixepoch','localtime') AS fetched "
                                 "FROM site_pages ORDER BY url").fetchall(), ["url", "title", "chars", "fetched"])


def cmd_confine(a, conn):
    """Probe what the test sandbox stops (writes outside, network, ~/.ssh, the rest of home). Exit 1 unless it holds."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="fcmacc-confine-check-") as d:
        out = confine.selfcheck(d)
    print(json.dumps(out, ensure_ascii=False))
    if out.get("ok") and getattr(a, "tests", False):                  # #32: the whole suite, inside
        where = a.dir or str(paths.ROOT)
        res = confine.suite(where)
        if not res["available"]:
            print("テスト一式：サンドボックスが使えないため実行しなかった")
        else:
            print("テスト一式（%s）：%s、%d件" % (where, "合格" if res["ok"] else "不合格", res["ran"]))
            if not res["ok"]:
                print(res.get("reason") or res["tail"])
        out["ok"] = res["ok"]
    if not out.get("ok"):
        raise SystemExit(1)


def cmd_handoff(a, conn):
    n, lim, over = handoff.check()
    print("handoff/CURRENT.md: 約%dトークン（上限%d）%s" % (n, lim, "【超過】" if over else "OK"))
    if over:
        print(handoff.warning())
        raise SystemExit(1)


def cmd_disk(a, conn):
    if a.sub == "status":
        cfg = disk.load_config()
        print("空き %.1fGB" % (disk.free_bytes() / disk.GB), disk.alerts(cfg) or "")
    elif a.sub == "plan":
        mpath, _j, data = disk.plan(conn, actor=a.actor or "claude:disk")
        print(mpath.read_text(encoding="utf-8"))
    elif a.sub == "request":
        print("承認 #%d を依頼しました（決めるのは人：bin/fcmacc --actor human:<名前> approval approve <番号>）"
              % disk.request(conn, actor=a.actor or "claude:disk"))
    elif a.sub == "apply":
        print(json.dumps(disk.apply(conn, a.id, actor=a.actor or "claude:disk"), ensure_ascii=False))


def cmd_approval(a, conn):
    if a.sub == "list":
        _print_rows(conn.execute("SELECT id, status, task_id, requested_by, decided_by, action, reason FROM approvals "
                                 "ORDER BY id DESC LIMIT 30").fetchall(),
                    ["id", "status", "task_id", "requested_by", "decided_by", "action", "reason"])
    else:
        try:
            tasks.decide_approval(conn, a.id, a.sub == "approve", a.actor or "")
        except (ValueError, PermissionError) as e:            # #39: unknown, already decided, not a human
            print("決められません：%s" % e)
            raise SystemExit(3)
        print("承認 #%d を%s" % (a.id, "承認しました" if a.sub == "approve" else "却下しました"))


def cmd_review(a, conn):
    from . import relay
    if a.sub == "packet":
        ids = [int(x) for x in a.tasks.split(",")] if a.tasks else None
        path, ids = relay.packet(conn, ids, actor=a.actor or "claude:relay")
        print("レビュー待ちのタスクはありません" if not path else "%s（対象 %s）" % (path, "、".join("#%d" % i for i in ids)))
    else:
        text = sys.stdin.read() if a.file in (None, "-") else open(a.file, encoding="utf-8").read()
        print(json.dumps(relay.import_verdicts(conn, text, reviewer=a.reviewer, actor=a.actor), ensure_ascii=False))


def cmd_agents(a, conn):
    print(json.dumps(adapters.available_agents(), ensure_ascii=False, indent=1))


def cmd_report(a, conn):
    if a.brief:
        kind = "evening" if a.evening else "morning"
        if a.notify:
            if kind == "morning":
                report.write_and_notify(conn, notifier=lambda t, m: None, actor=a.actor or "scheduler")
            path, used_ai = secretary.write_and_notify(conn, kind, actor=a.actor or "scheduler")
            print(path, "（AIで要約）" if used_ai else "（AIなし）")
        else:
            print(secretary.brief(conn, kind)[0])
        return
    if a.notify:
        path, short = report.write_and_notify(conn, actor=a.actor or "scheduler")
        print(path, short)
    else:
        print(report.daily(conn)[0])


def cmd_route(a, conn):
    rl = usage.codex_latest_rate_limits() if not a.offline else None
    quota = breaker.quota_view(conn, rl=rl)
    print(json.dumps(router.choose(a.task_class, quota, a.escalate), ensure_ascii=False, indent=1))


def cmd_run(a, conn):
    res = adapters.run(conn, a.agent, a.prompt, a.model, a.effort, a.cwd, a.task, live=a.live, actor=_actor(a))
    print(json.dumps(res, ensure_ascii=False, indent=1))


def cmd_backup(a, conn):
    if a.sub == "now":
        dest = db.backup(conn)
        ok, d = db.drill(dest, conn)
        print("バックアップ：", dest, "｜復元訓練：", "合格" if ok else "失敗", json.dumps(d["counts"]))
        audit.log(conn, _actor(a), "system.backup", "database backup created, restore drill %s" % ("ok" if ok else "FAILED"),
                  detail=d)
        if not ok:
            watch.notify_macos("FCM AI Command Center", "バックアップの復元訓練に失敗しました: %s" % dest.name)
            sys.exit(1)
    elif a.sub == "drill":
        files = sorted(paths.BACKUP_DIR.glob("fcmacc-*.db"))
        src = a.file or (files[-1] if files else None)
        if not src:
            sys.exit("バックアップが見つかりません")
        ok, d = db.drill(src, conn)
        print(json.dumps({"ok": ok, **d}, ensure_ascii=False, indent=1))
        sys.exit(0 if ok else 1)
    elif a.sub == "restore":
        if not _actor(a).startswith("human:"):         # #44: replacing the live DB is a person's decision
            print("復元できません：DB の復元は人が行います（--actor human:<名前>）")
            raise SystemExit(3)
        r = db.restore(a.file)
        ok, msg = audit.verify(r)
        # #44: the restore itself is recorded in the restored DB (the replaced one is kept aside)
        audit.log(r, _actor(a), "db.restore", "database restored from %s (previous DB kept at %s)" % (
            a.file, r.kept or "-"), detail={"source": str(a.file), "kept": str(r.kept or ""), "audit_ok": ok})
        print("復元しました：", a.file)
        print("復元前の DB の控え：", r.kept or "なし（空の DB だった）")
        print("復元した DB の監査ログ：", msg)


def cmd_recover(a, conn):
    n = tasks.requeue_expired(conn)
    ok, msg = audit.verify(conn)
    print("期限切れで待ち行列に戻したタスク：", n, "｜整合性：", db.integrity_check(conn), "｜監査ログ：", msg)


class _JaFormatter(argparse.HelpFormatter):
    """`usage:` in Japanese (#27). The rest of argparse's own wording comes from gettext and stays as is."""

    def add_usage(self, usage, actions, groups, prefix=None):
        return super().add_usage(usage, actions, groups, "使い方：" if prefix is None else prefix)


class _JaParser(argparse.ArgumentParser):
    """ArgumentParser with Japanese help headings (#27). Subcommand parsers inherit it (parser_class)."""

    def __init__(self, *args, **kw):
        kw.setdefault("add_help", False)
        kw.setdefault("formatter_class", _JaFormatter)
        super().__init__(*args, **kw)
        self._positionals.title = "引数"
        self._optionals.title = "オプション"
        self.add_argument("-h", "--help", action="help", default=argparse.SUPPRESS, help="この説明を出して終わる")

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "%s: エラー：%s\n" % (self.prog, _error_ja(message)))


# argparse's own error wording (Python 3.9+) in Japanese (#30). Matched whole; anything else is shown as is.
_ERRORS_JA = (
    (r"the following arguments are required: (.+)", "次の引数が必要です：{0}"),
    (r"unrecognized arguments: (.+)", "知らない引数です：{0}"),
    (r"invalid choice: (.+?) \(choose from (.+)\)", "選べない値です：{0}（選べるのは {1}）"),
    (r"invalid (\w+) value: (.+)", "{0} として読めない値です：{1}"),
    (r"expected one argument", "値が1つ必要です"),
    (r"expected at most one argument", "値は1つまでです"),
    (r"expected at least one argument", "値が1つ以上必要です"),
    (r"expected (\d+) arguments?", "値が{0}つ必要です"),
    (r"not allowed with argument (.+)", "引数 {0} と一緒には使えません"),
    (r"one of the arguments (.+) is required", "次のどれか1つが必要です：{0}"),
    (r"ambiguous option: (.+?) could match (.+)", "どれのことか決められないオプションです：{0}（候補 {1}）"),
)


def _error_ja(message):
    import re
    prefix = ""
    m = re.fullmatch(r"argument (.+?): (.+)", message, re.S)
    if m:
        prefix, message = "引数 %s：" % m.group(1), m.group(2)
    for pattern, text in _ERRORS_JA:
        hit = re.fullmatch(pattern, message, re.S)
        if hit:
            return prefix + text.format(*hit.groups())
    return prefix + message


def build_parser():
    p = _JaParser(prog="fcmacc", description="FCM AI Command Center の中核コマンド（タスク・記憶・監査ログ・定期実行）")
    p.add_argument("--actor", help="誰の操作か。例：claude:fable-5.2、codex:gpt-6-astra、human:owner")
    sp = p.add_subparsers(dest="cmd", required=True, metavar="コマンド")

    sp.add_parser("init", help="データベースを用意する（初回）")

    t = sp.add_parser("task", help="タスク表：積む・一覧・開始・提出・取り込み（docs/08・docs/14）")
    ts = t.add_subparsers(dest="sub", required=True, metavar="操作")
    x = ts.add_parser("add", help="タスクを積む")
    x.add_argument("title", help="題名"); x.add_argument("--body", help="本文（仕様・完了条件）")
    x.add_argument("--cls", default="general", help="区分（既定 general）")
    x.add_argument("--priority", type=int, default=50, help="優先度（大きいほど先。既定 50）")
    x.add_argument("--risk", default="L0", choices=["L0", "L1", "L2"], help="リスク区分（docs/05。既定 L0）")
    x.add_argument("--after", help="前提タスクの番号（カンマ区切り）")
    x = ts.add_parser("list", help="一覧を出す"); x.add_argument("--status", help="この状態だけ（例 queued・review）")
    x = ts.add_parser("claim", help="次に進められるタスクを取る（無人ワーカー用）")
    x.add_argument("--cls", help="取る区分（カンマ区切り）")
    x = ts.add_parser("done", help="完了にする")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("--result", help="結果")
    x.add_argument("--handoff", help="引き継ぎメモ")
    x = ts.add_parser("review-request", help="レビューに回す")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("--reviewer", required=True, help="レビュー担当")
    x.add_argument("--result", help="結果"); x.add_argument("--handoff", help="引き継ぎメモ")
    x = ts.add_parser("review", help="レビューの判定を記録する")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("--accept", action="store_true", help="合格（付けなければ不合格）")
    x.add_argument("--notes", help="指摘")
    x = ts.add_parser("fail", help="失敗として記録する")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("error", help="失敗の内容")
    x = ts.add_parser("show", help="1件の詳細を出す"); x.add_argument("id", type=int, help="タスク番号")
    x = ts.add_parser("start", help="この会話で所有権を取り（排他）、作業用ブランチを用意する（docs/14）")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("--session", help="会話のID（既定は今の会話）")
    x = ts.add_parser("submit", help="作業用ブランチでテストし、合格ならコミットして別ベンダーのレビューに回す")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("--summary", help="レビュー担当への説明")
    x.add_argument("--session", help="会話のID（既定は今の会話）")
    x = ts.add_parser("progress", help="途中の状態を残す（次の所有者が続きから始められる）")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("text", help="進み具合")
    x = ts.add_parser("resume", help="BLOCKED で保留にしたタスクを待ち行列に戻す（承認待ちのものは不可）")
    x.add_argument("id", type=int, help="タスク番号"); x.add_argument("--reason", help="戻す理由")
    x = ts.add_parser("merge", help="レビュー合格のタスクを main へ取り込む（テスト・衝突の扱い・push）")
    x.add_argument("id", type=int, help="タスク番号")
    x = sp.add_parser("goal", help="ゴール（docs/14）：set・clear・status はこの会話のゴール、project はプロジェクトの目標")
    x.add_argument("sub", choices=["set", "clear", "status", "project"], help="操作")
    x.add_argument("text", nargs="?", help="ゴールの文")
    x.add_argument("--tasks", help="この会話が進めるタスクの番号（カンマ区切り。set では必須）")
    x.add_argument("--session", help="会話のID（既定は今の会話）")
    x = sp.add_parser("session", help="会話の役割（docs/14）。役割のない会話は相談扱い")
    x.add_argument("sub", choices=["role", "show", "stop", "list"], help="操作")
    x.add_argument("role", nargs="?", choices=list(autopilot.ROLES), help="役割（role のとき）")
    x.add_argument("--session", help="会話のID（既定は今の会話）")
    x.add_argument("--all", action="store_true", help="stop のとき：ゴールを持つすべての会話を止める")
    x = sp.add_parser("hook", help="Claude Code のフックの入口（事象の JSON を標準入力から読む）")
    x.add_argument("event", choices=["stop", "session-start", "pre-compact", "task-completed", "prompt", "heartbeat",
                                     "session-end"], help="事象")

    x = sp.add_parser("log", help="監査ログに1件記録する")
    x.add_argument("kind", help="種類（例 decision・verify）"); x.add_argument("summary", help="要約")
    x.add_argument("--task", type=int, help="関係するタスク番号")

    x = sp.add_parser("audit", help="監査ログ：tail は直近の表示、verify は改ざん・破損の検査")
    x.add_argument("sub", choices=["tail", "verify"], help="操作"); x.add_argument("-n", type=int, default=20, help="表示する件数")

    m = sp.add_parser("memory", help="共有メモリ：追加・検索・重複整理・書き出し")
    ms = m.add_subparsers(dest="sub", required=True, metavar="操作")
    x = ms.add_parser("add", help="1件追加する")
    x.add_argument("title", help="題名"); x.add_argument("body", help="本文")
    x.add_argument("--kind", default="note", help="種類（既定 note）"); x.add_argument("--source", help="出典")
    x.add_argument("--confidence", default="medium", choices=["high", "medium", "low"], help="確からしさ（既定 medium）")
    x = ms.add_parser("search", help="検索する")
    x.add_argument("query", help="検索語"); x.add_argument("--limit", type=int, default=10, help="件数（既定 10）")
    x = ms.add_parser("dedup", help="ほぼ重複する記憶を整理する")
    x.add_argument("--threshold", type=float, default=0.5, help="似ている度合いのしきい値（既定 0.5）")
    x.add_argument("--dry-run", action="store_true", help="見つけるだけで変えない")
    ms.add_parser("export", help="records/knowledge へ Markdown で書き出す")
    x = ms.add_parser("curate", help="小さなモデルに、新しい記憶で置き換わった古い記憶を印付けさせる")
    x.add_argument("--max", type=int, default=50, help="調べる件数の上限（既定 50）")
    x.add_argument("--dry-run", action="store_true", help="候補を出すだけで変えない")

    u = sp.add_parser("usage", help="利用枠：collect は確認（critical なら終了コード2）、watch は監視と通知")
    u.add_argument("sub", choices=["collect", "codex", "claude", "watch"], help="操作")
    u.add_argument("--days", type=int, default=7, help="集計する日数（既定 7）")

    x = sp.add_parser("route", help="区分と利用枠から、使うAIを選ぶ")
    x.add_argument("task_class", help="タスクの区分"); x.add_argument("--escalate", type=int, default=0, help="強める段数")
    x.add_argument("--offline", action="store_true", help="Codex の枠を読みに行かない")

    x = sp.add_parser("run", help="AIを1回呼ぶ（既定は試し実行）")
    x.add_argument("agent", choices=["codex", "claude"], help="呼ぶAI"); x.add_argument("prompt", help="指示")
    x.add_argument("--model", help="モデル"); x.add_argument("--effort", help="推論強度")
    x.add_argument("--cwd", help="作業フォルダ"); x.add_argument("--task", type=int, help="関係するタスク番号")
    x.add_argument("--live", action="store_true", help="実際に実行する（既定は試し実行）")

    b = sp.add_parser("backup", help="データベースのバックアップ：now は作成と復元訓練、drill は訓練だけ、restore は復元")
    b.add_argument("sub", choices=["now", "restore", "drill"], help="操作"); b.add_argument("--file", help="バックアップのファイル")
    sp.add_parser("recover", help="期限切れの所有を待ち行列に戻し、整合性と監査ログを検査する")

    x = sp.add_parser("schedule", help="launchd の定期実行：登録・解除・状態・中身（docs/06）")
    x.add_argument("sub", choices=["install", "uninstall", "status", "show"], help="操作")
    x.add_argument("--job", choices=sorted(schedule.JOBS), help="対象のジョブ（省略時はすべて）")

    sp.add_parser("mcp", help="共有メモリの MCP サーバーを標準入出力で動かす")

    x = sp.add_parser("worker", help="無人ワーカーと利用枠の回路遮断（docs/08）")
    x.add_argument("sub", choices=["run", "status", "reset"], help="操作")
    x.add_argument("agent", nargs="?", choices=list(breaker.AGENTS), help="reset のとき：回路遮断を解除するAI")
    x.add_argument("--live", action="store_true", help="実際に実行する"); x.add_argument("--dry-run", action="store_true", help="試し実行")
    x.add_argument("--max", type=int, help="1回に扱うタスクの上限")

    sp.add_parser("agents", help="入っている・有効なAIのCLIを出す")
    x = sp.add_parser("review", help="API のないレビュー担当（Muse など）へのリレー（docs/08）")
    x.add_argument("sub", choices=["packet", "import"], help="packet は依頼ファイルを作る、import は判定を取り込む")
    x.add_argument("file", nargs="?", help="import のとき：答えのファイル（- なら標準入力）")
    x.add_argument("--tasks", help="packet のとき：対象のタスク番号（カンマ区切り）")
    x.add_argument("--reviewer", default="muse", help="判定の記録に使うレビュー担当（既定 muse）")
    x = sp.add_parser("confine", help="作業用ブランチのテストを包むサンドボックスを確かめる（docs/14、#23）")
    x.add_argument("sub", choices=["check"], help="操作")
    x.add_argument("--tests", action="store_true", help="テスト一式も包んだ中で走らせる（#32）")
    x.add_argument("--dir", help="--tests のとき：テストを走らせるフォルダ（既定はリポジトリ）")
    x = sp.add_parser("handoff", help="handoff/CURRENT.md が2,000トークン以内か確かめる")
    x.add_argument("sub", choices=["check"], help="操作")
    x = sp.add_parser("disk", help="ディスクの監視と、承認つきのバックアップ整理（docs/13）")
    x.add_argument("sub", choices=["status", "plan", "request", "apply"], help="操作")
    x.add_argument("id", nargs="?", type=int, help="apply のとき：承認の番号")
    x = sp.add_parser("approval", help="L2 の承認：一覧・承認・却下（承認と却下は --actor human:<名前> が必要）")
    x.add_argument("sub", choices=["list", "approve", "reject"], help="操作"); x.add_argument("id", nargs="?", type=int, help="承認の番号")
    x = sp.add_parser("site", help="公式サイトの規定集：更新・検索・ページ一覧（docs/12）")
    x.add_argument("sub", choices=["refresh", "search", "pages"], help="操作"); x.add_argument("words", nargs="*", help="検索語")
    x.add_argument("--limit", type=int, default=8, help="件数（既定 8）")
    x = sp.add_parser("mail", help="メールの分類と返信の下書き。送信はしない（docs/10）")
    x.add_argument("sub", choices=["triage", "list", "done"], help="操作"); x.add_argument("id", nargs="?", type=int, help="done のとき：メールの番号")
    x.add_argument("--dry-run", action="store_true", help="試し実行"); x.add_argument("--no-drafts", action="store_true", help="下書きを作らない")
    x.add_argument("--max", type=int, help="扱うスレッドの上限"); x.add_argument("--open", action="store_true", help="未対応だけ出す")
    x = sp.add_parser("statement", help="銀行・カードの明細CSVの取り込みとレシートの照合（docs/09）")
    x.add_argument("sub", choices=["import", "match", "list"], help="操作"); x.add_argument("file", nargs="?", help="import のとき：CSVファイル")
    x.add_argument("--account", help="口座・カードの呼び名（例 楽天カード）")
    x.add_argument("--missing", action="store_true", help="レシートが見つからない出金だけ出す")
    x = sp.add_parser("receipt", help="レシート：取り込み・確定・書き出し（docs/09）")
    x.add_argument("sub", choices=["scan", "list", "show", "confirm", "reject", "export"], help="操作")
    x.add_argument("id", nargs="?", type=int, help="レシートの番号"); x.add_argument("--status", help="この状態だけ")
    x.add_argument("--month", help="書き出す月（YYYY-MM）")
    x.add_argument("--date", help="日付"); x.add_argument("--vendor", help="店名")
    x.add_argument("--total", type=int, help="合計"); x.add_argument("--tax", type=int, help="消費税")
    x.add_argument("--account", help="勘定科目"); x.add_argument("--memo", help="メモ")
    x = sp.add_parser("report", help="直近24時間の朝の報告")
    x.add_argument("--notify", action="store_true", help="data/reports/<日付>.md に書いて macOS に通知する")
    x.add_argument("--brief", action="store_true", help="AIが書く秘書要約（docs/11）")
    x.add_argument("--evening", action="store_true", help="朝ではなく夕方の要約")

    g = sp.add_parser("ingest", help="過去のAIとの会話の取り込み（docs/07）")
    g.add_argument("sub", choices=["catalog", "stats", "list", "extract", "summarize", "nightly"], help="操作")
    g.add_argument("refs", nargs="*", help="codex:<ID> / claude:<ID>")
    g.add_argument("--origin", choices=["codex", "claude"], help="出所"); g.add_argument("--status", help="この状態だけ")
    g.add_argument("--project", help="プロジェクト名の一部")
    g.add_argument("--order", choices=["tokens", "updated"], default="tokens", help="並べ方（既定 tokens）")
    g.add_argument("--limit", type=int, default=20, help="件数（既定 20）")
    g.add_argument("--top", type=int, default=0, help="未処理の会話のうち大きい順に N 件を抽出・要約する")
    g.add_argument("--live", action="store_true", help="実際に要約する（オーナー承認済みの設定が必要）")
    return p


def main(argv=None):
    p = build_parser()

    a = p.parse_args(argv)
    if a.cmd == "hook" and os.environ.get("FCMACC_NO_AUTOPILOT"):
        return  # unattended runs (worker, ingest, mail): no autopilot, and no stray DB in a worktree
    conn = db.open_db()
    {"init": cmd_init, "task": cmd_task, "log": cmd_log, "audit": cmd_audit, "memory": cmd_memory,
     "usage": cmd_usage, "route": cmd_route, "run": cmd_run, "backup": cmd_backup, "recover": cmd_recover,
     "schedule": cmd_schedule, "mcp": cmd_mcp, "ingest": cmd_ingest,
     "worker": cmd_worker, "report": cmd_report, "agents": cmd_agents,
     "receipt": cmd_receipt, "statement": cmd_statement, "mail": cmd_mail, "site": cmd_site, "disk": cmd_disk, "handoff": cmd_handoff, "confine": cmd_confine, "approval": cmd_approval,
     "goal": cmd_goal, "session": cmd_session, "hook": cmd_hook, "review": cmd_review}[a.cmd](a, conn)


if __name__ == "__main__":
    main()
