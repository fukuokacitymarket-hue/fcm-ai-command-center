// On-device OCR with Apple's Vision framework (no network, no cost).
// Usage: fcmacc-ocr <image-or-pdf> ...   -> one JSON object per file on stdout
// {"file": "...", "lines": ["...", ...], "error": null}
// Compiled on first use by src/fcmacc/receipts.py into data/bin/fcmacc-ocr.
import Foundation
import Vision
import ImageIO
import CoreGraphics
import PDFKit

func cgImages(_ url: URL) -> [CGImage] {
    if url.pathExtension.lowercased() == "pdf", let doc = PDFDocument(url: url) {
        var out: [CGImage] = []
        for i in 0..<min(doc.pageCount, 10) {
            guard let page = doc.page(at: i) else { continue }
            let box = page.bounds(for: .mediaBox)
            let scale: CGFloat = 2.5
            let w = Int(box.width * scale), h = Int(box.height * scale)
            guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                                      space: CGColorSpaceCreateDeviceRGB(),
                                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { continue }
            ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
            ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
            ctx.scaleBy(x: scale, y: scale)
            page.draw(with: .mediaBox, to: ctx)
            if let img = ctx.makeImage() { out.append(img) }
        }
        return out
    }
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let img = CGImageSourceCreateImageAtIndex(src, 0, [kCGImageSourceShouldAllowFloat: false] as CFDictionary)
    else { return [] }
    return [img]
}

func recognize(_ img: CGImage) throws -> [String] {
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages = ["ja-JP", "en-US"]
    req.usesLanguageCorrection = true
    try VNImageRequestHandler(cgImage: img, orientation: .up, options: [:]).perform([req])
    let obs = (req.results ?? []).sorted { a, b in
        // top-to-bottom, then left-to-right (Vision's origin is bottom-left)
        abs(a.boundingBox.midY - b.boundingBox.midY) > 0.01 ? a.boundingBox.midY > b.boundingBox.midY
                                                           : a.boundingBox.minX < b.boundingBox.minX
    }
    return obs.compactMap { $0.topCandidates(1).first?.string }
}

for path in CommandLine.arguments.dropFirst() {
    var result: [String: Any] = ["file": path]
    do {
        let imgs = cgImages(URL(fileURLWithPath: path))
        if imgs.isEmpty { throw NSError(domain: "ocr", code: 1, userInfo: [NSLocalizedDescriptionKey: "cannot read image"]) }
        result["lines"] = try imgs.flatMap { try recognize($0) }
        result["error"] = NSNull()
    } catch {
        result["lines"] = []
        result["error"] = error.localizedDescription
    }
    let data = try! JSONSerialization.data(withJSONObject: result, options: [])
    print(String(data: data, encoding: .utf8)!)
}
