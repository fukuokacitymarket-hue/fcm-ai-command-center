// NEXT FOOD 紹介画像の合成ツール（macOS標準の CoreGraphics だけを使う。追加インストール不要・通信なし）
//
// 使い方:
//   imgtool compose <spec.json>            spec に従って PNG を書き出す
//   imgtool segments <png> <x> <y> <w> <h> <hex> <tol>
//                                          指定範囲で色(hex)に近い画素の列方向のまとまり（文字の区切り）を出す
//   imgtool runs <png> <axis:x|y> <pos> <hex> <tol>
//                                          1行(または1列)で色に近い区間を出す（枠の位置の計測用）
//   imgtool info <image>                   幅・高さ
//
// spec.json:
// { "width":3072, "height":4096, "background":"#59a23f", "out":"/path/out.png",
//   "layers":[
//     {"type":"image","src":"/path/base.png","x":0,"y":0,"w":3072,"h":4096,"fit":"fill",
//      "crop":[sx,sy,sw,sh]},                         // crop は元画像側の切り出し（左上原点・px）
//     {"type":"rect","x":..,"y":..,"w":..,"h":..,"color":"#ffffff"},
//     {"type":"image","src":"logo.png","x":..,"y":..,"w":..,"h":..,"fit":"contain","pad":60,"bg":"#ffffff"}
//   ]}
// 座標はすべて左上原点。fit: contain（全体を収める）/ cover（枠を埋めて中央で切る）/ fill（引き伸ばし）。
// coverAnchor: [0..1, 0..1] で cover 時の切り出し中心を指定できる（既定 0.5,0.5）。
import Foundation
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers

func fail(_ m: String) -> Never { FileHandle.standardError.write((m + "\n").data(using: .utf8)!); exit(1) }

func loadImage(_ path: String) -> CGImage {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil) else { fail("読めません: \(path)") }
    // EXIF の向きを反映したサムネイル生成で正しい向きの全体画像を得る
    let opts: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
                                 kCGImageSourceCreateThumbnailWithTransform: true,
                                 kCGImageSourceThumbnailMaxPixelSize: 20000]
    if let img = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) { return img }
    guard let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else { fail("画像を作れません: \(path)") }
    return img
}

func color(_ hex: String) -> CGColor {
    var s = hex.trimmingCharacters(in: .whitespaces)
    if s.hasPrefix("#") { s.removeFirst() }
    var v: UInt64 = 0; Scanner(string: s).scanHexInt64(&v)
    let a: CGFloat = s.count == 8 ? CGFloat(v & 0xff) / 255 : 1
    if s.count == 8 { v >>= 8 }
    return CGColor(srgbRed: CGFloat((v >> 16) & 0xff) / 255, green: CGFloat((v >> 8) & 0xff) / 255,
                   blue: CGFloat(v & 0xff) / 255, alpha: a)
}

func rgb(_ hex: String) -> (Int, Int, Int) {
    var s = hex; if s.hasPrefix("#") { s.removeFirst() }
    var v: UInt64 = 0; Scanner(string: s).scanHexInt64(&v)
    return (Int((v >> 16) & 0xff), Int((v >> 8) & 0xff), Int(v & 0xff))
}

func makeContext(_ w: Int, _ h: Int) -> CGContext {
    guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                              space: CGColorSpace(name: CGColorSpace.sRGB)!,
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { fail("context") }
    ctx.interpolationQuality = .high
    // 左上原点に揃える
    ctx.translateBy(x: 0, y: CGFloat(h)); ctx.scaleBy(x: 1, y: -1)
    return ctx
}

func drawImage(_ ctx: CGContext, _ img: CGImage, in r: CGRect) {
    // 左上原点の context に画像を正立で描く
    ctx.saveGState()
    ctx.translateBy(x: r.minX, y: r.maxY); ctx.scaleBy(x: 1, y: -1)
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: r.width, height: r.height))
    ctx.restoreGState()
}

func num(_ d: [String: Any], _ k: String, _ def: Double = 0) -> Double {
    if let v = d[k] as? Double { return v }; if let v = d[k] as? Int { return Double(v) }; return def
}

func savePNG(_ img: CGImage, _ path: String) {
    let url = URL(fileURLWithPath: path)
    try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    guard let dst = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else { fail("書けません: \(path)") }
    CGImageDestinationAddImage(dst, img, nil)
    if !CGImageDestinationFinalize(dst) { fail("保存失敗: \(path)") }
}

