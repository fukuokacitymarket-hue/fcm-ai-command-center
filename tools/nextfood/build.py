#!/usr/bin/env python3
"""NEXT FOOD（飲食出店者紹介）画像の生成。標準ライブラリだけで動く（docs/17-next-food.md）。

  python3 tools/nextfood/build.py fetch  <event.json>   提出ロゴを素材庫へ保存（既にあれば再利用）
  python3 tools/nextfood/build.py render <event.json>   PNG・確認用一覧・編集用SVGを書き出す
  python3 tools/nextfood/build.py check  <event.json>   書き出したPNGの寸法・掲載店舗を検証

event.json の形は docs/17-next-food.md を参照。画像の合成は macOS 標準の CoreGraphics
（tools/nextfood/imgtool.swift → data/bin/fcm-imgtool）で行う。外部URLには依存しない。
"""
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[2]
TOOL_SRC = ROOT / "tools/nextfood/imgtool.swift"
TOOL_BIN = ROOT / "data/bin/fcm-imgtool"
TEMPLATES = ROOT / "tools/nextfood/templates"
ASSET_LIB = Path(os.environ.get("FCM_VENDOR_ASSETS", str(ROOT / "data/vendor-assets")))


def expand(p):
    return Path(os.path.expanduser(str(p)))


def imgtool(*args):
    if not TOOL_BIN.exists() or TOOL_BIN.stat().st_mtime < TOOL_SRC.stat().st_mtime:
        TOOL_BIN.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["swiftc", "-O", str(TOOL_SRC), "-o", str(TOOL_BIN)], check=True)
    r = subprocess.run([str(TOOL_BIN), *map(str, args)], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"fcm-imgtool {args[0]} failed: {r.stderr}")
    return r.stdout


def compose(spec, workdir):
    p = Path(workdir) / (Path(spec["out"]).stem + ".spec.json")
    p.write_text(json.dumps(spec, ensure_ascii=False, indent=1))
    imgtool("compose", p)


def load(event_path):
    ev = json.loads(Path(event_path).read_text())
    tpl = json.loads((TEMPLATES / f"{ev['template']}.json").read_text())
    ev["_dir"] = Path(event_path).resolve().parent
    return ev, tpl


def vendor_src(ev, key):
    v = ev["vendors"][key]
    p = expand(v["src"])
    return p if p.is_absolute() else ev["_dir"] / p


# ---------------------------------------------------------------- fetch
def fetch(ev):
    """提出ロゴ（WordPressのメディアURL）を素材庫と制作フォルダに保存する。読むだけで、WordPressには何も書かない。"""
    for key, v in ev["vendors"].items():
        dest = vendor_src(ev, key)
        lib = ASSET_LIB / v.get("instagram", key).lower()
        if dest.exists():
            print("keep", key, dest.name)
        else:
            cached = sorted(lib.glob("wp_*" + dest.suffix)) if lib.exists() else []
            if cached and not v.get("source_url"):
                shutil.copy2(cached[-1], dest)
                print("reuse", key, cached[-1])
                continue
            url = v["source_url"]
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (FCM NEXT FOOD builder)"})
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(urllib.request.urlopen(req, timeout=60).read())
            print("fetched", key, url)
        lib.mkdir(parents=True, exist_ok=True)
        cache = lib / ("wp_" + Path(v.get("source_url", dest.name)).name)
        if not cache.exists():
            shutil.copy2(dest, cache)
        meta = lib / "source.json"
        info = json.loads(meta.read_text()) if meta.exists() else {}
        info.update({"name": v["name"], "instagram": v.get("instagram"), "latest": cache.name,
                     "source_url": v.get("source_url"), "source_note": v.get("source_note")})
        meta.write_text(json.dumps(info, ensure_ascii=False, indent=1))


