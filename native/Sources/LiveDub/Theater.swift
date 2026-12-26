import AppKit
import ClientCore

/// Address of the YouTube page in the browser the user was just in.
@MainActor
final class BrowserTab {
    static let scripts = ["com.google.Chrome": #"tell application id "com.google.Chrome" to get URL of active tab of front window"#,
                          "com.apple.Safari": #"tell application id "com.apple.Safari" to get URL of front document"#]
    private var recent = ["com.google.Chrome", "com.apple.Safari"], observer: NSObjectProtocol?

    init() {
        observer = NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) { [weak self] n in
            let id = (n.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication)?.bundleIdentifier
            MainActor.assumeIsolated {
                guard let self, let id, Self.scripts[id] != nil else { return }
                self.recent = [id] + self.recent.filter { $0 != id }
            }
        }
    }

    /// Asks only browsers that are running; macOS asks the user for permission the first time.
    func video() -> (id: String?, denied: Bool) {
        var denied = false
        for app in recent where !NSRunningApplication.runningApplications(withBundleIdentifier: app).isEmpty {
            var error: NSDictionary?
            let url = NSAppleScript(source: Self.scripts[app]!)?.executeAndReturnError(&error).stringValue
            if error?[NSAppleScript.errorNumber] as? Int == -1743 { denied = true }
            if let id = url.flatMap(YouTubeLink.videoID(in:)) { return (id, false) }
        }
        return (nil, denied)
    }
}

@MainActor
final class Theater: ObservableObject {
    @Published var message: String?
    @Published var busy = false
    @Published var askURL = false                          // no YouTube page found: let the user paste one
    @Published var url = ""
    private let tab = BrowserTab(), connector: Connector, prefs: Preferences

    init(connector: Connector, prefs: Preferences) { self.connector = connector; self.prefs = prefs }

    func open() {
        guard !busy else { return }
        var id = askURL ? YouTubeLink.videoID(in: url) : nil
        if id == nil {
            let found = tab.video()
            id = found.id
            if id == nil {
                message = askURL && !url.isEmpty ? "這不是 YouTube 影片網址"
                    : found.denied ? "沒有讀取瀏覽器網址的權限。可在系統設定 → 隱私權與安全性 → 自動化開啟，或直接貼上網址"
                    : "目前的瀏覽器分頁不是 YouTube 影片，請貼上網址"
                askURL = true
                return
            }
        }
        busy = true
        message = nil
        Task {
            defer { busy = false }
            do {
                let link = try await connector.theater(prefs.session.target, video: id!)
                NSWorkspace.shared.open(link)
                (askURL, url) = (false, "")
            } catch LinkError.refused(let code, _) {
                message = ["theater_unavailable": "伺服器尚未開啟劇院模式。請在伺服器執行 ytt gateway on",
                           "theater_no_url": "伺服器尚未設定劇院網址。請在伺服器執行 ytt tunnel，完成後再試一次",
                           "pairing_required": "請先按「開始」完成配對", "invalid_token": "請先按「開始」重新配對",
                           "invite_required": "請先輸入邀請碼", "invite_ended": "邀請碼已到期或由屋主停用"][code] ?? "伺服器拒絕：\(code)"
            } catch { message = "連不上伺服器，請稍後再試" }
        }
    }
}

/// Looks for an invite code when the app comes to the front. The text itself is neither kept nor sent.
@MainActor
final class InviteClipboard: ObservableObject {
    @Published private(set) var found: InviteCode?
    private var seen = -1

    func look(_ board: NSPasteboard = .general) {
        guard board.changeCount != seen else { return }    // reading may make macOS ask, so only once per copy
        seen = board.changeCount
        found = board.string(forType: .string).flatMap(InviteCode.find(in:))
    }

    func done() { found = nil }
}
