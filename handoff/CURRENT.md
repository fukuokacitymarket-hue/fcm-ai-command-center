# 現在地（2026-12-11 20:30 JST 時点）

- 作成：Claude Code（初期開発責任者）
- 段階：**フェーズ1 進行中**（統制と共同開発の開始、〜12/25）

## 状況
- 環境監査・消費分析・技術比較・初期設計・共通基盤 v0.1 が完了。テストは32件合格。
- 定期実行が稼働中（launchd）：1時間ごとに枠を監視し、新しい警告だけをmacOS通知する。毎日3:30にDBをバックアップする。状態確認は `bin/fcmacc schedule status`、停止は `bin/fcmacc schedule uninstall`（`docs/06-operations.md`）。
- 共有メモリMCPサーバー：`bin/fcmacc mcp`。Claude Codeは `.mcp.json` で登録済み。Codexにも登録済み（2026-12-11、オーナー承認。`codex mcp list` で enabled を確認。セッションからの実利用は未確認）。
- Codexの有料クレジット：オーナーが自動リロードをオフにした（12/11、オーナーの報告）。残高は約8.70のまま残る。監視は残高の減少（消費）と増加（課金）で通知する。週次枠は100%なので、**12/13 01:47 JST のリセットまでCodexは使わない**（使うとクレジットを消費する）。
- 過去のAI会話の取り込み：目録と抽出を実装（`bin/fcmacc ingest`、`docs/07-knowledge-import.md`）。目録はCodex 398件・Claude Code 23件。Codexの古い記録361件はzstd圧縮で、展開手段の導入待ち（#14）。要約（Anthropicへの送信）は範囲が決まるまで止めてある（#15）。
- Drive「AI共通開発室」への登録：**未同期**（ユーザー確認待ち）。
- GitHub：非公開リポジトリ `fukuokacitymarket-hue/fcm-ai-command-center` に反映済み（2026-12-11、ClaudeのGitHubコネクタ経由）。このMacから直接 `git push` すると403になる（キーチェーンの認証の出所が不明。未解決 #12）。それまではClaudeのGitHubコネクタでpushする。元のローカル履歴はブランチ `archive/pre-connector-push`。GitHub上の `bin/fcmacc` は実行権限なし（`sh bin/fcmacc` で実行）。権限の変更（オーナーの指示で実施）：GitHubアプリ「Claude」の対象に本リポジトリを追加、「Claude Github MCP Connector」を本リポジトリ1件だけを対象にインストール。「ChatGPT Codex Connector」は元から全リポジトリで読み書き可能なので、Codexはこのリポジトリを使える。

## 次の一手
1. （人間）zstd展開ツールの導入を承認するか（#14）、要約で送ってよい範囲を決める（#15）
2. （Codex、12/13のリセット後）`handoff/codex-independent-audit.md` に沿って独立監査を行う
3. （Codex）作業開始時にMCPの `handoff_current` が使えることを確かめる。レビュー対象に `watch.py`・`schedule.py`・`mcp_server.py`・`ingest.py` を加える
4. （Claude）#15が決まったら要約を少量で試し、登録されたメモリの質を確かめてから広げる。並行してフェーズ2（ワーカーループ・枠による回路遮断）の設計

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