func compose(_ specPath: String) {
    guard let data = FileManager.default.contents(atPath: specPath),
          let spec = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { fail("spec を読めません") }
    let W = Int(num(spec, "width")), H = Int(num(spec, "height"))
    let ctx = makeContext(W, H)
    if let bg = spec["background"] as? String { ctx.setFillColor(color(bg)); ctx.fill(CGRect(x: 0, y: 0, width: W, height: H)) }
    for layer in (spec["layers"] as? [[String: Any]]) ?? [] {
        let r = CGRect(x: num(layer, "x"), y: num(layer, "y"), width: num(layer, "w"), height: num(layer, "h"))
        switch layer["type"] as? String ?? "" {
        case "rect":
            ctx.setFillColor(color(layer["color"] as? String ?? "#ffffff")); ctx.fill(r)
        case "image":
            var img = loadImage(layer["src"] as! String)
            if let c = layer["crop"] as? [Double], c.count == 4,
               let cut = img.cropping(to: CGRect(x: c[0], y: c[1], width: c[2], height: c[3])) { img = cut }
            if let bg = layer["bg"] as? String { ctx.setFillColor(color(bg)); ctx.fill(r) }
            let pad = num(layer, "pad")
            let box = r.insetBy(dx: pad, dy: pad)
            let iw = Double(img.width), ih = Double(img.height)
            let fit = layer["fit"] as? String ?? "contain"
            ctx.saveGState(); ctx.clip(to: r)
            if fit == "fill" {
                drawImage(ctx, img, in: box)
            } else if fit == "cover" {
                let s = max(box.width / iw, box.height / ih)
                let dw = iw * s, dh = ih * s
                let anchor = (layer["coverAnchor"] as? [Double]) ?? [0.5, 0.5]
                let dx = box.minX - (dw - box.width) * anchor[0], dy = box.minY - (dh - box.height) * anchor[1]
                drawImage(ctx, img, in: CGRect(x: dx, y: dy, width: dw, height: dh))
            } else {
                let s = min(box.width / iw, box.height / ih)
                let dw = iw * s, dh = ih * s
                drawImage(ctx, img, in: CGRect(x: box.midX - dw / 2, y: box.midY - dh / 2, width: dw, height: dh))
            }
            ctx.restoreGState()
        default: fail("未知の layer: \(layer)")
        }
    }
    guard let out = ctx.makeImage() else { fail("makeImage") }
    savePNG(out, spec["out"] as! String)
    print("wrote \(spec["out"] as! String) \(W)x\(H)")
}

// 画素の読み出し（左上原点、RGBA）
func pixels(_ img: CGImage) -> (UnsafeMutablePointer<UInt8>, Int, Int) {
    let w = img.width, h = img.height
    let buf = UnsafeMutablePointer<UInt8>.allocate(capacity: w * h * 4)
    let ctx = CGContext(data: buf, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                        space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
    return (buf, w, h) // CGBitmapContext のメモリは上の行から並ぶ
}

func near(_ p: UnsafeMutablePointer<UInt8>, _ i: Int, _ c: (Int, Int, Int), _ tol: Int) -> Bool {
    return abs(Int(p[i]) - c.0) <= tol && abs(Int(p[i + 1]) - c.1) <= tol && abs(Int(p[i + 2]) - c.2) <= tol
}

let args = CommandLine.arguments
guard args.count >= 2 else { fail("usage: imgtool compose|segments|runs|info ...") }
switch args[1] {
case "compose": compose(args[2])
case "info": let i = loadImage(args[2]); print("\(i.width) \(i.height)")
case "segments":
    let img = loadImage(args[2]); let (p, w, _) = pixels(img)
    let x0 = Int(args[3])!, y0 = Int(args[4])!, ww = Int(args[5])!, hh = Int(args[6])!
    let c = rgb(args[7]); let tol = Int(args[8])!
    var inRun = false, start = 0; var top = Int.max, bottom = 0
    for x in x0..<(x0 + ww) {
        var hit = false
        for y in y0..<(y0 + hh) where near(p, (y * w + x) * 4, c, tol) { hit = true; top = min(top, y); bottom = max(bottom, y) }
        if hit && !inRun { inRun = true; start = x }
        if !hit && inRun { inRun = false; print("seg \(start) \(x - 1)") }
    }
    if inRun { print("seg \(start) \(x0 + ww - 1)") }
    print("ink_top \(top) ink_bottom \(bottom)")
case "runs":
    let img = loadImage(args[2]); let (p, w, h) = pixels(img)
    let axis = args[3], pos = Int(args[4])!, c = rgb(args[5]), tol = Int(args[6])!
    let n = axis == "x" ? w : h
    var inRun = false, start = 0
    for t in 0..<n {
        let i = axis == "x" ? (pos * w + t) * 4 : (t * w + pos) * 4
        let hit = near(p, i, c, tol)
        if hit && !inRun { inRun = true; start = t }
        if !hit && inRun { inRun = false; print("run \(start) \(t - 1)") }
    }
    if inRun { print("run \(start) \(n - 1)") }
case "pixel":
    let img = loadImage(args[2]); let (p, w, _) = pixels(img)
    let x = Int(args[3])!, y = Int(args[4])!
    guard x >= 0, y >= 0, x < w, y < img.height else { fail("範囲外: \(x),\(y)（画像は \(w)x\(img.height)）") }
    let i = (y * w + x) * 4
    print(String(format: "#%02x%02x%02x", p[i], p[i + 1], p[i + 2]))
default: fail("unknown command")
}
