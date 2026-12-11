# 現在地（2026-12-11 23:30 JST 時点・無人開発に移行）

- 作成：Claude Code（初期開発責任者）
- 段階：**フェーズ2 実装済み（稼働確認中）／フェーズ3 着手**（最初の実務機能：レシート取り込み）

## 状況
- 環境監査・消費分析・技術比較・初期設計・共通基盤 v0.1 が完了。テストは87件合格（スキップ1件）。
- **オーナーの包括委任（12/11）**：委任範囲の作業は確認せず進め、事後に報告する。課金・認証情報・第三者への送信・本番と既存FCMサイトの変更だけは止まる（`records/decision-log.md`）。
- 定期実行が稼働中（launchd）：1時間ごとに枠を監視し、新しい警告だけをmacOS通知する。毎日3:30にDBをバックアップし、直後に自動で復元訓練をする。状態確認は `bin/fcmacc schedule status`、停止は `bin/fcmacc schedule uninstall`（`docs/06-operations.md`）。
- 共有メモリMCPサーバー：`bin/fcmacc mcp`。Claude Codeは `.mcp.json` で登録済み。Codexにも登録済み（2026-12-11、オーナー承認。`codex mcp list` で enabled を確認。セッションからの実利用は未確認）。
- Codexの有料クレジット：オーナーが自動リロードをオフにした（12/11、オーナーの報告）。残高は約8.70のまま残る。監視は残高の減少（消費）と増加（課金）で通知する。週次枠は100%なので、**12/13 01:47 JST のリセットまでCodexは使わない**（使うとクレジットを消費する）。
- 過去のAI会話の取り込み：目録・抽出・要約・夜間ジョブまで実装（`bin/fcmacc ingest`、`docs/07-knowledge-import.md`）。抽出済み420件（zstd展開に `zstandard` を導入）。全件の送信はオーナー承認済み。launchd `local.fcmacc.ingest` が毎日2:15に40件ずつ要約する。単体のClaude CLIはオーナーがサブスクでログイン済み（#16 解決）。12/11夜に先行して103件を要約し、共有メモリは535件（判断130・事実143・教訓113・方針90・参照先59）。重複整理（`memory dedup`）とMarkdown書き出し（`records/knowledge/`、`memory export`）も夜間ジョブに組み込んだ。残り約320件は毎晩40件ずつ。古くなった項目の整理（`memory curate`、小さいモデルが判定）も夜間に50組ずつ行う。12/11に232組を判定し、置き換え・重複の計12件を畳んだ（有効524件）。
- **無人ワーカー（フェーズ2）**：`bin/fcmacc worker run`（`docs/08-autonomous-worker.md`）。毎日0:30・4:00に動き、7:30に朝の報告を通知する。タスクごとのworktreeで作業し、pushもマージもしない。回路遮断でCodexは12/13 01:47まで自動で止まっている。最初の実タスク #1（redact、ブランチ `task/1`）はClaudeが実装済みで、Codexのレビュー待ち（#17）。Geminiは導入・サインインまで済んだが、Googleが個人向け無料枠でのGemini CLIの提供を終えていたため無効（#19 終了）。導入されるまではワーカーが自動で除外する。ローカルLLMは無効のまま（#20、ディスク）。`bin/fcmacc agents` で状態を確認できる。
- **レシート取り込み（フェーズ3）**：`data/receipts/inbox/` に画像を置くと、Mac内の文字認識→伏せ字化→AIの提案（haiku）まで自動で行う（launchd 30分ごと）。確定は人だけ（`--actor human:owner receipt confirm`）。月次CSVを出力（`docs/09-receipts.md`）。架空のレシートで実際の文字認識とAI提案が正しく動くことを確認済み。実際のレシートはまだ0件。銀行・カード明細CSVの取り込みとレシートとの突合も実装（`bin/fcmacc statement import <CSV> --account <名前>`。明細はAIに送らない）。
- **メールの分類と返信の下書き（フェーズ3）**：毎日7:00・17:30（`docs/10-mail.md`）。Gmailコネクタを読み取り・下書き作成・共有メモリ検索だけに絞り、送信系はツールごと外した。12/11に実データで11スレッドを分類し、下書き1件を作成（送信なし。内容は確約せず【要確認】付きで適切）。
- **朝夕の秘書要約（フェーズ3）**：7:30（朝）と18:00（夕方）にmacOS通知（`docs/11-secretary.md`）。材料は朝の報告とメールから抽出した期限・予定。12/11に実データで生成し、12/13のフリマの雨天対応・12/12のカード情報の修正期限などを正しく優先づけた。カレンダーは未接続（#21）。
- **公式サイトの規定集（フェーズ3）**：公式サイトの公開24ページを読み取り専用で取り込み、出典URLつきで検索できる（`docs/12-site-rules.md`、MCPツール `site_search`）。メールの下書きは公式サイトの規定だけを根拠にする。12/11に要返信4件の下書きを作成（雨天判断・中止時の振替、搬入、支払期限、飲食の設備）。どれも規定を正しく引用し、不明点は【要確認】。この4件には google.com/url?… 形式のリンクが入っているので、送る前に消すこと（以後はページ名で案内）。
- **ディスク（#4）**：空き18GB（12/11の1日で24→18GB）。空き容量を毎時の監視・朝の報告に追加。FCM開発環境の変更前スナップショット（678件・170.5GB）の整理案を作成し、承認依頼#1を出した（594件・148.6GBをゴミ箱へ、84件を残す。`data/reports/disk-plan-2026-12-11.md`、`docs/13-disk.md`）。12/11 22:47 オーナーがチャットで承認し、594件・148.6GBを `~/.Trash/fcmacc-backups-20261211-224731` へ移動済み（残り84件・22GB）。オーナーがゴミ箱から完全削除し、空きは18GB→76GB。
- **無人開発（12/11〜）**：オーナーは原則として承認も操作もしない。ワーカーが夜（00:30・04:00）にタスク表のL0/L1を実装し、Codexがレビュー、合格かつテスト合格ならmainへ自動で取り込みpush（`docs/08`）。12/11夜に開発タスク#2〜#5（メールの返信済み自動クローズ、公式サイトの更新検知、朝の報告に取り込み結果、夕方の要約に今夜の予定）を積んだ。Codexの枠が戻る12/13 01:47以降にレビュー→取り込みが進む。
- **自動継続とClaude Codeの設定（12/11）**：`docs/14-autopilot.md`。全プロジェクト側（~/.claude）は、確認を拒否に変える設定・拒否ルール・全操作の記録フック・方針。本プロジェクト側は、Stop/SessionStart/PreCompact/TaskCompleted フック。`bin/fcmacc goal set` で目標を立てると、未完了タスク・テスト・利用枠・進展・上限を見て続けるか止めるかを決める。実地試験で、人の入力なしに3工程を提出まで完走することを確認。
- Drive「AI共通開発室」への登録：**未同期**（ユーザー確認待ち）。
- GitHub：非公開リポジトリ `fukuokacitymarket-hue/fcm-ai-command-center`。2026-12-11 夜からこのMacから直接 `git push` できる（#12 解決）。`bin/fcmacc` の実行権限もGitHubに反映済み。それまでの反映はClaudeのGitHubコネクタ経由で、元のローカル履歴はブランチ `archive/pre-connector-push`。GitHubアプリの権限：「Claude」の対象に本リポジトリを追加、「Claude Github MCP Connector」は本リポジトリ1件だけ。「ChatGPT Codex Connector」は元から全リポジトリで読み書き可能なので、Codexもこのリポジトリを使える。

