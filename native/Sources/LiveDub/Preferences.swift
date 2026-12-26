import AppKit
import ClientCore
import SwiftUI

enum SubtitleColor: String {
    case white, yellow

    var color: Color {
        self == .yellow ? Color(.sRGB, red: 1, green: 224 / 255, blue: 71 / 255) : .white
    }
}

extension Voice {
    /// One fixed speaker each; nothing ever switches between them by itself.
    var label: String {
        switch self {
        case .off: "關閉"
        case .taiwanFemale: "自然女聲（台灣口音）"
        case .taiwanMale: "自然男聲（台灣口音）"
        case .meijia: "美佳（系統語音，較機械、最省資源）"
        case .qwen: "Vivian（非台灣口音）"
        case .kokoro: "輕量女聲（非台灣口音）"
        }
    }
    static let main: [Voice] = [.taiwanFemale, .taiwanMale, .meijia], others: [Voice] = [.qwen, .kokoro]
}

/// Everything the user can change, stored in UserDefaults.
@MainActor
final class Preferences: ObservableObject {
    static let languages: [(code: String, name: String)] = [
        ("en", "English 英文"), ("ja", "日本語 日文"), ("ko", "한국어 韓文"), ("es", "Español 西班牙文"),
        ("fr", "Français 法文"), ("de", "Deutsch 德文"), ("it", "Italiano 義大利文"), ("pt", "Português 葡萄牙文"),
        ("ru", "Русский 俄文"), ("zh", "中文"), ("auto", "自動偵測"),
    ]
    private let d: UserDefaults

    @Published var source: String { didSet { d.set(source, forKey: "source") } }
    @Published var voiceOn: Bool { didSet { d.set(voiceOn, forKey: "voiceOn") } }
    @Published var engine: Voice { didSet { d.set(engine.rawValue, forKey: "voiceEngineV3") } }
    @Published var capture: CaptureTarget { didSet { d.set(capture.rawValue, forKey: "capture") } }
    @Published var screenCapture: Bool { didSet { d.set(screenCapture, forKey: "screenCapture") } }
    @Published var output: String { didSet { d.set(output, forKey: "output") } }             // "" = system default
    @Published var manual: Bool { didSet { d.set(manual, forKey: "manual") } }
    @Published var manualHost: String { didSet { d.set(manualHost, forKey: "manualHost") } }
    @Published var manualPort: String { didSet { d.set(manualPort, forKey: "manualPort") } }
    @Published var fontSize: Double { didSet { d.set(fontSize, forKey: "fontSize") } }
    @Published var subtitleColor: SubtitleColor { didSet { d.set(subtitleColor.rawValue, forKey: "subtitleColor") } }
    @Published var backdrop: Double { didSet { d.set(backdrop, forKey: "backdrop") } }
    @Published var voiceVolume: Double { didSet { d.set(voiceVolume, forKey: "voiceVolume") } }
    @Published var originalVolume: Double { didSet { d.set(originalVolume, forKey: "originalVolume") } }
    @Published var duck: Double { didSet { d.set(duck, forKey: "duck") } }                   // dB
    @Published var hotkeyStyle: Int { didSet { d.set(hotkeyStyle, forKey: "hotkeyStyle") } }

    init(defaultPort: UInt16, defaults: UserDefaults = .standard) {
        d = defaults
        subtitleColor = SubtitleColor(rawValue: defaults.string(forKey: "subtitleColor") ?? "") ?? .white
        d.register(defaults: ["source": "en", "voiceEngineV3": "taiwan_f", "capture": "browsers", "output": "", "manualHost": "",
                              "manualPort": String(defaultPort), "fontSize": 28.0, "backdrop": 0.6, "voiceVolume": 1.0,
                              "originalVolume": 1.0, "duck": -15.0, "hotkeyStyle": 0])
        source = d.string(forKey: "source")!
        voiceOn = d.bool(forKey: "voiceOn")
        engine = Voice(rawValue: d.string(forKey: "voiceEngineV3")!) ?? .taiwanFemale
        capture = CaptureTarget(rawValue: d.string(forKey: "capture")!) ?? .browsers
        screenCapture = d.bool(forKey: "screenCapture")
        output = d.string(forKey: "output")!
        manual = d.bool(forKey: "manual")
        manualHost = d.string(forKey: "manualHost")!
        manualPort = d.string(forKey: "manualPort")!
        fontSize = d.double(forKey: "fontSize")
        backdrop = d.double(forKey: "backdrop")
        voiceVolume = d.double(forKey: "voiceVolume")
        originalVolume = d.double(forKey: "originalVolume")
        duck = d.double(forKey: "duck")
        hotkeyStyle = d.integer(forKey: "hotkeyStyle")
    }

    var session: SessionSettings {
        var s = SessionSettings()
        s.source = source
        s.voice = voiceOn ? engine : .off
        s.capture = capture
        s.screenCapture = screenCapture
        s.outputDevice = output.isEmpty ? nil : output
        if manual, RemoteEndpoint.isURL(manualHost), let r = RemoteEndpoint(manualHost) { s.target = .remote(r) }
        else if manual, let port = UInt16(manualPort), !manualHost.isEmpty { s.target = .manual(host: manualHost, port: port) }
        return s
    }
}
