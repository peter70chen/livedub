import ClientCore
import SwiftUI

struct SettingsView: View {
    @ObservedObject var session: SessionController
    @ObservedObject var prefs: Preferences
    @ObservedObject var overlay: Overlay
    @ObservedObject var theater: Theater
    @ObservedObject var clipboard: InviteClipboard
    var accept: (InviteCode) -> String? = { _ in nil }
    @State var advanced = false
    @State private var code = ""
    @State private var codeError: String?
    @State private var pin = ""
    @State private var devices = OutputDevice.all()

    var body: some View {
        Form {
            if let found = clipboard.found { Section { invitation(found) } }
            Section {
                status
                theaterDetails
            }
            if case .pairing(let message) = session.state {
                if case .remote = session.settings.target { Section("輸入邀請碼") { inviting(message) } }
                else { Section("第一次使用：配對") { pairing(message) } }
            }
            Section("影片語言") {
                HStack(spacing: 10) { big("en", "English", "英文"); big("ja", "日本語", "日文") }
                Picker("其他語言", selection: other) {
                    if other.wrappedValue.isEmpty { Text("選擇…").tag("") }
                    ForEach(Preferences.languages.filter { !quick.contains($0.code) }, id: \.code) { Text($0.name).tag($0.code) }
                }
            }
            Section("輸出") {
                Picker("模式", selection: $prefs.voiceOn) {
                    Text("只看字幕").tag(false)
                    Text("字幕＋耳機中文口譯").tag(true)
                }.pickerStyle(.segmented)
                if prefs.voiceOn {
                    Picker("口譯聲音", selection: $prefs.engine) {
                        ForEach(Voice.main, id: \.self) { Text($0.label).tag($0) }
                        Divider()
                        ForEach(Voice.others, id: \.self) { Text($0.label).tag($0) }
                    }
                }
            }
            Section("字幕外觀") {
                positionButton
                LabeledContent("字級 \(Int(prefs.fontSize))") { Slider(value: whole($prefs.fontSize, 2), in: 16...72) }
                Picker("字幕顏色", selection: $prefs.subtitleColor) {
                    Text("白色").tag(SubtitleColor.white)
                    Text("黃色").tag(SubtitleColor.yellow)
                }.pickerStyle(.segmented)
                LabeledContent("底色濃度") { Slider(value: $prefs.backdrop, in: 0...1) }
            }
            Section {
                DisclosureGroup(isExpanded: $advanced) { details } label: {
                    HStack { Text("進階設定").fontWeight(.medium); Spacer() }
                        .contentShape(Rectangle())
                        .onTapGesture { withAnimation { advanced.toggle() } }
                }
            }
        }
        .formStyle(.grouped)
        .fixedSize(horizontal: false, vertical: !advanced)       // folded: exactly as tall as its content
        .frame(width: 480, height: advanced ? 760 : nil)
        .environment(\.locale, Locale(identifier: "zh-Hant-TW"))
    }

