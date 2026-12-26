import AVFoundation

// A single local zh-TW voice for the lifetime of the process: the best Meijia on this Mac. Premium and
// Enhanced can be added in System Settings. Never ask macOS for a default language or voice, even for
// mixed script, emoji or English-only lines.
let candidates = ["premium", "enhanced", "compact"].map { "com.apple.voice.\($0).zh-TW.Meijia" }
guard let (identifier, voice) = candidates.lazy.compactMap({ id -> (String, AVSpeechSynthesisVoice)? in
    guard let v = AVSpeechSynthesisVoice(identifier: id), v.identifier == id, v.language == "zh-TW" else { return nil }
    return (id, v)
}).first else { exit(2) }
if CommandLine.arguments.contains("--which") { print(identifier); exit(0) }

let synth = AVSpeechSynthesizer()
let output = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24000, channels: 1, interleaved: false)!

func emit(_ samples: UnsafeBufferPointer<Float>) {
    var count = UInt32(samples.count * 4).littleEndian
    var frame = Data(bytes: &count, count: 4)
    frame.append(samples)
    do { try FileHandle.standardOutput.write(contentsOf: frame) } catch { exit(8) }     // the worker is gone
}

/// macOS delivers about 10 ms at a time. 80 ms pieces keep the start immediate without a message per buffer.
let piece = 1920

// stdin: one normalized UTF-8 line. stdout: frames of byte count (UInt32LE) + mono Float32LE, written
// while macOS is still producing the sentence. A frame of zero bytes ends it.
func render(_ text: String) {
    let utterance = AVSpeechUtterance(string: text)
    utterance.prefersAssistiveTechnologySettings = false
    utterance.voice = voice
    utterance.rate = 0.53
    guard utterance.voice?.identifier == identifier else { exit(3) }
    let finished = DispatchSemaphore(value: 0)
    var converter: AVAudioConverter?, total = 0, over = false, held: [Float] = []
    synth.write(utterance) { buffer in
        guard !over else { return }
        guard let audio = buffer as? AVAudioPCMBuffer else { exit(4) }
        let last = audio.frameLength == 0
        if !last && converter == nil { converter = AVAudioConverter(from: audio.format, to: output) }
        defer { if last { over = true; finished.signal() } }
        guard let converter else {
            if !last { exit(5) }
            return
        }
        var consumed = false
        let chunk = AVAudioPCMBuffer(pcmFormat: output, frameCapacity: 8192)!
        while true {
            let status = converter.convert(to: chunk, error: nil) { _, state in
                if last { state.pointee = .endOfStream; return nil }
                if consumed { state.pointee = .noDataNow; return nil }
                consumed = true
                state.pointee = .haveData
                return audio
            }
            if status == .error { exit(6) }
            total += Int(chunk.frameLength)
            if total > 3_000_000 { exit(7) }
            held.append(contentsOf: UnsafeBufferPointer(start: chunk.floatChannelData![0], count: Int(chunk.frameLength)))
            if status != .haveData { break }
        }
        if held.count >= piece || (last && !held.isEmpty) {
            held.withUnsafeBufferPointer(emit)
            held.removeAll(keepingCapacity: true)
        }
    }
    while finished.wait(timeout: .now()) != .success {
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.002))
    }
    emit(UnsafeBufferPointer(start: nil, count: 0))
}

while let line = readLine() {
    autoreleasepool { render(line) }
}
