# 無人ワーカーと枠による回路遮断（フェーズ2）

人がいない夜間に、キューのタスクを1件ずつ処理し、別ベンダーのAIがレビューします。翌朝、結果がオーナーに通知されます。実装は `src/fcmacc/worker.py`・`breaker.py`・`report.py`、設定は `config/worker.json` です。

## 流れ（`bin/fcmacc worker run`）
1. **枠の確認**：Codexの最新の枠記録と、単体Claude CLIのログイン状態を見て、各AIの遮断状態を更新します。
2. **レビュー**：`review` 状態のタスクを、担当レビュアー（作業者と別のベンダー）に渡します。
   - レビュアーに渡すのは、タスク定義・引き継ぎメモ・差分だけです。全履歴は渡しません。
   - レビュアーは書き込みできません（Claudeは Read/Grep/Glob のみ、Codexは read-only）。
   - 結果は JSON `{"accept", "notes"}` で返させます。
   - 合格なら `done`。不合格なら指摘を付けてキューに戻し、次の試行の指示文に指摘を含めます。
3. **実行**：`config/worker.json` の `risks`（既定 L0・L1）に当てはまるタスクだけを取ります。L2は取りません。取ったタスクは次の順で処理します。
   - 本文にL2の操作（`config/policy.json` の `l2_action_keywords`。単語単位で照合）があれば、実行せずに承認待ちへ回します。
   - ルーター（`config/models.json`）で担当AIを選びます。遮断中のAIは使用率100%として扱うので選ばれません。
   - タスクごとに git worktree を作ります（`data/worktrees/task-<番号>`、ブランチ `task/<番号>`、mainから分岐）。
   - AIを実行します。
     - Claude：`acceptEdits` と、リポジトリの `.claude/settings.json` の許可。MCPなし、セッション保存なし。
     - Codex：`workspace-write`。
   - 終わったら残りの変更をブランチにコミットし、レビュー待ちにします。
   - AIが最後に `NEEDS_APPROVAL: <理由>` と書いた場合は、承認待ちにします。
4. 1回の実行で処理するのは最大 `max_tasks_per_run` 件（既定3件）までです。ロックファイルで同時実行を防ぎます。

**ワーカーは push もマージもしません。** レビューに合格したブランチをmainへ取り込むかは、人（または今後別途承認される手順）が決めます。

## 回路遮断（`breaker.py`）
| AI | 遮断する条件 | 再開 |
|---|---|---|
| Codex | 週の使用率が `stop_noncritical`（95%）以上。100%を超えると有料クレジットを消費するため | ベンダーのリセット時刻を過ぎたら自動で再開 |
| Claude | 実行が使用上限エラーまたは未ログインで失敗したとき（ローカルに枠の情報がないため） | 1時間後。続けて遮断されるたびに倍にし、最大12時間。成功すれば回数をリセット |

- 枠やログインが原因で失敗したタスクは、試行回数を消費せずにキューへ戻します。そのあとは、もう一方のAIが担当になります。
- 両方のAIが止まっているとき、その回の実行は打ち切ります。
- 状態の確認は `bin/fcmacc worker status`、手動で解除するときは `bin/fcmacc worker reset <codex|claude>` です。

## 使えるAI（`bin/fcmacc agents`）
| AI | 状態 | 使い方 |
|---|---|---|
| Claude | 有効（サブスク） | 単体CLI。無人実行は `acceptEdits` |
| Codex | 有効（サブスク） | `codex exec`、`workspace-write`。週95%で自動停止 |
| Gemini | **有効（オーナー承認 12/11）・未導入** | `sh bin/install-gemini` で Node.js（公式LTS、SHA-256検証）と Gemini CLI を `~/.local/opt` に入れ、オーナーが一度 Googleでサインインする。それまではワーカーが自動で除外する。いまは調べもの（research）の3番手。レビューと調べものは読み取り専用の `--approval-mode plan`、編集を伴う作業だけ `auto_edit`。APIキーは子プロセスに渡さない（無料のログイン枠だけを使う）。無料枠は送信内容が製品改善に使われる場合がある |
| ローカルLLM | **無効**（未導入） | Ollama・mlx_lm.server・LM Studio などOpenAI互換のローカルサーバーを、ループバックアドレスだけに限って呼ぶ。文章処理専用（ファイルは編集しない）。モデル1つで5〜10GB必要だが空きが約21GBのため、ディスク整理（L2）が先（#20） |

有効・無効は `config/models.json` の `agents` で切り替えます。無効のAIはルーターが選ばず、アダプターも実行を拒否します。Geminiの `--yolo`・`-y`・`--approval-mode yolo` は禁止フラグです。

## 朝の報告（`bin/fcmacc report --notify`、毎日 7:30）
- 報告は `data/reports/YYYY-MM-DD.md` に書き、macOSの通知で要点を知らせます。
- 内容：直近24時間のタスク（合格・レビュー待ち・失敗）、L2承認待ち、各AIの遮断状態、会話の取り込み結果、監査ログの検査結果。
- 会話の本文は含めません。

## 定期実行
| ジョブ | 時刻 |
|---|---|
| `local.fcmacc.worker` | 0:30 と 4:00 |
| `local.fcmacc.ingest` | 2:15（最後に `records/knowledge/` をmainへローカルコミット。pushはしない） |
| `local.fcmacc.report` | 7:30 |

## 使い方
```
bin/fcmacc task add "題名" --cls implementation --body "完了条件まで書く"
bin/fcmacc worker run --dry-run     # 誰に振るかだけ確認（何も変えない）
bin/fcmacc worker run --live --max 1
bin/fcmacc report                   # 報告を画面に出す
git log task/<番号>                 # 成果を確認。取り込むなら人が main にマージ
```