    private func invitation(_ found: InviteCode) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text("偵測到邀請碼").font(.headline)
                Text([found.code, found.host].compactMap { $0 }.joined(separator: "・")).font(.callout.monospaced()).foregroundStyle(.secondary)
                if let codeError { Text(codeError).font(.callout).foregroundStyle(.red) }
            }
            Spacer()
            Button("忽略") { clipboard.done() }
            Button("一鍵連線") { codeError = accept(found) }.buttonStyle(.borderedProminent)
        }
    }

    @ViewBuilder private func inviting(_ message: String?) -> some View {
        HStack {
            TextField("邀請碼", text: $code, prompt: Text("LD-XXXX-XXXX")).onSubmit(redeem)
            Button("連線", action: redeem).disabled(InviteCode.find(in: code) == nil)
        }
        if let text = codeError ?? message { Text(text).foregroundStyle(.red) }
    }

    private func redeem() {
        guard let found = InviteCode.find(in: code) else { return }
        codeError = accept(found)
        if codeError == nil { code = "" }
    }

    /// Only when there is something to say or to ask: the window has to fit a small screen.
    @ViewBuilder private var theaterDetails: some View {
        if theater.askURL {
            TextField("YouTube 網址", text: $theater.url, prompt: Text("https://youtu.be/…")).onSubmit { theater.open() }
        }
        if let m = theater.message { Text(m).font(.callout).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true) }
    }

    /// The colour is drawn by hand for the same reason as in `big`.
    private var positionButton: some View {
        let on = overlay.adjusting, shape = RoundedRectangle(cornerRadius: 8)
        return Button { overlay.adjust(!on) } label: {
            Label { Text(on ? "完成調整位置" : "調整字幕位置").foregroundStyle(on ? Color.white : .primary) } icon: {
                Image(systemName: on ? "checkmark" : "arrow.up.and.down.and.arrow.left.and.right").foregroundStyle(on ? Color.white : .accentColor)
            }
                .font(.body.weight(.semibold))
                .frame(maxWidth: .infinity, minHeight: 34)
                .background(Color.accentColor.opacity(on ? 1 : 0.16), in: shape)
                .overlay(shape.strokeBorder(Color.accentColor.opacity(on ? 0 : 0.7)))
                .contentShape(shape)
        }
        .buttonStyle(.plain)
        .help("在畫面上直接拖曳字幕")
    }

    // MARK: everything that is rarely touched

    @ViewBuilder private var details: some View {
        if prefs.voiceOn {
            heading("口譯播放")
            Picker("播放到", selection: $prefs.output) {
                Text("系統目前的輸出").tag("")
                ForEach(devices) { Text($0.isSpeaker ? "\($0.name)（喇叭）" : $0.name).tag($0.id) }
            }.onAppear { devices = OutputDevice.all() }
            LabeledContent("口譯音量") { Slider(value: $prefs.voiceVolume, in: 0...1) }
            LabeledContent("原音音量") { Slider(value: $prefs.originalVolume, in: 0...1) }
            LabeledContent("口譯時原音降低 \(prefs.duck <= -60 ? "到靜音" : "\(Int(-prefs.duck)) dB")") { Slider(value: whole($prefs.duck, 1), in: -60...0) }
        }
        heading("聲音來源")
        Picker("擷取", selection: $prefs.capture) {
            Text("所有瀏覽器").tag(CaptureTarget.browsers)
            Text("只有 Safari").tag(CaptureTarget.safari)
            Text("只有 Chrome").tag(CaptureTarget.chrome)
            Text("整台電腦（包含通知音效）").tag(CaptureTarget.system)
        }
        Toggle("改用螢幕錄製方式擷取（診斷用，只提供字幕）", isOn: $prefs.screenCapture).disabled(prefs.voiceOn)
        Text("「收音」一直沒有動靜時，請看系統設定 → 隱私權與安全性 → 螢幕與系統音訊錄製").font(.callout).foregroundStyle(.secondary)
        heading("連線")
        Toggle("手動指定伺服器", isOn: $prefs.manual)
        if prefs.manual {
            TextField("IP 或 https:// 網址", text: $prefs.manualHost, prompt: Text("192.168.1.10"))
            if !RemoteEndpoint.isURL(prefs.manualHost) { TextField("埠", text: $prefs.manualPort) }
            else if RemoteEndpoint(prefs.manualHost) == nil { Text("網址必須是 https:// 或 wss://").font(.callout).foregroundStyle(.red) }
        } else {
            Text("先找家中網路，找不到就改走 Tailscale").font(.callout).foregroundStyle(.secondary)
        }
        heading("快速鍵")
        Picker("組合", selection: $prefs.hotkeyStyle) {
            ForEach(HotKeys.styles.indices, id: \.self) { i in
                Text("\(HotKeys.styles[i].name)T 開始／暫停，\(HotKeys.styles[i].name)S 切換口譯").tag(i)
            }
        }
    }

    private func heading(_ s: String) -> some View {
        Text(s).font(.callout.weight(.semibold)).foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, alignment: .leading).padding(.top, 6)
    }

    @ViewBuilder private var status: some View {
        HStack(alignment: .firstTextBaseline) {
            Circle().fill(statusColor).frame(width: 10, height: 10)
            VStack(alignment: .leading, spacing: 3) {
                Text(session.statusText).font(.headline)
                if !session.route.isEmpty, session.state == .running || session.state == .warming {
                    Text([session.routeText, session.rtt.map { "延遲 \(Int($0 * 1000)) 毫秒" }, session.timing.isEmpty ? nil : session.timing]
                        .compactMap { $0 }.joined(separator: "・")).font(.callout).foregroundStyle(.secondary)
                }
                ForEach([session.notice, session.voiceNote].compactMap { $0 }, id: \.self) {
                    Text($0).font(.callout).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer()
            Button("YouTube 劇院模式（0 秒預讀）") { theater.open() }
                .controlSize(.large).disabled(theater.busy)
                .help("用瀏覽器開啟目前分頁的 YouTube 影片。先翻譯好再播放，字幕和口譯與畫面同步。直播請按「開始」")
            Button(session.isOn ? "暫停" : "開始") { session.settings = prefs.session; session.toggle() }
                .controlSize(.large).buttonStyle(.borderedProminent)
        }
        if session.state == .running { ProgressView(value: Double(min(1, session.level))) { Text("收音").font(.caption) } }
    }

    private var statusColor: Color {
        switch session.state {
        case .running: .green
        case .failed: .red
        case .stopped, .paused: .gray
        default: .orange
        }
    }

    @ViewBuilder private func pairing(_ message: String?) -> some View {
        Text("在 MacBook Pro 螢幕上方的選單列按「譯」→「新增裝置（顯示配對碼）」，把 8 位數字輸入這裡。每台電腦只需要做一次。")
            .fixedSize(horizontal: false, vertical: true)
        HStack {
            SecureField("8 位數配對碼", text: $pin).onSubmit(pair)
            Button("配對", action: pair).disabled(digits.count != 8)
        }
        if let message { Text(message).foregroundStyle(.red) }
    }

    private var digits: String { pin.filter(\.isASCII).filter(\.isNumber) }
    private func pair() {
        guard digits.count == 8 else { return }
        session.settings = prefs.session
        session.start(pin: digits)
        pin = ""
    }

    /// Steps without the row of tick marks that `Slider(step:)` draws.
    private func whole(_ v: Binding<Double>, _ step: Double) -> Binding<Double> {
        Binding(get: { v.wrappedValue }, set: { v.wrappedValue = ($0 / step).rounded() * step })
    }

    private let quick = ["en", "ja"]
    private var other: Binding<String> {
        Binding(get: { quick.contains(prefs.source) ? "" : prefs.source }, set: { if !$0.isEmpty { prefs.source = $0 } })
    }

    /// Drawn by hand: a tinted system button loses its colour, and so the selection, in an inactive window.
    private func big(_ code: String, _ title: String, _ sub: String) -> some View {
        let on = prefs.source == code, shape = RoundedRectangle(cornerRadius: 8)
        return Button { prefs.source = code } label: {
            VStack(spacing: 2) {
                Label(title, systemImage: on ? "checkmark.circle.fill" : "circle").font(.title3.weight(.semibold))
                Text(sub).font(.caption)
            }
            .frame(maxWidth: .infinity, minHeight: 48)
            .foregroundStyle(on ? Color.white : .primary)
            .background(on ? Color.accentColor : Color.primary.opacity(0.06), in: shape)
            .contentShape(shape)
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(title) \(sub)")
        .accessibilityAddTraits(on ? .isSelected : [])
    }
}

extension SessionController {
    var statusText: String {
        switch state {
        case .stopped: "尚未開始"
        case .connecting(let s): s
        case .pairing: "需要配對"
        case .warming: "準備中…"
        case .running: "翻譯中"
        case .paused: "已暫停"
        case .busy(let why, _): "忙碌（\(why)），稍後自動重試"
        case .failed(let s): s
        }
    }
    var routeText: String {
        switch route {
        case "lan": "已連線・家中網路"
        case "tailscale": "已連線・Tailscale"
        case "remote": "已連線・遠端 \(host)"
        default: "已連線・本機"
        }
    }
}
