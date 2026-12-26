import AppKit
import ClientCore
import SwiftUI

/// Can never take keyboard focus: space and arrow keys keep controlling the video.
final class CaptionPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    static func make(_ frame: NSRect, passThrough: Bool) -> CaptionPanel {
        let p = CaptionPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        p.isFloatingPanel = true                 // first: this resets `level`
        p.level = .statusBar                     // second
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        p.hidesOnDeactivate = false
        p.isReleasedWhenClosed = false
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = false
        p.ignoresMouseEvents = passThrough
        p.isExcludedFromWindowsMenu = true
        precondition(p.level == .statusBar)
        return p
    }
}

struct CaptionsView: View {
    @ObservedObject var session: SessionController
    @ObservedObject var prefs: Preferences
    /// While the position is being changed the lines stand still, so the box and its bar do not jump about.
    var frozen: [CaptionLine]?
    /// The captions on screen, in the coordinates of this view (origin at the top left).
    var boxChanged: (CGRect) -> Void = { _ in }

    static let sample = [CaptionLine(id: 0, text: "字幕會顯示在這裡", partial: false, shownAt: Date())]
    private var lines: [CaptionLine] { frozen ?? session.captions.lines }

    var body: some View {
        VStack(spacing: 0) {
            Spacer(minLength: 0)
            VStack(spacing: prefs.fontSize * 0.2) {
                ForEach(lines) { line in
                    Text(line.text)
                        .font(.system(size: prefs.fontSize, weight: .semibold))
                        .foregroundStyle(prefs.subtitleColor.color.opacity(line.partial ? 0.65 : 1))
                        .shadow(color: .black, radius: 1)
                        .shadow(color: .black.opacity(0.9), radius: 2, y: 1)
                        .multilineTextAlignment(.center)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, prefs.fontSize * 0.5)
                        .padding(.vertical, prefs.fontSize * 0.18)
                        .background(.black.opacity(prefs.backdrop), in: RoundedRectangle(cornerRadius: prefs.fontSize * 0.25))
                }
            }
            .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { boxChanged($0) }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
        .animation(.easeOut(duration: 0.15), value: lines.map(\.id))
        .environment(\.locale, Locale(identifier: "zh-Hant-TW"))
    }
}

/// Where the drag bar goes: right against the caption box, never off the screen.
struct GripLayout: Equatable {
    static let bar = NSSize(width: 268, height: 36), gap: CGFloat = 10
    let bar: NSRect, box: NSRect                 // screen coordinates
    var frame: NSRect { bar.union(box) }

    init(box: NSRect, screen: NSRect) {
        self.box = box
        let size = Self.bar
        let above = box.maxY + Self.gap, below = box.minY - Self.gap - size.height
        let y = above + size.height <= screen.maxY ? above : below >= screen.minY ? below : screen.maxY - size.height
        let x = max(screen.minX, min(box.midX - size.width / 2, screen.maxX - size.width))
        bar = NSRect(origin: NSPoint(x: x, y: y), size: size)
    }
}

