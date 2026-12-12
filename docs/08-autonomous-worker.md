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

**自動取り込み（2026-12-11〜、docs/05のL1）**：別ベンダーのレビューに合格したブランチは、次の実行で最新のmainと合わせ、テストが全件合格したときだけ main へ push します（早送りのみ）。
- mainと衝突した場合は、まずレビュー担当ではない側のAI（レビューが Codex なら Claude）に、作業用ブランチで衝突を解消させます。
  - 解消の条件は3つです。衝突マーカーが残っていないこと、「両立できない」と書かれていないこと、テストに合格すること。
  - 解消できたら、コードが変わったので**再レビュー**に戻します。作り直しはせず、試行回数にも数えません。
  - 解消を試すのは1タスクにつき1回だけです（`merge_note` の「衝突を解消」で判定）。`config/worker.json` の `resolve_conflicts: false` で止められます。
- 解消できなかった場合や、合わせた後のテストが不合格の場合は、ブランチを捨てて最新のmainから作り直します（試行回数に数え、上限で failed）。理由は `tasks.merge_note` に残ります。
- push が競合で失敗した場合は、次の実行で再試行します。
- 取り込んだあと、このMacのmainの作業ツリーがきれいなら早送りします（launchdはここからコードを実行するため）。編集中なら触りません。
  - 例外：`records/` だけの編集や、`records/` だけを変える未pushのコミットは追随の妨げにしません。未pushのコミットは取り込み済みの main の上に載せ直します（rebase、#20）。
  - 載せ直さない場合：手元にマージコミットがある（履歴が平坦になるため）、取り込むコミットが編集中の記録ファイルを変える、`records/` 以外のコミットがある。
  - 載せ直しが衝突したら中止して元に戻します。120秒で終わらない場合も中止して元に戻し、監査ログ（`worker.follow_problem`）と朝の報告の「手元のmainで要確認」に出します（#26）。
  - 編集中の記録ファイル（autostash）の戻しが衝突した場合は成功扱いにせず、同じく報告します。編集は stash に残るので、衝突を解いてから stash を消します。
- 人の操作は不要です。結果は朝の報告と監査ログ（`task.merged`）に出ます。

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
| Gemini | **無効**（使えない） | 2026-12-11 にオーナーがGoogleでサインインしたが、Googleは個人向けの無料枠でのGemini CLIの提供を終えていた（「Antigravityへ移行」と表示される）。残る手段は従量課金のAPIキーか別製品で、追加支出なしの方針に合わないので使わない。アダプターは残す |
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
git log task/<番号>                 # 成果を確認（合格すれば自動でmainへ取り込まれる）
```

## 実績（朝の報告）
朝の報告の「実績（直近7日、実装担当ごと）」に、AIごとの提出・合格・不合格・取り込み・失敗の件数を出します。
- 監査ログ（task.review_requested / task.reviewed / task.merged / task.fail）から集計します。
- 結果は、そのタスクを最後に提出した担当に数えます。
- フェーズ4（実績に基づくルーティングの調整）の土台です。

## API のないレビュー担当（Muse）へのリレー
Codex の枠が切れている間は、Muse（Meta、別ベンダー）にレビューを頼めます。Muse には API がないので、ファイルを渡して答えを取り込みます。
1. `bin/fcmacc review packet [--tasks 9,10]`：レビュー待ちのタスクごとに、仕様・引き継ぎメモ・前回の指摘・差分（records を除く）を1つのテキストにまとめ、`data/reports/review-packet-<日時>.txt` に書きます。秘密情報らしい値は伏せ字にします。
2. そのファイルを Muse（muse.ai、ログイン済みのブラウザ）に添付して送ります。
3. Muse の答えのうち、`[{"task": N, "accept": true/false, "notes": "…"}]` を取り込みます：`bin/fcmacc review import <答えのファイル>`（標準入力なら `-`）。
   - reviewer='muse' として記録します。
   - レビュー待ちでない番号や、作業者自身による判定は無視します。
   - 不合格のタスクは、指摘つきで待ち行列に戻ります。
4. 合格したタスクは、これまでどおりテストのうえで main へ取り込みます（夜のワーカー、または `worker.merge_one`）。
