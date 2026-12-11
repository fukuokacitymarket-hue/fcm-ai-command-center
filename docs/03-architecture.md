# 初期アーキテクチャ（v0.1、2026-12-11）

## 設計原則
1. **品質を最優先にし、費用と時間を最適化する。** 安いモデルで足りる作業は安いモデルに回す。品質が必要な作業は強いモデルに回し、別ベンダーのAIがレビューする。
2. **契約済みの枠を優先する。** サブスクの枠だけで動かす。従量課金（API・クレジット）は使わない。使う場合は人間の承認が必要（L2）。
3. **小さな文脈で動かす。** 引き継ぎは2,000トークン以内のパケットで行い、全履歴を渡さない。1タスク＝1スレッド。監査で判明した最大の無駄を構造的に防ぐための原則。
4. **正本は人が読めるファイルに置く。** gitリポジトリ＋Drive「AI共通開発室」。DBは索引と実行状態だけを持つ。
5. **最小構成から始める。** Python標準ライブラリ＋SQLite、追加インストールなし。乗り換え先と乗り換え条件はADRに記録しておく。

## 構成図

```
                 ┌──────────────── 人間（オーナー） ────────────────┐
                 │  L2承認 / 方針 / 予算  ←  通知（将来: LINE/メール）  │
                 └──────────────┬───────────────────────────────────┘
                                │ approvals
┌───────────────────────────────▼──────────────────────────────────────┐
│ FCM AI Command Center core (src/fcmacc, SQLite: data/fcmacc.db)      │
│                                                                      │
│  tasks ──► router ──► adapters ──► [Claude Code CLI] [Codex CLI]    │
│   │  ▲       ▲  (models.json)      [将来: Gemini CLI / Local LLM]    │
│   │  │       │                       [Muse: 人手リレー/GUI自動化]     │
│   │  │     usage ◄── ~/.codex, ~/.claude のローカルログ（読取専用）  │
│   │  │     (budget.json: 週次%・クレジット・ペース)                  │
│   │  └─ review（別ベンダーが独立レビュー）                            │
│   ▼                                                                  │
│  handoff packets ─► memory (FTS5索引) ◄─► Markdown正本 / Drive共通室 │
│                                                                      │
│  audit（追記専用・ハッシュチェーン）─► records/events/*.jsonl (git)  │
│  policy（policy.json: 禁止フラグ・リスク区分）                        │
│  backup / recover（オンラインバックアップ・リース再投入）              │
└──────────────────────────────────────────────────────────────────────┘
          │ git push（非公開）                    │ launchd（定期実行）
     GitHub: fcm-ai-command-center           24時間稼働（フェーズ2）
```

## コンポーネント（優先順）

| # | コンポーネント | v0.1の実装 | 次の段階 |
|---|---|---|---|
| 1 | **AI接続アダプター** | `adapters.py`：Codex `exec --json`／Claude `-p --output-format json`。既定は試行（dry-run）。禁止フラグを拒否し、プロンプトの上限は6万字 | 出力のJSONを解析して使用量を記録、worktreeを自動作成、Gemini CLI・ローカルLLMを追加 |
| 2 | **永続タスク管理** | `tasks.py`：優先度、依存関係、冪等キー、リース（30分）、再試行（3回）、承認待ちの状態 | タスクの雛形（FCM開発・経理等）、スケジュール実行 |
| 3 | **共有メモリ** | `memory.py`：FTS5（trigram）。出典・日付・確度・置き換え履歴を記録 | MCPサーバー化（全AIから直接検索）、Drive同期、過去の会話の取り込み |
| 4 | **監査ログ** | `audit.py`：追記専用（トリガ）＋SHA-256チェーン＋検証、JSONLミラー、伏せ字化 | OpenTelemetry形式で出力、日次サマリー |
| 5 | **モデルルーター** | `router.py`＋`models.json`：タスク種別ごとの段階表。枠が80%で強度を下げ、95%でそのAIを外す。レビュー担当は必ず別ベンダー | 実績（成功率・手戻り）に基づく自動調整 |
| 6 | **利用量・予算管理** | `usage.py`＋`budget.json`：Codexの週次%・クレジット残高・プラン、Claudeのモデル別トークン。警告は3段階。有料クレジットの消費と残高増加を検知 | launchdで1時間ごとに収集・通知、ペース予測 |
| 7 | **AI間の引き継ぎ** | `tasks.handoff`＋`handoff/CURRENT.md`＋パケットの雛形 | パケットの自動生成と品質チェック |
| 8 | **独立レビュー** | `submit_for_review`／`review`：自己レビューを禁止 | チェックリスト、レビュー結果の学習 |
| 9 | **権限管理** | `policy.json`、L0/L1/L2、承認テーブル（人間 `human:*` だけが決裁できる） | `.claude/settings.json`・Codexのプロジェクト設定と連動 |
| 10 | **バックアップ・復元** | `db.backup`（オンライン、14世代）／`restore`／`integrity_check` | launchdで日次実行、Drive/Time Machineへ外部保管 |
| 11 | **障害時の自動復旧** | `recover`：期限切れリースを再投入、整合性チェック、監査チェーンの検証 | 枠を使い切ったら回路遮断、別AIへ自動で振り替え、リセット時刻に再開 |

## データモデル（SQLite）
- `tasks`：状態は queued → claimed → review → done（または failed / blocked_approval / cancelled）。`risk` L0〜L2、`depends_on`、`idempotency_key`、`lease_until`、`attempts`、`reviewer`、`handoff`
- `events`：ts、actor（例 `codex:gpt-6-astra`、`human:owner`）、kind、task_id、summary、detail、prev_hash、hash
- `memory`＋`memory_fts`：kind（decision/fact/lesson/preference/reference/note）、source、author、confidence、observed_at、superseded_by
- `usage_snapshots`：provider、window、used_percent、resets_at、credits_balance、plan_type
- `approvals`：action、reason、status、requested_by、decided_by

## 引き継ぎパケット（標準形式、2,000トークン以内）
```
目的 / 現在地 / 完了したこと（根拠: commit・ファイル・テスト）/ 判断と理由 /
未解決・リスク / 次の一手（具体的に）/ 触ってはいけないもの / 参照（最大5件）
```

## 24時間稼働への道筋
1. `launchd` で `fcmacc usage collect`（1時間ごと）と `backup now`（毎日）を実行
2. ワーカー：`task claim` → `route` → `run --live`（L0のみ）→ `review-request` → 別AIが `review`
3. Macのスリープ対策：電源接続時はスリープを抑止（既にClaude/ChatGPTが抑止している）。将来は常時稼働の小型機やクラウドへの移設を検討（追加費用が発生するのでL2）

## セキュリティ境界
- 秘密情報は保存前に伏せ字化し、DB・ログ・メモリに残さない。認証は各CLIのログイン状態に任せる（このシステムはトークンを持たない）
- 経理・銀行データは別DB（暗号化ボリューム）に置き、機密度の高い処理はローカルLLMで先に行う（フェーズ3）
- 外部送信（メール・LINE・投稿）は常にL2。自動化は下書き作成までにする