/// Covers the caption box and the bar beside it while the position is being changed. Either can be
/// dragged. At any other time the captions let every click through.
final class GripView: NSView {
    var began: () -> Void = {}, moved: (NSSize) -> Void = { _ in }, done: () -> Void = {}
    var layoutRects = (bar: NSRect.zero, box: NSRect.zero) { didSet { arrange() } }
    private(set) lazy var button = DoneButton(title: "完成", target: self, action: #selector(finish))
    private var start = NSPoint.zero

    override init(frame: NSRect) {
        super.init(frame: frame)
        addSubview(button)
    }
    @available(*, unavailable) required init?(coder _: NSCoder) { fatalError() }

    private func arrange() {
        let b = layoutRects.bar
        button.frame = NSRect(x: b.maxX - 64, y: b.minY + 6, width: 56, height: b.height - 12)
        needsDisplay = true
        window?.invalidateCursorRects(for: self)
    }
    @objc private func finish() { done() }

    override func acceptsFirstMouse(for _: NSEvent?) -> Bool { true }
    /// The empty corners beside the bar still belong to whatever is behind them.
    override func hitTest(_ p: NSPoint) -> NSView? {
        let q = superview.map { convert(p, from: $0) } ?? p
        guard layoutRects.bar.contains(q) || layoutRects.box.contains(q) else { return nil }
        return super.hitTest(p)
    }
    override func mouseDown(with e: NSEvent) {
        if e.clickCount == 2 { return done() }
        start = NSEvent.mouseLocation
        began()
        NSCursor.closedHand.set()
    }
    override func mouseDragged(with _: NSEvent) {
        let m = NSEvent.mouseLocation
        moved(NSSize(width: m.x - start.x, height: m.y - start.y))
    }
    override func mouseUp(with _: NSEvent) { NSCursor.openHand.set() }
    override func resetCursorRects() {
        addCursorRect(layoutRects.box, cursor: .openHand)
        addCursorRect(layoutRects.bar, cursor: .openHand)
        addCursorRect(button.frame, cursor: .pointingHand)
    }

    override func draw(_: NSRect) {
        let (bar, box) = layoutRects
        let edge = NSBezierPath(roundedRect: box.insetBy(dx: 1, dy: 1), xRadius: 8, yRadius: 8)
        NSColor.controlAccentColor.withAlphaComponent(0.12).setFill()      // not clear: a clear pixel gets no clicks
        edge.fill()
        NSColor.controlAccentColor.setStroke()
        edge.lineWidth = 2
        edge.setLineDash([6, 4], count: 2, phase: 0)
        edge.stroke()

        NSColor.controlAccentColor.setFill()
        NSBezierPath(roundedRect: bar, xRadius: 10, yRadius: 10).fill()
        let text = NSMutableAttributedString()
        if let icon = NSImage(systemSymbolName: "arrow.up.and.down.and.arrow.left.and.right", accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: 13, weight: .semibold).applying(.init(paletteColors: [.white]))) {
            let a = NSTextAttachment()
            a.image = icon
            a.bounds = NSRect(x: 0, y: -2.5, width: icon.size.width, height: icon.size.height)
            text.append(NSAttributedString(attachment: a))
        }
        text.append(NSAttributedString(string: "  按住這裡或字幕拖曳", attributes: [
            .font: NSFont.systemFont(ofSize: 13, weight: .semibold), .foregroundColor: NSColor.white]))
        text.draw(at: NSPoint(x: bar.minX + 12, y: bar.midY - text.size().height / 2))
    }
}

/// Drawn by hand: a system button in a panel that is never key looks disabled.
final class DoneButton: NSButton {
    override func acceptsFirstMouse(for _: NSEvent?) -> Bool { true }
    override func draw(_: NSRect) {
        NSColor.white.withAlphaComponent(isHighlighted ? 0.75 : 1).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6).fill()
        let s = NSAttributedString(string: title, attributes: [
            .font: NSFont.systemFont(ofSize: 13, weight: .bold), .foregroundColor: NSColor.controlAccentColor])
        let z = s.size()
        s.draw(at: NSPoint(x: (bounds.width - z.width) / 2, y: (bounds.height - z.height) / 2))
    }
}

@MainActor
final class Overlay: ObservableObject {
    private let session: SessionController, prefs: Preferences
    let panel: CaptionPanel, grip: CaptionPanel
    let gripView = GripView(frame: .zero)
    private let host: NSHostingView<CaptionsView>
    @Published private(set) var adjusting = false
    private var box = CGRect.zero, dragFrom = NSPoint.zero
    private let defaults: UserDefaults

