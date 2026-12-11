# AGENTS.md — FCM AI Command Center 共通作業規約（全AI共通）

Claude Code・Codex・ChatGPT・Gemini・ローカルAIなど、このリポジトリで作業する全員が従う。人間の開発者も同じ。

## 作業開始時（必ず）
1. `handoff/CURRENT.md` を読む（現在地。2,000トークン以内）
2. `records/open-issues.md` と、該当するADR（`docs/adr/`）を読む
3. 全履歴は読まない。必要な根拠だけを参照する

## 作業中
- 1タスク＝1スレッド。スレッドが2日以上続くか、文脈が60%を超えたら引き継ぎパケット（`handoff/TEMPLATE.md`）を書いて新しいスレッドに移る
- 推論強度の既定は low/medium。high以上は理由を `records/decision-log.md` に書いたうえでタスク単位で使う
- 実行前に `bin/fcmacc usage collect` で枠を確認する。critical の警告が出たら急がない作業を止める
- 重要な作業・判断・変更・検証・失敗は `bin/fcmacc --actor <agent:model> log <kind> "<summary>"` で監査ログに記録する
- 権限は `docs/05-permission-policy.md` に従う。L2（課金・既存環境の破壊的変更・秘密情報・権限拡大・本番・外部送信）は必ず人間の承認を取る

## 作業終了時（必ず）
1. `records/worklog/YYYY-MM-DD.md` に追記する：確定事項／理由／変更／成果物／検証／未解決／次の作業
2. `handoff/CURRENT.md` を更新する（書く直前に読み直し、他のAIの変更を消さない）
3. 判断は `records/decision-log.md`、未解決事項は `records/open-issues.md` へ
4. テスト：`python3 -m unittest discover -s tests`
5. 提案／承認／実装／テスト／送信／公開を区別して書く。やっていないことを「済み」と書かない

## レビュー
- 自分の成果物を自分でレビューしない。別ベンダーのAIがレビューする（Claude ⇄ Codex）
- レビュー担当には差分・タスク定義・引き継ぎパケットだけを渡す（全履歴は渡さない）

## 禁止
- 秘密情報（認証情報・APIキー・口座・カード）をログ・資料・コミット・プロンプトに含める
- `danger-full-access`、`--dangerously-*`、`bypassPermissions` での実行
- 既存のFCM新サイトのコードや設定、`~/.codex`・`~/.claude` の設定を、承認なしに変更する
- 有料クレジットやAPI従量課金を承認なしに使う