# ---------------------------------------------------------------- date line
def date_layers(tpl, date_text, base):
    d = tpl["date_line"]
    g = d["glyphs"]
    missing = [c for c in date_text if c not in g]
    if missing:
        raise SystemExit(f"日付の文字 {missing} が雛形の glyphs にありません（docs/17 の「日付の文字」を参照）")
    m = d["margin"]
    # 文字の並び（左端からの位置）を計算
    pieces, x, prev = [], 0, None
    for c in date_text:
        if prev is not None:
            x += d["gap"] + (d["gap_before_1"] if c == "1" else 0) + (d["gap_after_1"] if prev == "1" else 0)
        x0, x1 = g[c]
        pieces.append((x0, x1, x))
        x += x1 - x0 + 1
        prev = c
    x += d["gap_tail"] + (d["gap_after_1"] if prev == "1" else 0)
    t0, t1 = d["tail"]
    pieces.append((t0, t1, x))
    total = x + (t1 - t0 + 1)
    left = round((tpl["size"][0] - total) / 2)
    y, h = d["band"]
    cx, cy, cw, ch = d["clear"]
    layers = [{"type": "rect", "x": cx, "y": cy, "w": cw, "h": ch, "color": tpl["background"]}]
    for x0, x1, pos in pieces:
        w = x1 - x0 + 1 + 2 * m
        layers.append({"type": "image", "src": str(base), "crop": [x0 - m, y, w, h], "fit": "fill",
                       "x": left + pos - m, "y": y, "w": w, "h": h})
    return layers


# ---------------------------------------------------------------- render
def tile_layer(ev, key, box):
    v = ev["vendors"][key]
    x, y, w, h = box
    L = {"type": "image", "src": str(vendor_src(ev, key)), "x": x, "y": y, "w": w, "h": h,
         "fit": v.get("fit", "cover"), "bg": v.get("bg", "#ffffff"), "pad": v.get("pad", 0)}
    if v.get("crop"):
        L["crop"] = v["crop"]
    if v.get("anchor"):
        L["coverAnchor"] = v["anchor"]
    return L


def page_spec(ev, tpl, keys, out):
    base = expand(tpl["base"])
    W, H = tpl["size"]
    layers = [{"type": "image", "src": str(base), "x": 0, "y": 0, "w": W, "h": H, "fit": "fill"}]
    layers += date_layers(tpl, ev["date"], base)
    cx, cy, cw, ch = tpl["tile_area_clear"]
    layers.append({"type": "rect", "x": cx, "y": cy, "w": cw, "h": ch, "color": tpl["background"]})
    for key, box in zip(keys, tpl["tiles"]):
        layers.append(tile_layer(ev, key, box))
    return {"width": W, "height": H, "out": str(out), "layers": layers}


def svg_source(ev, tpl, keys, png_out, svg_out):
    """編集用の元データ。日付行まで差し替えた背景（タイル無し）＋各店舗画像を別レイヤーで並べたSVG。
    画像は同じフォルダの相対パスで参照する（Figma・Illustrator・Inkscape 等で開ける）。"""
    W, H = tpl["size"]
    rel = lambda p: os.path.relpath(p, svg_out.parent)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
             f'<image id="背景_日付入り" x="0" y="0" width="{W}" height="{H}" xlink:href="{escape(rel(png_out))}"/>']
    for key, (x, y, w, h) in zip(keys, tpl["tiles"]):
        v = ev["vendors"][key]
        fit = v.get("fit", "cover")
        par = "xMidYMid slice" if fit == "cover" else "xMidYMid meet"
        pad = v.get("pad", 0)
        src = vendor_src(ev, key)
        iw, ih = map(int, imgtool("info", src).split())
        cx, cy, cw, ch = v.get("crop") or [0, 0, iw, ih]
        # 入れ子の svg の viewBox で切り出し範囲を表す（画像そのものは無加工のまま参照）
        parts.append(f'<g id="{escape(v["name"])}"><rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{v.get("bg", "#ffffff")}"/>'
                     f'<svg x="{x + pad}" y="{y + pad}" width="{w - 2 * pad}" height="{h - 2 * pad}" viewBox="{cx} {cy} {cw} {ch}" preserveAspectRatio="{par}">'
                     f'<image x="0" y="0" width="{iw}" height="{ih}" xlink:href="{escape(rel(src))}"/></svg></g>')
    parts.append("</svg>")
    svg_out.write_text("\n".join(parts))