## 次の一手
1. （AI）開発はタスク表に積めば夜に自動で進み、合格すればmainへ取り込まれる。各AIは作業の終わりに、次にやるべき開発をタスク表に積む（オーナーに聞かない）。（人・任意）レシートを `data/receipts/inbox/` に置けば取り込まれる
2. （Codex、12/13のリセット後）`handoff/codex-independent-audit.md` に沿って独立監査を行う
3. （Codex）作業開始時にMCPの `handoff_current` が使えることを確かめる。レビュー対象に `watch.py`・`schedule.py`・`mcp_server.py`・`ingest.py` を加える
4. （Claude）最初の数晩のワーカー・取り込み・朝の報告の結果を確認して直す。フェーズ3の続き：実際のレシート・明細CSVとメールの下書きの質を見て調整。次の候補は、レシート・明細の実データでの調整（オーナーのデータ待ち）と、12/13以降のCodexによる監査・task/1のレビューフェーズ2の実装項目は、無料で使える範囲では揃った（Gemini・ローカルLLMはオーナー判断待ち）

## レビュー状況
- 全成果物：Codexによる独立レビューは未実施（`handoff/codex-independent-audit.md` の項目6に無人実行・取り込みの監査を追加済み）

## 触ってはいけないもの
- `~/fcm-claude-repo`、`~/Documents/ChatGPT/新FCMサイト`、`~/.codex/.chatgpt-projects/*`（既存のFCM環境）
- `~/.codex/config.toml`・`~/.claude*` の設定（変更はL2）

## すぐ使えるコマンド
```
bin/fcmacc usage collect          # 枠・クレジット確認（critical なら exit 2）
bin/fcmacc task list              # タスク一覧
bin/fcmacc route implementation   # 振り分け先の確認
bin/fcmacc worker status          # 回路遮断の状態
bin/fcmacc report                 # 朝の報告
bin/fcmacc audit verify           # 監査ログの改ざんチェック
python3 -m unittest discover -s tests
```
