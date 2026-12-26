import AppKit
import ClientCore
import Combine
import SwiftUI

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var prefs: Preferences!, session: SessionController!, overlay: Overlay!
    private var theater: Theater!, publicServer: RemoteEndpoint?
    private let clipboard = InviteClipboard()
    private var item: NSStatusItem!, window: NSWindow?, keys = HotKeys(), bag: Set<AnyCancellable> = []

    func applicationDidFinishLaunching(_: Notification) {
        let info = Bundle.main.infoDictionary ?? [:]
        guard let hash = info["YTServerKeyHash"] as? String, hash.count == 64,
              let port = (info["YTServerPort"] as? String).flatMap(UInt16.init), let host = info["YTTailscaleHost"] as? String else {
            let a = NSAlert()
            a.messageText = "這份 App 沒有伺服器設定，請重新取得安裝檔"
            a.runModal()
            return NSApp.terminate(nil)
        }
        prefs = Preferences(defaultPort: port)
        publicServer = (info["YTPublicURL"] as? String).flatMap(RemoteEndpoint.init)
        let connector = Connector(server: .init(keyHash: hash, port: port, tailscaleHost: host),
                                  store: KeychainStore(), deviceName: Host.current().localizedName ?? "Mac")
        session = SessionController(connector: connector)
        theater = Theater(connector: connector, prefs: prefs)
        session.settings = prefs.session
        session.applyLevels = { [unowned self] p in
            p.setLevels(voice: Float(prefs.voiceVolume), original: Float(prefs.originalVolume), duckDecibels: prefs.duck)
        }
        overlay = Overlay(session: session, prefs: prefs)
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.menu = NSMenu()
        item.menu?.delegate = self

        // objectWillChange fires before the value lands, hence the hop to the next turn.
        prefs.objectWillChange.receive(on: DispatchQueue.main).sink { [unowned self] in prefsChanged() }.store(in: &bag)
        session.$state.receive(on: DispatchQueue.main).sink { [unowned self] s in stateChanged(s) }.store(in: &bag)
        prefsChanged()
        if UserDefaults.standard.bool(forKey: "showOverlay") { overlay.adjust(true) }   // open … --args -showOverlay YES
        NSApp.mainMenu = mainMenu()
        openSettings()
    }

    /// A friend copies the code from a message and opens the app: nothing left to type.
    func applicationDidBecomeActive(_: Notification) {
        if session != nil, !session.isOn { clipboard.look() }
    }

    private func accept(_ invite: InviteCode) -> String? {
        guard let server = invite.host.flatMap(RemoteEndpoint.init) ?? publicServer ?? currentRemote else {
            return "這組邀請碼沒有伺服器網址，請向屋主索取完整的「LD-XXXX-XXXX@網址」"
        }
        clipboard.done()
        session.stop()
        (prefs.manual, prefs.manualHost) = (true, server.base)
        session.settings = prefs.session
        session.start(pin: invite.code)
        return nil
    }
    private var currentRemote: RemoteEndpoint? { if case .remote(let r) = prefs.session.target { r } else { nil } }

    func applicationShouldHandleReopen(_: NSApplication, hasVisibleWindows _: Bool) -> Bool { openSettings(); return false }
    func applicationWillTerminate(_: Notification) { session?.stop() }

    private var style = -1
    private func prefsChanged() {
        session.apply(prefs.session)
        session.refreshLevels()
        if style != prefs.hotkeyStyle {
            style = prefs.hotkeyStyle
            if !keys.register(style: style, toggle: { [unowned self] in MainActor.assumeIsolated { toggle() } },
                              mode: { [unowned self] in MainActor.assumeIsolated { prefs.voiceOn.toggle() } }) {
                NSSound.beep()                             // taken by another app: choose another set in settings
            }
        }
    }

    private func stateChanged(_ s: SessionController.State) {
        let symbol: String
        switch s {
        case .running: symbol = "captions.bubble.fill"
        case .failed, .pairing: symbol = "exclamationmark.bubble"
        default: symbol = "captions.bubble"
        }
        item.button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: "LiveDub：\(session.statusText)")
        session.isOn ? overlay.show() : overlay.hide()
        // Headphones were pulled: the controller fell back to captions; keep the setting in step.
        if session.settings.voice == .off, prefs.voiceOn, s == .running || s == .warming { prefs.voiceOn = false }
        if case .pairing = s { openSettings() }
    }

    @objc func toggle() {
        session.settings = prefs.session
        session.toggle()
    }

    // MARK: menu — everything needed during playback is here, because opening the window leaves full screen

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let k = HotKeys.styles[min(prefs.hotkeyStyle, HotKeys.styles.count - 1)].name
        func add(_ title: String, _ on: Bool = false, _ action: @escaping () -> Void) {
            let i = ActionItem(title, action)
            i.state = on ? .on : .off
            menu.addItem(i)
        }
        for s in [session.statusText, session.notice, session.voiceNote].compactMap({ $0 }) {
            let i = menu.addItem(withTitle: s, action: nil, keyEquivalent: "")
            i.isEnabled = false
        }
        menu.addItem(.separator())
        add("\(session.isOn ? "暫停" : "開始")　\(k)T") { [unowned self] in toggle() }
        menu.addItem(.separator())
        add("English 英文", prefs.source == "en") { [unowned self] in prefs.source = "en" }
        add("日本語 日文", prefs.source == "ja") { [unowned self] in prefs.source = "ja" }
        let more = NSMenu(), parent = menu.addItem(withTitle: "其他語言", action: nil, keyEquivalent: "")
        for l in Preferences.languages where l.code != "en" && l.code != "ja" {
            let i = ActionItem(l.name) { [unowned self] in prefs.source = l.code }
            i.state = prefs.source == l.code ? .on : .off
            more.addItem(i)
        }
        parent.submenu = more
        parent.state = ["en", "ja"].contains(prefs.source) ? .off : .mixed
        menu.addItem(.separator())
        add("只看字幕", !prefs.voiceOn) { [unowned self] in prefs.voiceOn = false }
        add("字幕＋耳機中文口譯　\(k)S", prefs.voiceOn) { [unowned self] in prefs.voiceOn = true }
        menu.addItem(.separator())
        add("YouTube 劇院模式（0 秒預讀）") { [unowned self] in
            theater.open()
            if theater.askURL { openSettings() }
        }
        menu.addItem(.separator())
        add("字幕放大") { [unowned self] in prefs.fontSize = min(72, prefs.fontSize + 4) }
        add("字幕縮小") { [unowned self] in prefs.fontSize = max(16, prefs.fontSize - 4) }
        add(overlay.adjusting ? "完成調整位置" : "調整字幕位置") { [unowned self] in overlay.adjust(!overlay.adjusting) }
        menu.addItem(.separator())
        add("設定…") { [unowned self] in openSettings() }
        add("結束") { NSApp.terminate(nil) }
    }

    /// A regular app needs one: without it Cmd-Q, Cmd-W and pasting the pairing code do nothing.
    func mainMenu() -> NSMenu {
        let bar = NSMenu()
        func sub(_ title: String) -> NSMenu {
            let m = NSMenu(title: title)
            bar.addItem(withTitle: title, action: nil, keyEquivalent: "").submenu = m
            return m
        }
        let a = sub("LiveDub")
        a.addItem(withTitle: "關於 LiveDub", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        a.addItem(.separator())
        a.addItem(withTitle: "設定…", action: #selector(openSettings), keyEquivalent: ",").target = self
        a.addItem(.separator())
        a.addItem(withTitle: "隱藏 LiveDub", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        a.addItem(withTitle: "結束 LiveDub", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let e = sub("編輯")
        e.addItem(withTitle: "剪下", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        e.addItem(withTitle: "拷貝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        e.addItem(withTitle: "貼上", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        e.addItem(withTitle: "全選", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        let w = sub("視窗")
        w.addItem(withTitle: "縮到最小", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        w.addItem(withTitle: "關閉視窗", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.windowsMenu = w
        return bar
    }

    @objc func openSettings() {
        if window == nil {
            let w = NSWindow(contentViewController: NSHostingController(rootView: SettingsView(
                session: session, prefs: prefs, overlay: overlay, theater: theater, clipboard: clipboard,
                accept: { [unowned self] in accept($0) })))
            w.title = "LiveDub"
            w.styleMask = [.titled, .closable, .miniaturizable]
            w.isReleasedWhenClosed = false
            w.center()
            window = w
        }
        if window?.isMiniaturized == true { window?.deminiaturize(nil) }
        NSApp.activate()
        window?.makeKeyAndOrderFront(nil)
    }
}

final class ActionItem: NSMenuItem {
    private let run: () -> Void
    init(_ title: String, _ run: @escaping () -> Void) {
        self.run = run
        super.init(title: title, action: #selector(fire), keyEquivalent: "")
        target = self
    }
    @available(*, unavailable) required init(coder _: NSCoder) { fatalError() }
    @objc private func fire() { run() }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)       // in the Dock and in Cmd-Tab; the menu bar icon stays as well
let delegate = MainActor.assumeIsolated { AppDelegate() }
app.delegate = delegate
app.run()
