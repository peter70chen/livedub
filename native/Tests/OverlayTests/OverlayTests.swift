import XCTest
import SwiftUI
import ClientCore
@testable import LiveDub

final class OverlayTests: XCTestCase {
    @MainActor
    func testLiveColorAndPersistence() throws {
        let suite = "test.overlay." + UUID().uuidString
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        defaults.set("qwen", forKey: "engine")
        defaults.set("meijia", forKey: "voiceEngineV2")       // chosen before the natural voices existed
        let prefs = Preferences(defaultPort: 1, defaults: defaults)
        XCTAssertEqual(prefs.engine, .taiwanFemale)
        XCTAssertEqual(prefs.subtitleColor, .white)
        let session = SessionController(connector: Connector(
            server: .init(keyHash: String(repeating: "0", count: 64), port: 1, tailscaleHost: "localhost"),
            store: KeychainStore(), deviceName: "test"))
        _ = NSApplication.shared
        let host = NSHostingView(rootView: CaptionsView(session: session, prefs: prefs, frozen: CaptionsView.sample))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 600, height: 150),
                              styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = host
        func blue() throws -> CGFloat {
            RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.1))
            host.layoutSubtreeIfNeeded()
            let image = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
            host.cacheDisplay(in: host.bounds, to: image)
            var colors = [CGFloat]()
            for y in stride(from: 0, to: image.pixelsHigh, by: 3) {
                for x in stride(from: 0, to: image.pixelsWide, by: 3) {
                    if let c = image.colorAt(x: x, y: y)?.usingColorSpace(.sRGB),
                       c.alphaComponent > 0.9 && c.redComponent > 0.95 {
                        colors.append(c.blueComponent)
                    }
                }
            }
            XCTAssertGreaterThan(colors.count, 10)
            return try XCTUnwrap(colors.sorted().dropFirst(colors.count / 2).first)
        }
        XCTAssertGreaterThan(try blue(), 0.9)
        prefs.subtitleColor = .yellow
        // Window backing color spaces can differ. Check the source in sRGB and
        // the change on the same rendered view without rebuilding its root.
        let color = try XCTUnwrap(NSColor(prefs.subtitleColor.color).usingColorSpace(.sRGB))
        XCTAssertEqual(color.blueComponent, 71.0 / 255, accuracy: 0.01)
        XCTAssertEqual(color.greenComponent, 224.0 / 255, accuracy: 0.01)
        XCTAssertLessThan(try blue(), 0.55)
        XCTAssertEqual(Preferences(defaultPort: 1, defaults: defaults).subtitleColor, .yellow)
        prefs.subtitleColor = .white
        XCTAssertGreaterThan(try blue(), 0.9)
    }

    // MARK: moving the captions

    @MainActor
    private func rig() -> (SessionController, Preferences, UserDefaults) {
        _ = NSApplication.shared
        let suite = "test.overlay." + UUID().uuidString, defaults = UserDefaults(suiteName: suite)!
        addTeardownBlock { defaults.removePersistentDomain(forName: suite) }
        let session = SessionController(connector: Connector(
            server: .init(keyHash: String(repeating: "0", count: 64), port: 1, tailscaleHost: "localhost"),
            store: KeychainStore(), deviceName: "test"))
        return (session, Preferences(defaultPort: 1, defaults: defaults), defaults)
    }

    @MainActor private func settle(_ s: Double = 0.25) { RunLoop.main.run(until: Date(timeIntervalSinceNow: s)) }

    /// Test evidence: YTT_SHOTS=<folder> keeps what was drawn.
    @MainActor private func shoot(_ v: NSView, _ name: String) throws {
        guard let dir = ProcessInfo.processInfo.environment["YTT_SHOTS"] else { return }
        let image = try XCTUnwrap(v.bitmapImageRepForCachingDisplay(in: v.bounds))
        v.cacheDisplay(in: v.bounds, to: image)
        try XCTUnwrap(image.representation(using: .png, properties: [:])).write(to: URL(filePath: dir).appending(path: name + ".png"))
    }

    func testBarHugsTheBoxAndStaysOnScreen() {
        let screen = NSRect(x: 0, y: 0, width: 1920, height: 1080)
        let low = GripLayout(box: NSRect(x: 700, y: 90, width: 500, height: 50), screen: screen)
        XCTAssertEqual(low.bar.minY - low.box.maxY, 10)
        XCTAssertEqual(low.bar.midX, low.box.midX)
        let top = GripLayout(box: NSRect(x: 700, y: 1020, width: 500, height: 50), screen: screen)
        XCTAssertEqual(top.box.minY - top.bar.maxY, 10)                    // no room above: directly below
        let corner = GripLayout(box: NSRect(x: -300, y: 90, width: 400, height: 50), screen: screen)
        XCTAssertEqual(corner.bar.minX, 0)                                 // the button can always be reached
        let huge = GripLayout(box: screen, screen: screen)
        XCTAssertTrue(screen.contains(huge.bar))
    }

    @MainActor
    func testDraggingMovesBoxAndBarTogether() throws {
        let (session, prefs, defaults) = rig()
        let overlay = Overlay(session: session, prefs: prefs, defaults: defaults), view = overlay.gripView
        XCTAssertFalse(overlay.grip.isVisible)
        overlay.adjust(true)
        settle()
        XCTAssertTrue(overlay.adjusting && overlay.grip.isVisible)
        XCTAssertTrue(overlay.panel.ignoresMouseEvents)
        XCTAssertFalse(overlay.grip.ignoresMouseEvents)
        let (bar, box) = view.layoutRects
        XCTAssertEqual(bar.minY - box.maxY, GripLayout.gap, accuracy: 0.5)
        XCTAssertEqual(overlay.grip.frame.minY + box.minY, overlay.panel.frame.minY, accuracy: 1)   // it is the caption box
        XCTAssertGreaterThan(box.width, 100)
        XCTAssertLessThan(overlay.grip.frame.height, 130)                  // no empty space in between
        try shoot(view, "grip")

        // Both parts can be grabbed, and so can the button; the corner beside the bar belongs to the video.
        prefs.fontSize = 72
        settle()
        let wide = view.layoutRects
        XCTAssertGreaterThan(wide.box.width, wide.bar.width)
        func hit(_ x: CGFloat, _ y: CGFloat) -> NSView? { view.hitTest(NSPoint(x: x, y: y)) }
        XCTAssertTrue(hit(wide.box.midX, wide.box.midY) === view)
        XCTAssertTrue(hit(wide.bar.minX + 20, wide.bar.midY) === view)
        XCTAssertTrue(hit(view.button.frame.midX, view.button.frame.midY) === view.button)
        XCTAssertNil(hit(wide.box.minX + 2, wide.bar.midY))
        XCTAssertTrue(view.acceptsFirstMouse(for: nil) && view.button.acceptsFirstMouse(for: nil))

        let panel = overlay.panel.frame.origin, grip = overlay.grip.frame.origin
        view.began()
        for step in 1...5 { view.moved(NSSize(width: -12 * step, height: 20 * step)) }
        settle()
        XCTAssertEqual(overlay.panel.frame.minX - panel.x, -60, accuracy: 1)
        XCTAssertEqual(overlay.panel.frame.minY - panel.y, 100, accuracy: 1)
        XCTAssertEqual(overlay.grip.frame.minX - grip.x, -60, accuracy: 1)
        XCTAssertEqual(overlay.grip.frame.minY - grip.y, 100, accuracy: 1)

        view.button.performClick(nil)
        XCTAssertFalse(overlay.adjusting || overlay.grip.isVisible || overlay.panel.isVisible)
        let again = Overlay(session: session, prefs: prefs, defaults: defaults)
        XCTAssertEqual(again.panel.frame.minY - panel.y, 100, accuracy: 1)                          // remembered
    }

    // MARK: settings window

    @MainActor
    func testSettingsFitWithoutScrollingAndUnfold() throws {
        let (session, prefs, defaults) = rig()
        let overlay = Overlay(session: session, prefs: prefs, defaults: defaults)
        let theater = Theater(connector: Connector(server: .init(keyHash: "", port: 1, tailscaleHost: ""), store: KeychainStore(), deviceName: "t"), prefs: prefs)
        func window(_ advanced: Bool) -> NSWindow {
            let w = NSWindow(contentViewController: NSHostingController(rootView:
                SettingsView(session: session, prefs: prefs, overlay: overlay, theater: theater, clipboard: InviteClipboard(), advanced: advanced)))
            w.appearance = NSAppearance(named: .darkAqua)
            w.orderFrontRegardless()
            settle(0.4)
            return w
        }
        func scrolls(_ v: NSView) -> Bool {
            if let s = v as? NSScrollView, let d = s.documentView, d.frame.height > s.contentSize.height + 1 { return true }
            return v.subviews.contains(where: scrolls)
        }
        XCTAssertFalse(SettingsView(session: session, prefs: prefs, overlay: overlay, theater: theater, clipboard: InviteClipboard()).advanced)
        for on in [false, true] {
            prefs.voiceOn = on
            let w = window(false), v = try XCTUnwrap(w.contentView)
            XCTAssertLessThan(v.frame.height, 700, "voice \(on)")
            XCTAssertGreaterThan(v.frame.height, 400)
            XCTAssertFalse(scrolls(v))
            try shoot(v, on ? "settings-voice" : "settings-captions")
            w.close()
        }
        overlay.adjust(true)
        let moving = window(false)
        try shoot(XCTUnwrap(moving.contentView), "settings-moving")
        moving.close()
        overlay.adjust(false)
        let open = window(true)
        try shoot(XCTUnwrap(open.contentView), "settings-advanced")
        open.close()
    }
}
