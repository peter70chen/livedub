import AVFoundation
import Wire

/// Capture ring -> 16 kHz mono 20 ms frames, limited by the server's credit window.
public final class Uplink {
    private let ring: StereoRing, queue = DispatchQueue(label: "uplink", qos: .userInitiated)
    private let converter: AVAudioConverter, input: AVAudioFormat, output: AVAudioFormat
    private let send: (Frame) -> Void
    private var timer: DispatchSourceTimer?
    private var pcm: [Float] = []
    private var backlog: [Frame] = []
    private var epoch: UInt32 = 1, seq: UInt32 = 0, credit = 0
    private var inFlight: [UInt32] = []          // counted, not a seq limit: dropped frames must not use up credit
    private var peak: Float = 0
    /// Host time at which sample 0 of this epoch was captured.
    public private(set) var origin: TimeInterval = 0
    public private(set) var droppedFrames = 0
    public var onLevel: (_ peak: Float) -> Void = { _ in }

    public static var now: TimeInterval { Double(DispatchTime.now().uptimeNanoseconds) / 1e9 }

    public init(ring: StereoRing, rate: Double, epoch: UInt32, credit: Int, send: @escaping (Frame) -> Void) {
        self.ring = ring; self.epoch = epoch; self.send = send
        self.credit = credit
        input = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: 1, interleaved: false)!
        output = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16000, channels: 1, interleaved: false)!
        converter = AVAudioConverter(from: input, to: output)!
        converter.sampleRateConverterQuality = AVAudioQuality.high.rawValue
        converter.primeMethod = .none
    }

    public func start() {
        origin = Self.now
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now(), repeating: .milliseconds(10), leeway: .milliseconds(2))
        var ticks = 0
        t.setEventHandler { [weak self] in
            guard let self else { return }
            pump()
            ticks += 1
            if ticks % 10 == 0 { onLevel(peak); peak = 0 }
        }
        t.resume()
        timer = t
    }

    public func stop() { queue.sync { timer?.cancel(); timer = nil } }

    public func acknowledge(through: Int, credit: Int) {
        queue.async { [self] in
            self.credit = credit
            inFlight.removeAll { Int($0) <= through }
            flush()
        }
    }

    private func pump() {
        let n = ring.count
        if n > 0, let b = AVAudioPCMBuffer(pcmFormat: input, frameCapacity: AVAudioFrameCount(n)) {
            let p = b.floatChannelData![0]
            var top: Float = 0
            b.frameLength = AVAudioFrameCount(ring.read(n) { i, l, r in
                p[i] = (l + r) / 2
                top = max(top, abs(p[i]))
            })
            peak = max(peak, top)
            var fed = false
            let room = AVAudioFrameCount(Double(n) * 16000 / input.sampleRate) + 64
            let out = AVAudioPCMBuffer(pcmFormat: output, frameCapacity: room)!
            converter.convert(to: out, error: nil) { _, status in
                status.pointee = fed ? .noDataNow : .haveData
                defer { fed = true }
                return fed ? nil : b
            }
            pcm.append(contentsOf: UnsafeBufferPointer(start: out.floatChannelData![0], count: Int(out.frameLength)))
        }
        // A tap delivers nothing while the page is silent. The server needs that silence to close
        // the sentence, and it keeps the epoch clock equal to real time.
        let due = Int((Self.now - origin - 0.06) * 16000) - Int(seq) * Proto.upSamples
        if pcm.count < due { pcm.append(contentsOf: repeatElement(0, count: due - pcm.count)) }
        while pcm.count >= Proto.upSamples {
            var data = Data(capacity: Proto.upSamples * 2)
            for v in pcm[..<Proto.upSamples] {
                let s = Int16(max(-1, min(1, v)) * 32767).littleEndian
                Swift.withUnsafeBytes(of: s) { data.append(contentsOf: $0) }
            }
            pcm.removeFirst(Proto.upSamples)
            backlog.append(Frame(direction: .up, epoch: epoch, segment: 0, seq: seq, ptsMicros: UInt64(seq) * 20000, pcm: data))
            seq += 1
        }
        flush()
    }

    private func flush() {
        while inFlight.count < credit, let f = backlog.first {
            send(f)
            inFlight.append(f.seq)
            backlog.removeFirst()
        }
        if backlog.count > 25 {              // 500 ms: old sound is worthless; the server sees the gap in seq
            droppedFrames += backlog.count - 25
            backlog.removeFirst(backlog.count - 25)
        }
    }
}
