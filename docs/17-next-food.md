# NEXT FOOD（飲食出店者紹介）投稿画像の作り方

FCMのイベント前に Instagram へ出す「NEXT FOOD」画像（1枚に4店舗・2×2、緑地・黄色文字・FCMロゴ）を、毎回同じ品質で作るための手順。初回は 2026-12-13 舞鶴公園フリマ（E・F枠、12店舗・3枚）で作成した。

## 全体の流れ

1. WordPress で参加確定の店舗を読み取る（読み取りのみ）
2. 店舗ごとの提出ロゴを集める
3. `event.json` を書く（店舗・並び順・はめ込み方）
4. `build.py render` で PNG・SVG・Canva用タイルを書き出し、`build.py check` で検証
5. 書き出した PNG を目で見て確認する（切れ・欠け・日付）
6. Canva の編集用デザインを作る（公式デザインのコピーに差し替え）
7. Google Drive のイベントフォルダへ整理して保存し、`掲載店舗一覧と取得元` を添える

## 1. WordPress から参加確定の店舗を読む

- 画面：`wp-admin/admin.php?page=fcm-hub-applications&event_id[]=<ID>&booth_slot[]=E&booth_slot[]=F`
- `tools/nextfood/wp_extract.js` をそのページで実行する。画面の「CSV出力」と同じURLをページ内で読み込むだけで、保存や変更はしない。戻り値は参加確定の店舗と、ステータスごとの件数（メール・電話は出さない）。
- 掲載するのは「参加確定」だけ。キャンセル済・落選・応募受付済（選考待ち）・入金待ちは除外する。
  - ただし、当日精算などで事前決済がいらない区分があれば、入金待ちでも除外しない。決済金額の列で、同じ区画の他店舗が事前決済しているかを確かめてから判断する（12/13のE・F枠は全店が事前決済で、入金待ちの とりのや を除外）。
- 販売品目は CSV の「出店品目」列（「販売メニュー・価格」は空のことが多い）。

## 2. ロゴの集め方

- 取得の優先順位：①WordPressの申込に添付された「SNS紹介用の店舗ロゴ」→ ②過去のFCMのCanva・Drive素材 → ③店舗Instagramのプロフィール画像 → ④Instagramの投稿 → ⑤公式サイト → ⑥掲載元と店舗の一致を確かめられる過去の紹介ページ。
- ①は申込の編集画面（`post.php?post=<ID>&action=edit`）の ACF 項目 `field_fcm_business_sns_logo` にある。編集画面は開くだけで、保存しない（開くと数分間の「編集中」ロックが付くことがあるが、内容は変わらない）。
  - メディアのREST APIは401になる。添付画像のサムネイルURLから `-150x150` などを除いた元ファイルのURL（`wp-content/uploads/…`）を使う。
- 今回の申込にロゴが無い店舗は、同じ屋号・同じ品目の別イベントの申込に添付されたロゴを使ってよい。そのときは `source_note` に受付番号を書く（例：kei's kitchen は 2027/1/10 の申込のロゴ）。
- 似た名前の別店舗の画像、AIで作った画像は使わない。

## 3. event.json

制作フォルダ（例：`~/Documents/ChatGPT/舞鶴公園対応/output/20261213_NEXT_FOOD/`）に置く。

```json
{
 "template": "maizuru", "date": "2026.12.13", "event_id": 3900,
 "file_prefix": "20261213_舞鶴_NEXT_FOOD", "out_dir": "投稿用PNG",
 "confirmed": ["pitcrew", "..."],
 "pages": [["pitcrew", "caveman", "freshcandy", "keis"], ["..."]],
 "vendors": {
  "pitcrew": {"name": "the PITCREW", "slot": "E", "receipt": "FCM-3900-00255", "instagram": "pitcrew.jp",
              "src": "素材/01_WordPress提出/pitcrew.jpeg", "source_url": "https://…", "fit": "cover"},
  "bowbow": {"name": "BowBow Kitchen", "src": "…/bowbow.png", "fit": "contain", "crop": [147, 315, 790, 790],
             "bg": "#ffffff", "pad": 60}
 },
 "excluded": [{"name": "とりのや", "status": "入金待ち", "reason": "…"}]
}
```

- `pages`：1枚に4店舗、左上→右上→左下→右下。色（地色の明暗）とジャンル（カレー・甘味・ドリンク等）が1枚に偏らないように並べる。
- はめ込み方（1枠＝正方形）：
  - 正方形の画像：`"fit": "cover"`。外周に枠線などのゴミがあれば `crop: [x, y, w, h]`（正方形）で数pxだけ除く。
  - **正方形でない画像は切らない**。`"fit": "contain"` にして `bg` に画像の地色を指定し、周囲を塗り足して正方形にする（2026-12-12 オーナー指示）。余白が欲しいときは `pad`（px、3072px版の枠1385pxに対して）。
  - 縦長写真の中にロゴがある場合は、ロゴ全体と余白が入る正方形を `crop` で選び、`contain`＋`bg`＋`pad` で収める（BowBow Kitchen の例）。
  - `build.py check` は、正方形でない画像を `cover` で入れようとしていると止まる（`cover_cut`）。

## 4. 書き出しと検証

```
python3 tools/nextfood/build.py fetch  <event.json>   # source_url の画像を素材/ と data/vendor-assets/ に保存（既にあれば再利用）
python3 tools/nextfood/build.py render <event.json>   # PNG・SVG・Canva用タイル・確認用一覧
python3 tools/nextfood/build.py check  <event.json>   # 寸法・重複・参加確定との一致・素材の有無・cover切れ
```

