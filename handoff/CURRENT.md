# 現在地（2026-12-12 更新・無人開発中）

経緯の全文（12/11〜12/12 時点）は `docs/15-handoff-history-2026-12-12.md`。日々の記録は `records/worklog/`、判断は `records/decision-log.md`、未解決は `records/open-issues.md`。このファイルは2,000トークン以内（`bin/fcmacc handoff check` で確認。超過すると警告）。

## 現在地
- 段階：フェーズ2（無人ワーカー）稼働中、フェーズ3（レシート・メール・秘書・公式サイト規定集・ディスク）実装済み。テストは `python3 -m unittest discover -s tests`。
- オーナーの包括委任：委任範囲は確認せず進めて事後報告。課金・認証情報・第三者への送信・本番と既存FCMサイトの変更だけは止まる。
- 開発はタスク表（`bin/fcmacc task list`）。ワーカーが夜（0:30・4:00）にL0/L1を実装し、別ベンダーがレビュー、合格かつテスト合格ならmainへ取り込む（`docs/08`）。#1〜#19 は取り込み済み。高リスク#2・#3の直し方は `docs/16-high-risk-2-3.md`（オーナーの操作待ち）。
- 自動継続はセッション単位（`docs/14-autopilot.md`）：役割が worker/orchestrator で自分のゴールを持つセッションだけ継続。開発を任されたら `bin/fcmacc goal set "…" --tasks N`、`task start` で所有権を取る。他セッションが所有するタスクには触れない。会話の終了時（SessionEnd）に所有タスクは解放される（#18）。
- **Bash はサンドボックスの中**（12/12、#25、docs/14）：書けるのはリポジトリと一時フォルダ、通信は github.com だけ。タスクの操作は `/Users/inoueyu/fcm-ai-command-center/bin/fcmacc …` を**単独のコマンドで**呼ぶ（`&&` や `$変数` を入れるとサンドボックスの外に出られない）。main の bin/src/config は書けない。#20〜#25 は Muse のレビューで取り込み済み（12/12 午後）。提出・取り込み時のテストは sandbox-exec の中で動く（#23、`fcmacc confine check` で実地確認済み）。fcmacc の一言は日本語（#25）。
- **Muse へのレビュー依頼は会話から自分でできる**：設定 v4 で Chrome の操作を許可した。`review packet` → Chrome で muse.ai に添付して送る → 答えの JSON を `review import`（docs/08）。夜のワーカーからは使えない。#26（手元mainの載せ直しの後始末）・#27（--help の日本語化）・#28（タイムアウト後の確認）・#29（朝の報告の英語）・#30（引数エラーの日本語化）・#31（包んだテストからホームを読めなくする）・#32（`confine check --tests`）・#33（そのタイムアウト）も取り込み済み。閉じ込めの規則を変えたら `confine check --tests` で確かめる。
- **独立監査（12/12）**：項目3・5・6 は Muse が監査し、指摘を #34〜#46 に積んだ（`records/reviews/2026-12-codex-audit.md`）。#34〜#41・#43〜#46 は取り込み済み（取り込みは提出時のコミットとその後のレビュー合格に限る、伏せ字化の漏れ、Codex の枠の読み直し、ワーカーを1件の失敗で止めない、承認は1回だけ・決定を朝の報告に、監査ログを git の写しと照合、状態の移り方の検査、差分が切れたら自動合格にしない、DB の権限と復元前の退避、要約由来の記憶は未検証の抽出、失敗の分類と待ち続けるタスクの報告）。**#38 以後、設定・実行系のファイル（`src/fcmacc/protected.py`）を変えるブランチは、取り込みにオーナーの `approval approve` が要る**。**#42（L2 の日本語の言葉、config/policy.json）は Muse 合格済みで、オーナーの `bin/fcmacc --actor human:owner approval approve 4` 待ち**。項目1・2・4 は Codex（12/13 のリセット後）。
- NEXT FOOD（飲食出店者紹介）投稿画像：`tools/nextfood/`＋`docs/17-next-food.md`。12/13舞鶴E・F枠は完成し、Drive「20261213 舞鶴/03_SNS投稿_NEXT_FOOD_E・F枠」に保存済み。次回1/10は日付の「7」が雛形に無い（open-issues #26）。

## 稼働中のもの
- launchd：1時間ごとの枠監視、毎日3:30のDBバックアップと復元訓練、2:15の過去会話の要約（40件ずつ）、30分ごとのレシート取り込み、7:00・17:30のメール分類と下書き、7:30・18:00の秘書要約通知。状態は `bin/fcmacc schedule status`（`docs/06`）。
- 共有メモリMCP：`bin/fcmacc mcp`（Claude Code・Codex に登録済み）。
- Codex：有料クレジットは自動リロードOFF。週次枠が100%のため **12/13 01:47 JST のリセットまで使わない**（回路遮断で自動停止）。Gemini と ローカルLLMは無効。
- GitHub：非公開 `fukuokacitymarket-hue/fcm-ai-command-center`。このMacから直接 `git push` 可。

## 次の一手
1. 各AIは作業の終わりに、次にやるべき開発を `bin/fcmacc task add` で積む（オーナーに聞かない）。
2. （Codex、12/13のリセット後）`handoff/codex-independent-audit.md` に沿って独立監査。レビュー対象に `watch.py`・`schedule.py`・`mcp_server.py`・`ingest.py` を加える。
3. （Claude）夜のワーカー・取り込み・朝の報告の結果を確認して直す。実レシート・明細CSVはオーナーのデータ待ち。
4. 未決：Drive「AI共通開発室」への登録（未同期）、カレンダー未接続（#21）。

## 触ってはいけないもの
- `~/fcm-claude-repo`、`~/Documents/ChatGPT/新FCMサイト`、`~/.codex/.chatgpt-projects/*`（既存のFCM環境）
- `~/.codex/config.toml`・`~/.claude*` の設定（変更はL2）
- 公式サイト由来の下書きに google.com/url?… 形式のリンクが残っている場合は、送る前に消す。

## すぐ使うコマンド
```
bin/fcmacc usage collect   # 枠確認（critical なら exit 2）
bin/fcmacc task list       # タスク一覧
bin/fcmacc worker status   # 回路遮断の状態
bin/fcmacc report          # 朝の報告
bin/fcmacc handoff check   # このファイルの大きさ確認
```
