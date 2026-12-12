# FCM AI Command Center

複数のAI（Claude Code / Codex / ChatGPT / Gemini / Muse / ローカルAI）が共同で開発と運用を行うための共通基盤。FCM新サイトとは独立したプロジェクト。

- 憲章・最終目標：[docs/00-charter.md](docs/00-charter.md)
- 環境監査・消費分析：[docs/01-environment-audit-2026-12-11.md](docs/01-environment-audit-2026-12-11.md)
- 技術比較：[docs/02-technology-comparison.md](docs/02-technology-comparison.md)
- アーキテクチャ：[docs/03-architecture.md](docs/03-architecture.md)
- ロードマップと実務機能：[docs/04-roadmap.md](docs/04-roadmap.md)
- 権限ポリシー：[docs/05-permission-policy.md](docs/05-permission-policy.md)
- 運用手順（定期実行・通知・共有メモリMCP）：[docs/06-operations.md](docs/06-operations.md)
- 過去のAI会話の取り込み：[docs/07-knowledge-import.md](docs/07-knowledge-import.md)
- 無人ワーカーと枠による回路遮断：[docs/08-autonomous-worker.md](docs/08-autonomous-worker.md)
- レシート取り込み：[docs/09-receipts.md](docs/09-receipts.md)
- メールの分類と返信の下書き：[docs/10-mail.md](docs/10-mail.md)
- 朝夕の秘書要約：[docs/11-secretary.md](docs/11-secretary.md)
- 公式サイトの規定集：[docs/12-site-rules.md](docs/12-site-rules.md)
- ディスクの監視と整理（承認制）：[docs/13-disk.md](docs/13-disk.md)
- 自動継続とClaude Codeの設定：[docs/14-autopilot.md](docs/14-autopilot.md)
- NEXT FOOD（飲食出店者紹介）投稿画像の作り方：[docs/17-next-food.md](docs/17-next-food.md)
- 設計判断：[docs/adr/](docs/adr/)
- **作業規約（全AI共通）**：[AGENTS.md](AGENTS.md) ／ **現在地**：[handoff/CURRENT.md](handoff/CURRENT.md)

## クイックスタート（追加インストール不要：macOS標準の Python 3.9＋SQLite）
```
bin/fcmacc init
bin/fcmacc usage collect                 # Codexの週次枠・クレジット、Claudeの使用量（読み取り専用）
bin/fcmacc task add "タイトル" --cls implementation --risk L0
bin/fcmacc route implementation          # 振り分け先（枠を考慮）
bin/fcmacc run codex "..." --model gpt-6-astra --effort medium   # 既定は試行（dry-run）。--live で実行
bin/fcmacc memory search "レシート"
bin/fcmacc audit verify
bin/fcmacc backup now
bin/fcmacc schedule status                # 定期実行（枠監視・バックアップ）の状態
bin/fcmacc mcp                            # 共有メモリMCPサーバー（stdio）
bin/fcmacc worker run --dry-run          # 無人ワーカーの振り分け確認（worker status / run --live）
bin/fcmacc report                        # 朝の報告（--brief で秘書要約）
bin/fcmacc receipt scan                  # レシート取り込み（list / confirm / export）
bin/fcmacc mail list --open              # メールの分類結果（mail triage で実行、送信はしない）
bin/fcmacc ingest catalog                 # 過去のAI会話の目録（ingest stats / list / extract / summarize）
python3 -m unittest discover -s tests
```

## 構成
```
src/fcmacc/   core: db, tasks, audit, memory, usage, router, adapters, redact, cli, watch, schedule, mcp_server, ingest, breaker, worker, report, curate, receipts, statements, mail, secretary, site, disk, approval
config/       policy.json（権限）, budget.json（予算・枠）, models.json（ルーティング）, ingest.json（会話の取り込み範囲）, worker.json（無人ワーカー）, receipts.json（勘定科目・学習した規則）, mail.json（メールで使えるツール）
docs/         設計文書とADR
records/      作業記録・判断記録・未解決事項・監査ログのミラー
handoff/      引き継ぎ（現在地・雛形・依頼書）
data/         実行時のDBとバックアップ（gitには含めない）
```
