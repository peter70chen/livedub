import AppKit
import RelayCore

// YTTranslateServer.app. launchd starts it directly, so macOS attributes the Local Network
// permission to this bundle and not to Homebrew's Python (REVIEW-OPUS H1).
let args = CommandLine.arguments
guard let flag = args.firstIndex(of: "--root"), args.count > flag + 1 else {
    let a = NSAlert()
    a.messageText = "LiveDub 伺服器由系統自動在背景執行"
    a.informativeText = "請看螢幕上方選單列的「譯」圖示。若沒有看到，請執行 ~/yt-live-translate/ytt start。"
    a.runModal()
    exit(0)
}
signal(SIGPIPE, SIG_IGN)
let root = URL(filePath: args[flag + 1])

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    var server: Server!
    var item: NSStatusItem!

    func applicationDidFinishLaunching(_: Notification) {
        do {
            server = try Server(root: root)
            try server.start()
        } catch {
            log("start_failed", ["error": "\(error)"])
            exit(1)
        }
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "譯"
        item.button?.toolTip = "LiveDub 伺服器"
        item.menu = NSMenu()
        item.menu?.delegate = self
        let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        signal(SIGTERM, SIG_IGN)
        term.setEventHandler { [self] in server.stop(); exit(0) }
        term.resume()
        terminator = term
    }
    var terminator: DispatchSourceSignal?

    func menuNeedsUpdate(_ menu: NSMenu) {
        let h = server.queue.sync { server.health }
        let stats = h["stats"] as? [String: Any] ?? [:]
        let devices = server.queue.sync { server.devices.devices }
        menu.removeAllItems()
        func note(_ s: String) { menu.addItem(withTitle: s, action: nil, keyEquivalent: "").isEnabled = false }
        note(h["ok"] as? Bool == true ? "翻譯服務運作中" : "翻譯服務尚未就緒")
        note("使用中 \(stats["active"] as? Int ?? 0)／\(stats["limit"] as? Int ?? 3)")
        if let why = guardNote(stats) { note(why) }
        menu.addItem(.separator())
        menu.addItem(withTitle: "新增裝置（顯示配對碼）…", action: #selector(pair), keyEquivalent: "").target = self
        let sub = NSMenu()
        for d in devices {
            let i = sub.addItem(withTitle: "移除「\(d.name)」…", action: #selector(revoke(_:)), keyEquivalent: "")
            i.target = self
            i.representedObject = d.id
        }
        let list = menu.addItem(withTitle: "已配對裝置（\(devices.count)）", action: nil, keyEquivalent: "")
        if !devices.isEmpty { list.submenu = sub }
    }

    @objc func pair() {
        let pin = server.queue.sync { server.pins.issue() }
        let a = NSAlert()
        a.messageText = "配對碼　\(pin.prefix(4)) \(pin.suffix(4))"
        a.informativeText = "在要使用的 Mac 開啟「LiveDub」並輸入這組號碼。30 分鐘內有效，只需輸入一次。"
        a.addButton(withTitle: "完成")
        NSApp.activate()
        a.runModal()
    }

    @objc func revoke(_ sender: NSMenuItem) {
        let a = NSAlert()
        a.messageText = "要移除這台裝置嗎？"
        a.informativeText = "移除後會立刻中斷連線，再次使用需要重新輸入配對碼。"
        a.addButton(withTitle: "移除")
        a.addButton(withTitle: "取消")
        NSApp.activate()
        if a.runModal() == .alertFirstButtonReturn {
            _ = server.queue.sync { server.revoke(sender.representedObject as! String) }
        }
    }
}

let delegate = AppDelegate()
NSApplication.shared.setActivationPolicy(.accessory)
NSApplication.shared.delegate = delegate
NSApplication.shared.run()
