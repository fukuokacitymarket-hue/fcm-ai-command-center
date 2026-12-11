# 現在地（2026-12-11 19:00 JST 時点）

- 作成：Claude Code（初期開発責任者）
- 段階：**フェーズ0 完了 → フェーズ1 開始待ち**

## 状況
- 環境監査・消費分析・技術比較・初期設計・共通基盤 v0.1（テスト14件合格）が完了。
- **緊急（人間の操作待ち）**：Codexの週次枠は100%で、**有料クレジットが自動で消費されている**（12/11 18:06 時点の残高 8.70、12/7以降に補充3回）。ChatGPT「設定 > 使用量」で自動リロードの停止と購入履歴の確認が必要。週次リセットは 2026-12-13 01:47 JST。
- Drive「AI共通開発室」への登録：**未同期**（ユーザー確認待ち）。
- GitHub：非公開リポジトリ `fukuokacitymarket-hue/fcm-ai-command-center` に反映済み（2026-12-11、ClaudeのGitHubコネクタ経由）。このMacから直接 `git push` すると403になる（キーチェーンの認証の出所が不明。未解決 #12）。それまではClaudeのGitHubコネクタでpushする。元のローカル履歴はブランチ `archive/pre-connector-push`。GitHub上の `bin/fcmacc` は実行権限なし（`sh bin/fcmacc` で実行）。権限の変更（オーナーの指示で実施）：GitHubアプリ「Claude」の対象に本リポジトリを追加、「Claude Github MCP Connector」を本リポジトリ1件だけを対象にインストール。「ChatGPT Codex Connector」は元から全リポジトリで読み書き可能なので、Codexはこのリポジトリを使える。

## 次の一手
1. （人間）クレジットの自動リロードを停止・確認する → 結果を `records/open-issues.md` #1 に記録
2. （Claude）`usage collect` を launchd に登録する（L1）。macOS通知を出す
3. （Codex、12/13のリセット後）`handoff/codex-independent-audit.md` に沿って独立監査を行う
4. （Claude）共有メモリのMCPサーバー化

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
