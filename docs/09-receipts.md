# レシート取り込み（フェーズ3 最初の実務機能）

レシートや領収書の画像を受付フォルダに置くだけで、記帳の候補が作られます。人が確認したら、会計ソフトに取り込めるCSVを月ごとに出力します。費用はかかりません。

## 流れ
1. **受付**：画像またはPDF（jpg・png・heic・pdf など）を `data/receipts/inbox/` に置きます。場所は `config/receipts.json` の `inbox` で変えられます。iPhoneから送るなら、iCloud Driveのフォルダを指定すると便利です。
2. **文字認識（このMacの中だけ）**：macOS標準のVision（`tools/ocr.swift`。初回に自動でコンパイル）で日本語を読み取ります。画像は外に出しません。
3. **伏せ字化**：クレジットカード番号・会員番号・ポイントカード番号などを `<REDACTED>` に置き換えます。
4. **AIの提案**：伏せ字にした文字列だけを Claude（サブスク、haiku/low）に送ります。日付・取引先・税込金額・消費税額・税率・支払方法・登録番号・勘定科目・摘要を候補として作らせます。読めない項目は空のままにさせます。
5. **学習した規則**：過去に人が確定した「取引先→勘定科目」が `config/receipts.json` の `rules` にあれば、AIの案より規則を優先します。
6. **人の確認**：確定できるのは人（actor が `human:`）だけです。AIは確定できません。訂正しながら確定すると、その取引先の規則を覚えます。
7. **出力**：`bin/fcmacc receipt export --month 2026-12` で `data/exports/receipts-2026-12.csv`（UTF-8 BOM付き、所有者のみ読める）を書き出します。列は日付・取引先・勘定科目・税込金額・消費税額・税率・支払方法・登録番号・摘要・管理番号で、freee・マネーフォワードなどの取り込み画面で対応付けます。

元の画像は `data/receipts/archive/<年-月>/` に移し、所有者だけが読めるようにします。同じ画像をもう一度置いた場合は重複として扱い、二重に登録しません。

## 使い方
```
bin/fcmacc receipt scan                       # 受付フォルダを処理（launchdが30分ごとにも実行）
bin/fcmacc receipt list --status suggested    # 確認待ち
bin/fcmacc receipt show 12                    # 1件の詳細（伏せ字済みのOCR文字列を含む）
bin/fcmacc --actor human:owner receipt confirm 12                      # そのまま確定
bin/fcmacc --actor human:owner receipt confirm 12 --account 会議費 --total 1650   # 直して確定
bin/fcmacc --actor human:owner receipt reject 12 --memo "私用"
bin/fcmacc receipt export --month 2026-12
```
朝の報告に、確認待ちの件数が出ます。

## 注意
- **税務の判断は人と税理士が行います。** AIの案はあくまで入力の手間を減らすためのものです。
- これは入力を助ける道具で、電子帳簿保存法のスキャナ保存の要件（タイムスタンプ、検索要件など）を満たす保管庫ではありません。原本や正式な保存方法は、税理士・会計ソフトの機能に従ってください。
- 今後の拡張：LINE公式アカウントからの受付（Webhookの公開はL2）、銀行・カード明細CSVの取り込みと突合。
