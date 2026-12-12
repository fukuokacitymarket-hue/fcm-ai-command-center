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
                 "push-failed": "push に失敗（次回再試行）", "no-branch": "ブランチがありません"}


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
    elif a.sub == "done":
        tasks.complete(conn, a.id, _actor(a), a.result or "", a.handoff or "")
    elif a.sub == "review-request":
        tasks.submit_for_review(conn, a.id, _actor(a), a.result or "", a.handoff or "", a.reviewer)
    elif a.sub == "review":
        tasks.review(conn, a.id, _actor(a), a.accept, a.notes or "")
    elif a.sub == "fail":
        tasks.fail(conn, a.id, _actor(a), a.error)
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
    elif a.sub == "progress":
        tasks.set_progress(conn, a.id, a.text, _actor(a))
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
        sys.exit(0 if ok else 1)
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
            print("#%d [%s/%s] %s — %s (src: %s, %s)" % (r["id"], r["kind"], r["confidence"], r["title"],
                                                     r["body"][:160].replace("\n", " "), r["source"], r["observed_at"]))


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
    """Probe what the test sandbox stops (writes outside, network, ~/.ssh). Exit 1 unless it holds."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="fcmacc-confine-check-") as d:
        out = confine.selfcheck(d)
    print(json.dumps(out, ensure_ascii=False))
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
        tasks.decide_approval(conn, a.id, a.sub == "approve", a.actor or "")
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
        db.restore(a.file)
        print("復元しました：", a.file)


def cmd_recover(a, conn):
    n = tasks.requeue_expired(conn)
    ok, msg = audit.verify(conn)
    print("期限切れで待ち行列に戻したタスク：", n, "｜整合性：", db.integrity_check(conn), "｜監査ログ：", msg)


def main(argv=None):
    p = argparse.ArgumentParser(prog="fcmacc", description="FCM AI Command Center core CLI")
    p.add_argument("--actor", help="who is acting, e.g. claude:fable-5.2, codex:gpt-6-astra, human:owner")
    sp = p.add_subparsers(dest="cmd", required=True)

    sp.add_parser("init")

    t = sp.add_parser("task"); ts = t.add_subparsers(dest="sub", required=True)
    x = ts.add_parser("add"); x.add_argument("title"); x.add_argument("--body"); x.add_argument("--cls", default="general")
    x.add_argument("--priority", type=int, default=50); x.add_argument("--risk", default="L0", choices=["L0", "L1", "L2"])
    x.add_argument("--after", help="comma-separated task ids this task depends on")
    x = ts.add_parser("list"); x.add_argument("--status")
    x = ts.add_parser("claim"); x.add_argument("--cls")
    x = ts.add_parser("done"); x.add_argument("id", type=int); x.add_argument("--result"); x.add_argument("--handoff")
    x = ts.add_parser("review-request"); x.add_argument("id", type=int); x.add_argument("--reviewer", required=True)
    x.add_argument("--result"); x.add_argument("--handoff")
    x = ts.add_parser("review"); x.add_argument("id", type=int); x.add_argument("--accept", action="store_true"); x.add_argument("--notes")
    x = ts.add_parser("fail"); x.add_argument("id", type=int); x.add_argument("error")
    x = ts.add_parser("show"); x.add_argument("id", type=int)
    x = ts.add_parser("start", help="claim a task for this session (exclusive) and prepare its worktree (docs/14)")
    x.add_argument("id", type=int); x.add_argument("--session")
    x = ts.add_parser("submit", help="run the completion tests in the worktree, commit, send to cross-vendor review")
    x.add_argument("id", type=int); x.add_argument("--summary"); x.add_argument("--session")
    x = ts.add_parser("progress", help="record where the task stands (kept for whoever takes it over)")
    x.add_argument("id", type=int); x.add_argument("text")
    x = ts.add_parser("resume", help="put a task set aside with BLOCKED back in the queue (no pending approval)")
    x.add_argument("id", type=int); x.add_argument("--reason")
    x = ts.add_parser("merge", help="merge a reviewed task into main (tests, conflict handling, push)")
    x.add_argument("id", type=int)
    x = sp.add_parser("goal", help="goals (docs/14): set/clear/status = this session's goal; project = the project goal")
    x.add_argument("sub", choices=["set", "clear", "status", "project"]); x.add_argument("text", nargs="?")
    x.add_argument("--tasks", help="comma-separated task ids (required for set)"); x.add_argument("--session")
    x = sp.add_parser("session", help="session roles (docs/14); unregistered sessions are consultations")
    x.add_argument("sub", choices=["role", "show", "stop", "list"])
    x.add_argument("role", nargs="?", choices=list(autopilot.ROLES)); x.add_argument("--session")
    x.add_argument("--all", action="store_true", help="with stop: every session that has a goal")
    x = sp.add_parser("hook", help="Claude Code hook entry point (reads the event JSON on stdin)")
    x.add_argument("event", choices=["stop", "session-start", "pre-compact", "task-completed", "prompt", "heartbeat", "session-end"])

    x = sp.add_parser("log"); x.add_argument("kind"); x.add_argument("summary"); x.add_argument("--task", type=int)

    x = sp.add_parser("audit"); x.add_argument("sub", choices=["tail", "verify"]); x.add_argument("-n", type=int, default=20)

    m = sp.add_parser("memory"); ms = m.add_subparsers(dest="sub", required=True)
    x = ms.add_parser("add"); x.add_argument("title"); x.add_argument("body"); x.add_argument("--kind", default="note")
    x.add_argument("--source"); x.add_argument("--confidence", default="medium", choices=["high", "medium", "low"])
    x = ms.add_parser("search"); x.add_argument("query"); x.add_argument("--limit", type=int, default=10)
    x = ms.add_parser("dedup"); x.add_argument("--threshold", type=float, default=0.5); x.add_argument("--dry-run", action="store_true")
    ms.add_parser("export")
    x = ms.add_parser("curate", help="let a small model mark entries replaced by newer ones")
    x.add_argument("--max", type=int, default=50); x.add_argument("--dry-run", action="store_true")

    u = sp.add_parser("usage"); u.add_argument("sub", choices=["collect", "codex", "claude", "watch"]); u.add_argument("--days", type=int, default=7)

    x = sp.add_parser("route"); x.add_argument("task_class"); x.add_argument("--escalate", type=int, default=0)
    x.add_argument("--offline", action="store_true")

    x = sp.add_parser("run"); x.add_argument("agent", choices=["codex", "claude"]); x.add_argument("prompt")
    x.add_argument("--model"); x.add_argument("--effort"); x.add_argument("--cwd"); x.add_argument("--task", type=int)
    x.add_argument("--live", action="store_true", help="actually execute (default: dry-run)")

    b = sp.add_parser("backup"); b.add_argument("sub", choices=["now", "restore", "drill"]); b.add_argument("--file")
    sp.add_parser("recover")

    x = sp.add_parser("schedule"); x.add_argument("sub", choices=["install", "uninstall", "status", "show"])
    x.add_argument("--job", choices=sorted(schedule.JOBS))

    sp.add_parser("mcp", help="run the shared-memory MCP server on stdio")

    x = sp.add_parser("worker", help="unattended worker loop and quota breakers (docs/08)")
    x.add_argument("sub", choices=["run", "status", "reset"]); x.add_argument("agent", nargs="?", choices=list(breaker.AGENTS))
    x.add_argument("--live", action="store_true"); x.add_argument("--dry-run", action="store_true")
    x.add_argument("--max", type=int)

    sp.add_parser("agents", help="which AI CLIs are installed / enabled")
    x = sp.add_parser("review", help="review relay for reviewers without an API, e.g. Muse (docs/08)")
    x.add_argument("sub", choices=["packet", "import"]); x.add_argument("file", nargs="?")
    x.add_argument("--tasks", help="comma-separated task ids (packet)"); x.add_argument("--reviewer", default="muse")
    x = sp.add_parser("confine", help="check the sandbox the task-branch tests run in (docs/14, #23)")
    x.add_argument("sub", choices=["check"])
    x = sp.add_parser("handoff", help="check handoff/CURRENT.md stays within 2,000 tokens")
    x.add_argument("sub", choices=["check"])
    x = sp.add_parser("disk", help="disk watch and approval-gated backup clean-up (docs/13)")
    x.add_argument("sub", choices=["status", "plan", "request", "apply"]); x.add_argument("id", nargs="?", type=int)
    x = sp.add_parser("approval", help="list / approve / reject L2 approvals (approve needs --actor human:<name>)")
    x.add_argument("sub", choices=["list", "approve", "reject"]); x.add_argument("id", nargs="?", type=int)
    x = sp.add_parser("site", help="official-site rule book: refresh / search / pages (docs/12)")
    x.add_argument("sub", choices=["refresh", "search", "pages"]); x.add_argument("words", nargs="*")
    x.add_argument("--limit", type=int, default=8)
    x = sp.add_parser("mail", help="mail triage and reply drafts, never sends (docs/10)")
    x.add_argument("sub", choices=["triage", "list", "done"]); x.add_argument("id", nargs="?", type=int)
    x.add_argument("--dry-run", action="store_true"); x.add_argument("--no-drafts", action="store_true")
    x.add_argument("--max", type=int); x.add_argument("--open", action="store_true")
    x = sp.add_parser("statement", help="bank / card CSV import and receipt matching (docs/09)")
    x.add_argument("sub", choices=["import", "match", "list"]); x.add_argument("file", nargs="?")
    x.add_argument("--account"); x.add_argument("--missing", action="store_true", help="outgoing rows without a receipt")
    x = sp.add_parser("receipt", help="receipt capture: scan inbox, confirm, export (docs/09)")
    x.add_argument("sub", choices=["scan", "list", "show", "confirm", "reject", "export"])
    x.add_argument("id", nargs="?", type=int); x.add_argument("--status"); x.add_argument("--month")
    x.add_argument("--date"); x.add_argument("--vendor"); x.add_argument("--total", type=int); x.add_argument("--tax", type=int)
    x.add_argument("--account"); x.add_argument("--memo")
    x = sp.add_parser("report", help="morning report of the last 24 hours")
    x.add_argument("--notify", action="store_true", help="write data/reports/<date>.md and notify on macOS")
    x.add_argument("--brief", action="store_true", help="AI-written secretary brief (docs/11)")
    x.add_argument("--evening", action="store_true", help="evening brief instead of morning")

    g = sp.add_parser("ingest", help="import past AI conversations (docs/07)")
    g.add_argument("sub", choices=["catalog", "stats", "list", "extract", "summarize", "nightly"])
    g.add_argument("refs", nargs="*", help="codex:<id> / claude:<id>")
    g.add_argument("--origin", choices=["codex", "claude"]); g.add_argument("--status"); g.add_argument("--project")
    g.add_argument("--order", choices=["tokens", "updated"], default="tokens"); g.add_argument("--limit", type=int, default=20)
    g.add_argument("--top", type=int, default=0, help="extract / summarize the N largest pending conversations")
    g.add_argument("--live", action="store_true", help="summarize for real (needs owner-approved config)")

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
