# 運用手順（定期実行・通知・共有メモリMCP）

2026-12-11 から稼働。追加費用なし（macOS標準の launchd と通知、Python標準ライブラリのみ）。

## 定期実行（launchd）

| ジョブ | 実行 | 内容 |
|---|---|---|
| `local.fcmacc.usage-watch` | 1時間ごと（登録時に1回） | Codexの週次枠・クレジット残高、Claudeの使用量、ディスクの空き（`docs/13-disk.md`）を確認し、警告があればmacOSに通知する |
| `local.fcmacc.backup` | 毎日 3:30 | 実行時DBのオンラインバックアップ（14世代、`data/backups/`、所有者のみ読める）。直後に復元訓練（別の一時DBへ復元し、整合性・監査ログのハッシュチェーン・件数を確認）を行い、失敗したらmacOS通知。手動は `bin/fcmacc backup drill` |
| `local.fcmacc.worker` | 毎日 0:30・4:00 | 無人ワーカー：レビュー待ちの処理と、キューのL0/L1タスク最大3件（`docs/08-autonomous-worker.md`）。pushもマージもしない |
| `local.fcmacc.receipts` | 30分ごと | レシートの受付フォルダを処理（空なら何もしない。`docs/09-receipts.md`） |
| `local.fcmacc.mail` | 毎日 7:00・17:30 | メールの分類と返信の下書き（送信しない。`docs/10-mail.md`） |
| `local.fcmacc.report` | 毎日 7:30 | 朝の報告（`data/reports/<日付>.md`）と朝の秘書要約（macOS通知、`docs/11-secretary.md`） |
| `local.fcmacc.evening` | 毎日 18:00 | 夕方の秘書要約 |
| `local.fcmacc.ingest` | 毎日 2:15 | 過去のAI会話の取り込み（目録・抽出・要約を最大40件。`docs/07-knowledge-import.md`）。Claude CLIが未ログインなら要約は止まる |

```
bin/fcmacc schedule status      # 登録状態・実行回数・終了コード
bin/fcmacc schedule show        # 登録内容（plist）を表示
bin/fcmacc schedule install     # 登録（再登録も同じ）
bin/fcmacc schedule uninstall   # 停止して登録を削除（元に戻す）
```
- plist：`~/Library/LaunchAgents/local.fcmacc.*.plist`。ログ：`data/logs/<ジョブ名>.log`（gitには含めない）
- ジョブは `sh bin/fcmacc` で動くので、実行権限やPATHの設定に依存しない
- Macがスリープ中の回は実行されず、起床後に実行される（launchdの仕様）

## 通知のルール（`src/fcmacc/watch.py`）
- 通知するのは warn と critical の警告だけ
- **新しい警告が出たときだけ通知する**。同じ警告は数値（残高など）が変わっても再通知しない
- critical が続いている場合は、12時間ごとに再通知する
- 警告が消えてから再び出た場合は、改めて通知する
- Codexのクレジット：残高があるだけでは通知しない。残高が減った（消費した）・増えた（課金された）ときに critical、週次枠100%で残高がある間は「次に使うとクレジットを消費する」warn を出す
- 毎時の収集はDBにだけ記録する。gitで管理する `records/events/` には、通知した回だけを残す

## 共有メモリ MCP サーバー（`src/fcmacc/mcp_server.py`）
起動は `bin/fcmacc mcp`（stdio、JSON-RPC 2.0）。どのAIからも同じSQLiteを読み書きできる。

| ツール | 内容 |
|---|---|
| `handoff_current` | `handoff/CURRENT.md` を読む（作業開始時に最初に呼ぶ） |
| `memory_search` | 共有メモリの検索（日本語可。出典・日付・確度つき） |
| `memory_add` | 共有メモリへの登録（`source` と `author` は必須。秘密情報は自動で伏せ字） |
| `task_list` | タスク表の一覧 |
| `audit_log` | 監査ログへの記録 |

### 各AIへの登録
- **Claude Code**：リポジトリ直下の `.mcp.json` に登録済み。このフォルダで最初に起動したとき、利用を許可するかを聞かれる
- **Codex**：登録済み（2026-12-11、オーナー承認のうえ `codex mcp add` で追記）。外すときは `codex mcp remove fcmacc`。追記された内容：
  ```toml
  [mcp_servers.fcmacc]
  command = "/bin/sh"
  args = ["<このリポジトリの絶対パス>/bin/fcmacc", "mcp"]
  ```
- その他のMCP対応AI：同じく `sh <repo>/bin/fcmacc mcp` を stdio サーバーとして登録する