    init(session: SessionController, prefs: Preferences, defaults: UserDefaults = .standard) {
        self.session = session
        self.prefs = prefs
        self.defaults = defaults
        panel = .make(NSRect(x: 0, y: 0, width: 900, height: 260), passThrough: true)
        grip = .make(NSRect(origin: .zero, size: GripLayout.bar), passThrough: false)
        host = NSHostingView(rootView: CaptionsView(session: session, prefs: prefs))
        host.sizingOptions = []                  // SwiftUI must not resize the window
        panel.contentView = host
        grip.contentView = gripView
        host.rootView = captions(nil)
        gripView.began = { [weak self] in self.map { $0.dragFrom = $0.panel.frame.origin } }
        gripView.moved = { [weak self] in self?.drag(by: $0) }
        gripView.done = { [weak self] in self?.adjust(false) }
        let place: (Notification) -> Void = { [weak self] _ in MainActor.assumeIsolated { self?.place() } }
        NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main, using: place)
        NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.activeSpaceDidChangeNotification, object: nil, queue: .main, using: place)
        place(Notification(name: .init("start")))
    }

    private func captions(_ frozen: [CaptionLine]?) -> CaptionsView {
        CaptionsView(session: session, prefs: prefs, frozen: frozen) { [weak self] r in
            MainActor.assumeIsolated {
                self?.box = r
                self?.placeGrip()
            }
        }
    }

    func show() { panel.orderFrontRegardless() }
    func hide() { if !adjusting { panel.orderOut(nil) } }

    func adjust(_ on: Bool) {
        adjusting = on
        let now = session.captions.lines
        host.rootView = captions(on ? (now.isEmpty ? CaptionsView.sample : now) : nil)
        if on {
            host.layoutSubtreeIfNeeded()
            place()
        } else {
            grip.orderOut(nil)
            if !session.isOn { panel.orderOut(nil) }
        }
    }

    // MARK: position, relative to the screen it was put on

    func drag(by d: NSSize) {
        let o = NSPoint(x: dragFrom.x + d.width, y: dragFrom.y + d.height)
        guard let screen = NSScreen.screens.first(where: { $0.frame.contains(NSEvent.mouseLocation) }) ?? panel.screen else { return }
        let f = screen.frame
        defaults.set(["screen": screen.uuid, "x": (o.x + panel.frame.width / 2 - f.minX) / f.width,
                      "y": (o.y - f.minY) / f.height], forKey: "overlay")
        place()
    }

    private func place() {
        let saved = defaults.dictionary(forKey: "overlay")
        guard let screen = NSScreen.screens.first(where: { $0.uuid == saved?["screen"] as? String }) ?? NSScreen.main ?? NSScreen.screens.first else { return }
        let f = screen.frame, size = NSSize(width: min(1200, f.width * 0.86), height: min(320, f.height * 0.4))
        let x = saved?["x"] as? Double ?? 0.5, y = saved?["y"] as? Double ?? 0.08
        var origin = NSPoint(x: f.minX + x * f.width - size.width / 2, y: f.minY + y * f.height)
        origin.x = max(f.minX - size.width / 3, min(origin.x, f.maxX - size.width * 2 / 3))
        origin.y = max(f.minY, min(origin.y, f.maxY - size.height))
        panel.setFrame(NSRect(origin: origin, size: size), display: true)
        if session.isOn || adjusting { panel.orderFrontRegardless() }
        placeGrip()
    }

    private func placeGrip() {
        guard adjusting, box.height > 1, let screen = panel.screen ?? NSScreen.main else { return }
        let p = panel.frame
        let onScreen = NSRect(x: p.minX + box.minX, y: p.maxY - box.maxY, width: box.width, height: box.height)
        let g = GripLayout(box: onScreen, screen: screen.frame), o = g.frame.origin
        grip.setFrame(g.frame, display: false)
        gripView.layoutRects = (g.bar.offsetBy(dx: -o.x, dy: -o.y), g.box.offsetBy(dx: -o.x, dy: -o.y))
        grip.orderFrontRegardless()
    }
}

extension NSScreen {
    /// Stable across reboots and re-plugging, unlike the order of `NSScreen.screens`.
    var uuid: String {
        let n = deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? CGDirectDisplayID ?? 0
        return CGDisplayCreateUUIDFromDisplayID(n).map { CFUUIDCreateString(nil, $0.takeRetainedValue()) as String } ?? "\(n)"
    }
}
