# 既存技術の比較と採用方針（2026-12-11）

方針：**独自開発は「つなぎ目」に限る。** 各領域では既存技術を採用するか、将来乗り換えられるインターフェースだけを先に決めておく。選定基準は次の4つ：(1) 追加費用ゼロ、(2) このMacで今日から動く（Homebrew・Node・Dockerなし）、(3) 品質と保守性、(4) 将来の乗り換えやすさ。

> 注意：星の数や機能は各プロジェクトのREADMEや紹介記事による自己申告で、比較記事にも広告的なものが多い。**導入の直前に、各リポジトリでライセンスと活動状況を再確認する**（Codexの独立監査の対象）。

## 1. マルチエージェント管理・CLI連携

| 候補 | 概要 | ライセンス | 評価 |
|---|---|---|---|
| **ベンダーCLI本体**（Claude Code `-p`、Codex `exec`、将来は Gemini CLI） | 各社公式のエージェント。サブスク認証のまま非対話で実行できる | 各社規約 | **採用（実行エンジン）**。「実行は自作しない」という原則の中心 |
| Claude Squad | tmux＋worktreeで複数CLIを並列実行 | AGPL-3.0 | 人間が並列操作するための道具。自律管理には不向き。参考にする |
| Crystal / Orca / Paradev（旧Superset）/ Parallel Code | デスクトップアプリ。CLIごとにworktreeを分離 | MIT等 | GUI中心。24時間の自律運用の中核にはしない。**worktree分離の方式は採用** |
| Bernstein | Pythonの決定的オーケストレータ。テストで検証して自動コミット | 要確認 | 設計思想が近い。フェーズ2で再評価 |
| Maestro-orchestrate / multi-agent-orchestrator-skill | スキルとして複数CLIを統括 | 要確認 | スキル形式は参考になる |
| OpenHands / Goose / OpenCode / Aider | 独立したエージェント実装 | MIT/Apache | ローカルLLMの実行役として**フェーズ3で候補** |
| A2A（Agent2Agent）プロトコル | エージェント間通信の標準 | Apache-2.0 | 外部サービス化の段階で採用を検討。今は過剰 |

**結論**：オーケストレーションは「タスク表＋アダプター＋worktree」という薄い自作層にする。各CLIをそのまま呼び出す。比較記事でも「タスクの種類に応じてClaude・Codex・Geminiを動的に振り分ける完成品のOSSはまだない」とされており、ルーターは自作する価値がある部分と判断した。

## 2. 永続タスク管理・ワークフロー

| 候補 | 構成 | 評価 |
|---|---|---|
| **SQLite＋リース方式の自作キュー** | 1ファイル、標準ライブラリだけ | **採用（フェーズ1）**。現状の規模（1台・数十タスク/日）に合う。リース期限切れ→再投入で自動復旧 |
| beads（git管理の課題グラフ） | エージェントがタスクを取得・完了する | Go製。導入には手間がかかる。**データ形式は参考**。依存関係とparentの概念を取り込み済み |
| Inngest | 単一バイナリ。ローカルはSQLite、本番はPostgres | フェーズ3の第一候補（24時間化・Webhook受信）。ライセンス表記が資料ごとに違うため要確認 |
| DBOS | ライブラリ型。Postgresに状態を記録 | Postgres導入時の候補 |
| Temporal | 最も成熟しているが、運用が重い（複数サービス＋DB） | 現段階では過剰 |
| Hatchet / Trigger.dev / Restate | Postgresやコンテナ多数 / BSLライセンス | 不採用（重い、またはライセンス） |

**乗り換え条件**：Webhookの受信（LINE等）、並列ワーカー10以上、複数マシン運用のどれかが必要になったら、Inngestへの移行を検討する（ADR-0002）。

## 3. 共有メモリ

| 候補 | 方式 | 評価 |
|---|---|---|
| **Markdown（git）＋SQLite FTS5索引** | 正本は人が読めるファイル、検索は索引 | **採用**。人間・どのAIでも読める。trigramで日本語も検索できる |
| **Google Drive「AI共通開発室」** | 既存の全プロジェクト共通ルール | **接続する（ADR-0004）**。プロジェクトをまたぐ正本として尊重し、二重管理を避ける |
| Basic Memory | Markdown＋MCP | 方式がほぼ同じ。AGPL-3.0。フェーズ2のMCP化で参考にする |
| Mem0 | ホスト型/OSS、Claude Codeプラグインあり | 外部送信を伴うので個人・経理データには使わない |
| Graphiti（Zep） | 時系列の知識グラフ（Apache-2.0） | 「個人の思想・経験」の段階で再評価。Neo4j等が必要 |
| Letta | git管理のメモリへ移行中（情報が食い違う） | 様子見 |
| Codex memories / Claude memory | 各ベンダーの内蔵機能 | **正本にしない**（既存のDriveルールでも「メモリのみを正本にしない」） |