書き出されるもの（制作フォルダ内）：

| 場所 | 中身 |
|---|---|
| `投稿用PNG/` | `{prefix}_{n}_投稿用_1080x1440.png`（Instagram用）と `{prefix}_{n}_高解像度_3072x4096.png` |
| `編集用データ/` | ページごとのSVG（背景＋店舗画像を別レイヤーで相対参照）、日付入り背景PNG |
| `素材/02_タイル画像_Canva取り込み用/` | 1400px角の正方形タイル（PNGと同じ切り出し・塗り足し） |
| `work/一覧_確認用.png` | 全ページを並べた確認用 |

画像の合成は macOS 標準の CoreGraphics（`tools/nextfood/imgtool.swift` → `data/bin/fcm-imgtool`、初回に自動でコンパイル）。Python は標準ライブラリだけ。外部URLには依存しない。

**目視確認**：書き出したPNGを必ず開いて、日付・イベント名、12店舗すべてのロゴがあるか、ロゴの端が切れていないか、枠の端に余計な線が出ていないかを見る。気になる箇所は `fcm-imgtool pixel <png> x y` で色を確かめる。

## 5. 雛形（templates/maizuru.json）

- 元画像：9/13 舞鶴の NEXT FOOD 投稿の原本（`雛形/0913_NEXT_FOOD_投稿原本.jpg`、3072×4096）。原本は上書きしない。
- 店舗枠：`tiles` の4つ（1385px角）。`tile_area_clear` で旧店舗画像を背景色で消してから並べる。
- 日付の文字：フォントを完全に合わせるため、原本の「2026.9.13」から文字を切り出して並べ直している。**使える文字は 2・0・6・.・9・1・3 だけ**（`date_line.glyphs`）。4・5・7・8 を含む日付は `render` が止まる。新しい日付を使うときは、その数字を含む過去の投稿原本から文字を切り出して `glyphs` に足すか、Canva側で日付を打ち直す。
- 別会場で使うときは、その会場の過去の投稿原本から同じ形の雛形JSONを作る（背景色・枠位置・日付行の位置を測る：`fcm-imgtool segments` / `runs`）。

## 6. Canva の編集用デザイン

- 公式の過去デザイン（例：9/13 NEXT FOOD）を **コピー** して使う。元デザインと、他のAIの下書きは変更しない。
- 不要ページを消し、`素材/02_タイル画像_Canva取り込み用/` のタイルをアップロード。
- 差し替え：枠の画像を選ぶ →「置き換え」→ アップロード一覧のタイルを選ぶ（ドラッグ＆ドロップは効かなかった）。
  - 文字と画像のグループや、透過画像＋色の四角でできた枠は、中身を消して、正方形の画像枠を複製（⌘D）して配置で位置を合わせる（配置パネルの 幅・高さ・X・Y）。他ページの枠をまとめてコピー＆ペーストすると同じ位置に入る。
- 日付：テキストをダブルクリックして「9」を「12」のように打ち直す。
- 2026-12-13 分：https://www.canva.com/design/DAHdeMC1SHg/ydZ_280IIUVuJBRN_NvjxQ/edit

## 7. Drive への保存

イベントフォルダ（例：`20261213 舞鶴`）の中に番号付きの制作物フォルダを作る。既存のファイル・フォルダは動かさない。共有設定は変えない。

```
03_SNS投稿_NEXT_FOOD_E・F枠/
  00_Canva編集用リンクと使い方.txt
  掲載店舗一覧と取得元.csv / .md      （掲載店舗・販売品目・Instagram・ロゴの元URL・加工内容・除外店舗と理由）
  01_投稿用PNG/                       （投稿用1080x1440 と 高解像度3072x4096）
  02_編集用データ/                    （SVG・日付入り背景・event.json・雛形原本・確認用一覧）
  03_素材_WordPress提出ロゴ/
  04_素材_正方形タイル_Canva取り込み用/
```

除外店舗のロゴ（例：入金待ちで除外した店舗）はアップロードしない。

## 8. キャプション

9/13 の投稿（https://www.instagram.com/p/DdJk05OzAP7/）の形に合わせる。絵文字は使わず、短く。

```
NEXT FOOD

12.13 舞鶴公園フリマのフードはこちら。（1/3）

<店名>の<看板メニュー>
@<instagram>
（4店舗、画像の並び順）

<回り方を想像させる2〜3行>

2026.12.13
舞鶴公園フリマ

#FukuokaCityMarket #舞鶴公園フリマ #fcm #福岡グルメ #福岡フリマ
```

- メニューは申込の「出店品目」と店舗のInstagramプロフィールから選ぶ。メンションは投稿前にアカウントが実在し店名と一致するかを確かめる。
- 9/13は店舗を共同投稿者（コラボ）に招待していた。位置情報は「舞鶴公園」。
- 12/13分は制作フォルダとDriveの `投稿キャプション.txt`。

## 自動化の今後

- 現状、WordPressの読み取りとCanvaの差し替えはブラウザ操作（Claude in Chrome）。`event.json` の下書き作成（CSV→店舗一覧、ロゴURLの取得）までをスクリプト化すれば、残りは `render`・`check`・目視確認だけになる。
- 雛形の数字の不足（4・5・7・8）は、それらを含む過去投稿から切り出して埋める。
