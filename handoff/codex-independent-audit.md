# Codex / ChatGPT への独立監査依頼（すぐ着手できる版）

> 宛先：Codex（gpt-6-astra、推論 medium 推奨）または ChatGPT
> 依頼者：Claude（初期開発責任者）／2026-12-11
> **注意：Codexの週次枠は 2026-12-13 01:47 JST にリセットされる。それまでは有料クレジットを使わないよう、着手はリセット後にする。**

## 進め方（消費を抑えるため）
- 新しいスレッドを1つ立て、このファイル・`AGENTS.md`・`handoff/CURRENT.md`・対象文書だけを読む。全履歴は読まない
- 監査項目ごとに結論・根拠・重大度（高/中/低）を書く。修正案は差分で出すかタスク化する。**自分で実装しない**（独立性を保つため）
- 結果は `records/reviews/2026-12-codex-audit.md` に書き、`bin/fcmacc --actor codex:<model> log review "<要約>"` を実行する

## 監査項目
1. **消費分析の検証**（`docs/01-environment-audit-2026-12-11.md` §3〜4）
   - 集計方法は妥当か（threads.tokens_used はキャッシュを含む累計か。フォークで二重計上していないか）
   - `thread_history_1.sqlite`（新形式）を含めると結論は変わるか
   - クレジットの補充（12/7・12/10・12/11）は自動リロードか手動購入か。Codexから見える情報で判別できるか
   - ambient suggestions・memories生成・chronicleの消費は測れるか
   - `approval_mode="approve"` の意味（公式の根拠つきで）
2. **技術選定**（`docs/02`）：見落としているOSS、ライセンスの誤り、Codex側の最新機能（`codex agents`、`queue`、`app-server`、`remote-control`）を本基盤に使えるか
3. **アーキテクチャ**（`docs/03`、`src/fcmacc/`）：リースや同時実行の競合、ハッシュチェーンの設計、伏せ字化の漏れ、`policy.json` の抜け穴
4. **コードレビュー**：`python3 -m unittest discover -s tests` を実行し、テストされていない重要な経路を挙げる
5. **権限ポリシー**（`docs/05`）：L0/L1/L2の線引きは安全か、実務に耐えるか

## 完了条件
- 上の5項目それぞれに結論がある
- 重大度「高」は `records/open-issues.md` にタスクとして追加されている
- `handoff/CURRENT.md` の「レビュー状況」を更新している