def render(ev, tpl):
    out = ev["_dir"] / ev.get("out_dir", "out")
    work = ev["_dir"] / "work"
    for d in (out, work):
        d.mkdir(parents=True, exist_ok=True)
    pages = ev["pages"]
    prefix = ev["file_prefix"]
    made = []
    for i, keys in enumerate(pages, 1):
        if len(keys) != len(tpl["tiles"]):
            raise SystemExit(f"{i}枚目の店舗数が {len(keys)} です（{len(tpl['tiles'])} 必要）")
        hi = out / f"{prefix}_{i}_高解像度_{tpl['size'][0]}x{tpl['size'][1]}.png"
        compose(page_spec(ev, tpl, keys, hi), work)
        for ew, eh in tpl.get("export_sizes", []):
            post = out / f"{prefix}_{i}_投稿用_{ew}x{eh}.png"
            compose({"width": ew, "height": eh, "out": str(post),
                     "layers": [{"type": "image", "src": str(hi), "x": 0, "y": 0, "w": ew, "h": eh, "fit": "fill"}]}, work)
            made.append(post)
        made.append(hi)
        # 編集用：タイル無しの背景（日付差し替え済み）とSVG
        src_dir = ev["_dir"] / "編集用データ"
        src_dir.mkdir(exist_ok=True)
        bg = src_dir / f"{prefix}_背景_日付入り.png"
        if i == 1:
            spec = page_spec(ev, tpl, [], bg)
            compose(spec, work)
        svg_source(ev, tpl, keys, bg, src_dir / f"{prefix}_{i}.svg")
    # Canva 取り込み用：各店舗のタイル（PNGと同じ切り出し・余白・背景色の正方形）
    tile_dir = ev["_dir"] / "素材" / "02_タイル画像_Canva取り込み用"
    tile_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    for keys in pages:
        for key in keys:
            n += 1
            v = ev["vendors"][key]
            safe = "".join(c for c in v["name"] if c not in '/\\:*?"<>|')
            L = tile_layer(ev, key, [0, 0, 1400, 1400])
            if L.get("pad"):
                L["pad"] = round(L["pad"] * 1400 / tpl["tiles"][0][2])
            compose({"width": 1400, "height": 1400, "out": str(tile_dir / f"{n:02d}_{safe}.png"), "layers": [L]}, work)
    # 確認用一覧
    W, H = tpl["size"]
    tw, th = 540, round(540 * H / W)
    sheet = {"width": tw * len(pages) + 20 * (len(pages) + 1), "height": th + 40, "background": "#222222",
             "out": str(work / "一覧_確認用.png"), "layers": []}
    for i, keys in enumerate(pages):
        sheet["layers"].append({"type": "image", "src": str(out / f"{prefix}_{i + 1}_高解像度_{W}x{H}.png"),
                                "x": 20 + i * (tw + 20), "y": 20, "w": tw, "h": th, "fit": "fill"})
    compose(sheet, work)
    for m in made:
        print("wrote", m)


def cover_cut(v, iw, ih):
    """枠に「cover」で入れると画像の端が切れる割合（0〜1）。正方形（±2%）なら 0。
    正方形でないロゴは切らずに contain＋bg（地色）で周囲を塗り足すのが決まり（docs/17）。"""
    if v.get("fit", "cover") != "cover":
        return 0.0
    w, h = (v["crop"][2], v["crop"][3]) if v.get("crop") else (iw, ih)
    r = max(w, h) / min(w, h)
    return 0.0 if r <= 1.02 else 1 - 1 / r


def check(ev, tpl):
    out = ev["_dir"] / ev.get("out_dir", "out")
    keys = [k for p in ev["pages"] for k in p]
    dup = {k for k in keys if keys.count(k) > 1}
    assert not dup, f"重複: {dup}"
    expected = set(ev.get("confirmed", keys))
    assert set(keys) == expected, f"掲載と参加確定が一致しません: 不足 {expected - set(keys)} / 余分 {set(keys) - expected}"
    for i in range(1, len(ev["pages"]) + 1):
        for f in out.glob(f"{ev['file_prefix']}_{i}_*.png"):
            w, h = map(int, imgtool("info", f).split())
            print(f.name, w, h)
    for k in keys:
        assert vendor_src(ev, k).exists(), f"素材がありません: {k}"
        iw, ih = map(int, imgtool("info", vendor_src(ev, k)).split())
        cut = cover_cut(ev["vendors"][k], iw, ih)
        assert not cut, (f"{ev['vendors'][k]['name']}: 正方形でない画像を cover で入れると {cut:.0%} 切れます。"
                         "fit を contain にして bg に地色を指定し、周囲を塗り足してください")
    print(f"OK: {len(keys)}店舗 / {len(ev['pages'])}枚 / 重複なし / 参加確定と一致")


if __name__ == "__main__":
    cmd, path = sys.argv[1], sys.argv[2]
    ev, tpl = load(path)
    {"fetch": fetch, "render": lambda e: render(e, tpl), "check": lambda e: check(e, tpl)}[cmd](ev)
