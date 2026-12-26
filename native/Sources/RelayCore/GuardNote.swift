/// The line in the menu that says why voice is off. The worker reports a reason, or null, per voice.
public func guardNote(_ stats: [String: Any]) -> String? {
    guard let voices = stats["voice_guard"] as? [String: Any] else { return nil }
    let light = voices["kokoro"] as? String, natural = voices["qwen"] as? String
    guard let why = light ?? natural else { return nil }
    let cause = switch why {
    case "qwen_busy": "Qwen 生成中"
    case "paging": "系統正在大量讀取磁碟"
    case "second_vm": "第二台虛擬機執行中"
    default: "記憶體吃緊"
    }
    return cause + (light == nil ? "，自然語音暫停（美佳可用）" : "，口譯暫停（只給字幕）")
}
