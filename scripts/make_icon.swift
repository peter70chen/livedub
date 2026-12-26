// usage: swift make_icon.swift <AppIcon.icns>
import AppKit
let dir = FileManager.default.temporaryDirectory.appending(path: "AppIcon-\(getpid()).iconset")
try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
for (pt, scale) in [16, 32, 128, 256, 512].flatMap({ [($0, 1), ($0, 2)] }) {
    let px = CGFloat(pt * scale)
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(px), pixelsHigh: Int(px), bitsPerSample: 8, samplesPerPixel: 4,
                               hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let box = NSRect(x: px * 0.1, y: px * 0.1, width: px * 0.8, height: px * 0.8)
    NSGradient(starting: NSColor(red: 0.10, green: 0.16, blue: 0.30, alpha: 1), ending: NSColor(red: 0.16, green: 0.36, blue: 0.62, alpha: 1))!
        .draw(in: NSBezierPath(roundedRect: box, xRadius: px * 0.18, yRadius: px * 0.18), angle: 90)
    let s = NSAttributedString(string: "譯", attributes: [.font: NSFont.systemFont(ofSize: px * 0.42, weight: .bold), .foregroundColor: NSColor.white])
    s.draw(at: NSPoint(x: (px - s.size().width) / 2, y: px * 0.33))
    NSColor(red: 1, green: 0.78, blue: 0.25, alpha: 1).setFill()
    NSBezierPath(roundedRect: NSRect(x: px * 0.24, y: px * 0.2, width: px * 0.52, height: px * 0.07), xRadius: px * 0.035, yRadius: px * 0.035).fill()
    try rep.representation(using: .png, properties: [:])!.write(to: dir.appending(path: "icon_\(pt)x\(pt)\(scale == 2 ? "@2x" : "").png"))
}
let p = Process()
p.executableURL = URL(filePath: "/usr/bin/iconutil")
p.arguments = ["-c", "icns", dir.path, "-o", CommandLine.arguments[1]]
try p.run(); p.waitUntilExit()
try FileManager.default.removeItem(at: dir)
exit(p.terminationStatus)