## 4. モデルルーティング・利用量管理

| 候補 | 評価 |
|---|---|
| **自作ルーター（`config/models.json`）＋ローカルログ収集** | **採用**。サブスク枠（週次%）を見て振り分ける機能は既製品にない。APIゲートウェイ系は従量課金が前提で、今回の方針と合わない |
| LiteLLM | API従量課金の予算管理には優秀（MIT）。**API課金を使う段階になったら採用**（今は使わない） |
| OpenRouter / RouteLLM | 有料APIが前提、または学習済みのルーター。現段階では不採用 |
| ccusage（Claude Code/Codexのローカルログ集計） | Node製。同じ考え方を `usage.py` に最小限で実装した。Nodeを導入したら併用を検討 |
| Langfuse / Phoenix / OpenTelemetry | トレース・評価の基盤。監査ログのフィールド設計はOTelの意味規約に寄せておき、フェーズ3で出力を検討 |

## 5. 監査ログ・権限・バックアップ

| 領域 | 採用 |
|---|---|
| 監査ログ | SQLiteの追記専用テーブル（更新・削除はトリガで禁止）＋ハッシュチェーン＋日次JSONLミラー（git） |
| 権限 | ベンダーCLI自体の仕組み（Codex sandbox、Claude permission mode・allowedTools）＋ `config/policy.json` で危険なフラグを拒否＋L2承認テーブル |
| 秘密情報 | 保存前に必ず伏せ字化（`redact.py`）。将来はmacOSキーチェーン（`security` コマンド）で管理し、平文の.envは置かない |
| バックアップ | SQLiteのオンラインバックアップ（世代管理）＋git push（非公開GitHub）＋Time Machine（推奨） |
| 常駐・自動復旧 | macOS `launchd`（標準・無料）で定期実行。リース方式で取りこぼしを再投入する |

## 6. ローカルAI（フェーズ3）

M5・24GBでは、MLX（Apple公式）またはllama.cppで7〜14B級の量子化モデルが実用的に動く。用途は**機密データの一次処理**（レシート・明細の分類、個人情報のマスキング）と、大量の軽作業。品質が必要な判断はクラウドのAIに回す。ディスク空きの確保（モデル1つ5〜10GB）が前提。

## 出典
- [awesome-cli-coding-agents](https://github.com/bradagi/awesome-cli-coding-agents) / [Open Source AI Coding Agent Orchestrators (2026)](https://www.zuse.sh/blog/open-source-coding-agent-orchestrators) / [openalternative: orchestrators](https://openalternative.co/categories/developer-tools/ai-assisted-coding/ai-coding-agent-orchestrators) / [Orca](https://www.onorca.dev/) / [Paradev](https://superset.sh/) / [maestro-orchestrate](https://github.com/josstei/maestro-orchestrate) / [multi-agent-orchestrator-skill](https://github.com/hyw007726/multi-agent-orchestrator-skill) / [ai-orchestrator](https://github.com/RobBrautigam/ai-orchestrator) / [multi-agent CLI orchestration](https://agentmarketcap-1.onbex.co/blog/2026/04/06/open-source-multi-agent-cli-orchestration-parallel-code-claude-bridge-moonmind)
- [Best AI Agent Memory Frameworks 2026](https://atlan.com/know/best-ai-agent-memory-frameworks-2026/) / [Best MCP memory server for coding agents](https://dev.to/heinrichneb/best-mcp-memory-server-for-coding-agents-in-2026-15ch) / [Mem0 vs Zep vs Letta vs local ledger](https://pulse.strategic-innovations.ai/compare) / [Best MCP Memory Servers](https://hjarni.com/blog/best-mcp-memory-server)
- [Temporal alternatives 2026](https://dev.to/hpoyrazk/temporal-alternatives-in-2026-durable-workflows-without-workers-20b1) / [Self-hosting AI agent infrastructure](https://cadenya.com/other-content/self-hosting-ai-agent-infrastructure) / [Durable execution deep dive](https://labhub.hopto.org/blog/culture/2026-05-14-durable-execution-engines-2026-temporal-restate-inngest-trigger-dev-dbos-deep-dive-2026?lang=en) / [Hatchet for AI agents](https://cadenya.com/other-content/hatchet-for-ai-agents)
