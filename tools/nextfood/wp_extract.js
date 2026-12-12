// NEXT FOOD 用：FCM WordPress「申込一覧」から出店者を読み取る（読み取り専用。保存・変更はしない）。
// 使い方（docs/17-next-food.md）：
//   1. ログイン済みのブラウザで
//      https://fukuokacitymarket.com/wp-admin/admin.php?page=fcm-hub-applications&event_id%5B0%5D=<イベントID>&booth_slot%5B0%5D=E&booth_slot%5B1%5D=F
//      を開く（区画は対象に合わせる）。
//   2. このファイルの中身をページ上で実行する（Claude in Chrome の javascript_tool など）。
//      画面の「CSV出力」と同じURLをページ内で fetch して読むだけで、ファイルはダウンロードしない。
//   3. 戻り値は「参加確定」の店舗と、ステータス別の件数。メール・電話は出力しない。
(async () => {
  let url = [...document.querySelectorAll('a')].map(a => String(a.href)).find(h => h.includes('fcm_hub_export_csv'));
  if (!url) {
    const f = [...document.querySelectorAll('form')].find(f => f.innerHTML.includes('fcm_hub_export_csv'));
    if (f) url = String(f.getAttribute('action')) + '?' + new URLSearchParams(new FormData(f)).toString();
  }
  if (!url) return 'CSV出力のリンクが見つかりません（絞り込み後の一覧画面で実行してください）';
  const text = (await (await fetch(url, { credentials: 'include' })).text()).replace(/^﻿/, '');
  const rows = [];
  let r = [], f = '', q = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (q) { if (c === '"') { if (text[i + 1] === '"') { f += '"'; i++; } else q = false; } else f += c; }
    else if (c === '"') q = true;
    else if (c === ',') { r.push(f); f = ''; }
    else if (c === '\n') { r.push(f); rows.push(r); r = []; f = ''; }
    else if (c !== '\r') f += c;
  }
  if (f || r.length) { r.push(f); rows.push(r); }
  const H = rows[0], col = name => H.indexOf(name);
  const pick = (row, name) => (row[col(name)] || '').replace(/\s+/g, ' ').trim();
  const data = rows.slice(1).filter(x => x[0]);
  const byStatus = {};
  data.forEach(x => { const s = pick(x, 'ステータス'); (byStatus[s] = byStatus[s] || []).push(pick(x, '屋号') + '(' + pick(x, '区画') + ')'); });
  const confirmed = data.filter(x => pick(x, 'ステータス') === '参加確定').map(x => ({
    receipt: pick(x, '受付番号'), name: pick(x, '屋号'), slot: pick(x, '区画'), status: pick(x, 'ステータス'),
    paid: pick(x, '決済金額'), menu: pick(x, '出店品目') || pick(x, '事業・商品内容') || pick(x, '販売メニュー・価格'),
    instagram: pick(x, 'Instagram'), links: pick(x, 'その他の活動リンク'),
  }));
  // 拡張機能がURL風の文字列を伏せるため、= & ? を空白にして返す
  return JSON.stringify({ byStatus, confirmed }, null, 1).replace(/[=&?]/g, ' ');
})();
