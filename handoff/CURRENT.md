# 現在地（2026-12-11 20:40 JST 時点）

- 作成：Claude Code（初期開発責任者）
- 段階：**フェーズ1 進行中**（統制と共同開発の開始、〜12/25）

## 状況
- 環境監査・消費分析・技術比較・初期設計・共通基盤 v0.1 が完了。テストは34件合格。
- **オーナーの包括委任（12/11）**：委任範囲の作業は確認せず進め、事後に報告する。課金・認証情報・第三者への送信・本番と既存FCMサイトの変更だけは止まる（`records/decision-log.md`）。
- 定期実行が稼働中（launchd）：1時間ごとに枠を監視し、新しい警告だけをmacOS通知する。毎日3:30にDBをバックアップする。状態確認は `bin/fcmacc schedule status`、停止は `bin/fcmacc schedule uninstall`（`docs/06-operations.md`）。
- 共有メモリMCPサーバー：`bin/fcmacc mcp`。Claude Codeは `.mcp.json` で登録済み。Codexにも登録済み（2026-12-11、オーナー承認。`codex mcp list` で enabled を確認。セッションからの実利用は未確認）。
- Codexの有料クレジット：オーナーが自動リロードをオフにした（12/11、オーナーの報告）。残高は約8.70のまま残る。監視は残高の減少（消費）と増加（課金）で通知する。週次枠は100%なので、**12/13 01:47 JST のリセットまでCodexは使わない**（使うとクレジットを消費する）。
- 過去のAI会話の取り込み：目録・抽出・要約・夜間ジョブまで実装（`bin/fcmacc ingest`、`docs/07-knowledge-import.md`）。抽出済み420件（zstd展開に `zstandard` を導入）。全件の送信はオーナー承認済み。launchd `local.fcmacc.ingest` が毎日2:15に40件ずつ要約する。**ただし単体のClaude CLIが未ログインのため、要約はまだ1件も動いていない（#16）**。
- Drive「AI共通開発室」への登録：**未同期**（ユーザー確認待ち）。
- GitHub：非公開リポジトリ `fukuokacitymarket-hue/fcm-ai-command-center`。2026-12-11 夜からこのMacから直接 `git push` できる（#12 解決）。`bin/fcmacc` の実行権限もGitHubに反映済み。それまでの反映はClaudeのGitHubコネクタ経由で、元のローカル履歴はブランチ `archive/pre-connector-push`。GitHubアプリの権限：「Claude」の対象に本リポジトリを追加、「Claude Github MCP Connector」は本リポジトリ1件だけ。「ChatGPT Codex Connector」は元から全リポジトリで読み書き可能なので、Codexもこのリポジトリを使える。

## 次の一手
1. （人間）ターミナルで `claude auth login` を一度実行する（#16）。夜間の要約とフェーズ2の無人実行の前提
2. （Codex、12/13のリセット後）`handoff/codex-independent-audit.md` に沿って独立監査を行う
3. （Codex）作業開始時にMCPの `handoff_current` が使えることを確かめる。レビュー対象に `watch.py`・`schedule.py`・`mcp_server.py`・`ingest.py` を加える
4. （Claude）#16のあと最初の夜の要約結果（`bin/fcmacc memory search`）の質を確かめ、必要ならプロンプトを直す。並行してフェーズ2（ワーカーループ・枠による回路遮断）を実装

## レビュー状況
- 全成果物：Codexによる独立レビューは未実施

## 触ってはいけないもの
- `~/fcm-claude-repo`、`~/Documents/ChatGPT/新FCMサイト`、`~/.codex/.chatgpt-projects/*`（既存のFCM環境）
- `~/.codex/config.toml`・`~/.claude*` の設定（変更はL2）

## すぐ使えるコマンド
```
bin/fcmacc usage collect          # 枠・クレジット確認（critical なら exit 2）
bin/fcmacc task list              # タスク一覧
bin/fcmacc route implementation   # 振り分け先の確認
bin/fcmacc audit verify           # 監査ログの改ざんチェック
python3 -m unittest discover -s tests
```
