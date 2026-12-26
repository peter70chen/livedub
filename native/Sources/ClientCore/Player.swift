import AVFoundation
import CoreAudio
import Synchronization
import Wire

public protocol VoiceOutput: AnyObject {
    func begin(_ segment: UInt32, sourceEnd: TimeInterval)
    func append(_ segment: UInt32, _ pcm: Data)
    func end(_ segment: UInt32)
    func cancel(_ segment: UInt32)
    func stop()
    var onProgress: (UInt32, Int) -> Void { get set }
    var onStarted: (UInt32, _ rate: Double, _ lag: TimeInterval) -> Void { get set }
    var onDropped: (UInt32) -> Void { get set }
    var onFinished: (UInt32, _ samples: Int) -> Void { get set }
    /// Nothing is being spoken and nothing is waiting to be.
    var isIdle: Bool { get }
    var onLost: (String) -> Void { get set }
}

public enum Ducking {
    public static let attack = 0.080, release = 0.400
    public static func gain(decibels: Double) -> Float { decibels <= -60 ? 0 : Float(pow(10, decibels / 20)) }
    /// One-pole step that covers 95 % of the change in `seconds`.
    public static func step(_ seconds: Double, rate: Double) -> Float { Float(1 - exp(-3 / (seconds * rate))) }
}

/// Plays the translation, and the ducked original, on the chosen device. Both come out of this
/// one process, which the tap excludes, so nothing is ever translated twice (H7).
public final class Player: VoiceOutput {
    public var onProgress: (UInt32, Int) -> Void = { _, _ in }
    public var onStarted: (UInt32, Double, TimeInterval) -> Void = { _, _, _ in }
    public var onDropped: (UInt32) -> Void = { _ in }
    public var onFinished: (UInt32, Int) -> Void = { _, _ in }
    public var isIdle: Bool { queue.isEmpty }
    public var onLost: (String) -> Void = { _ in }
    public var onWarning: (String?) -> Void = { _ in }

    private let engine = AVAudioEngine(), node = AVAudioPlayerNode(), pitch = AVAudioUnitTimePitch()
    private let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Proto.voiceRate, channels: 1, interleaved: false)!
    private let device: OutputDevice, followsDefault: Bool
    private var queue = VoiceQueue()
    private var outstanding = 0, played = 0, generation = 0
    private var buffer: TimeInterval, maxBuffer: TimeInterval
    private var timer: Timer?, watch: PropertyWatch?
    private let duck = Atomic<Bool>(false), target = Atomic<UInt32>(Float(1).bitPattern), full = Atomic<UInt32>(Float(1).bitPattern)

    /// `original`: ring with the captured sound, when the tap has muted the browser.
    public init(deviceID: String?, original: StereoRing?, originalRate: Double, relayed: Bool) throws {
        followsDefault = deviceID == nil
        guard let d = deviceID == nil ? OutputDevice.systemDefault : OutputDevice.all().first(where: { $0.id == deviceID }) else {
            throw AudioError(status: 0, what: "找不到選擇的耳機")
        }
        device = d
        (buffer, maxBuffer) = VoiceQueue.buffer(relayed: relayed)
        var id = d.object
        guard let unit = engine.outputNode.audioUnit else { throw AudioError(status: 0, what: "無法開啟音訊輸出") }
        try check(AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &id, 4), "無法使用選擇的耳機")
        engine.attach(node)
        engine.attach(pitch)
        engine.connect(node, to: pitch, format: format)
        engine.connect(pitch, to: engine.mainMixerNode, format: format)
        if let original { attach(original, originalRate) }
        engine.prepare()
        try engine.start()
        node.play()

        timer = Timer.scheduledTimer(withTimeInterval: 0.02, repeats: true) { [weak self] _ in self?.advance() }
        var last = Date.distantPast
        progressGate = { let n = Date(); if n.timeIntervalSince(last) >= 0.5 { last = n; return true }; return false }
        watch = PropertyWatch([(d.object, kAudioDevicePropertyDeviceIsAlive), (d.object, kAudioDevicePropertyNominalSampleRate),
                               (d.object, kAudioDevicePropertyDataSource), (.system, kAudioHardwarePropertyDefaultOutputDevice)],
                              debounce: 0.3) { [weak self] in self?.deviceChanged() }
        NotificationCenter.default.addObserver(self, selector: #selector(reconfigured), name: .AVAudioEngineConfigurationChange, object: engine)
        warnIfHeadsetMode()
    }
    private var progressGate: () -> Bool = { true }

    private func attach(_ ring: StereoRing, _ rate: Double) {
        let f = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: 2, interleaved: false)!
        let attack = Ducking.step(Ducking.attack, rate: rate), release = Ducking.step(Ducking.release, rate: rate)
        let low = Int(rate * 0.020), high = Int(rate * 0.080)
        var gain = Float(1), primed = false
        let source = AVAudioSourceNode(format: f) { [unowned self] silence, _, frames, list in
            let b = UnsafeMutableAudioBufferListPointer(list), n = Int(frames)
            guard let l = b[0].mData?.assumingMemoryBound(to: Float.self), let r = b[1].mData?.assumingMemoryBound(to: Float.self) else { return noErr }
            let waiting = ring.count
            if waiting > high + n { ring.skip(waiting - low - n) }       // clocks drifted apart: catch up
            if !primed { primed = waiting >= low + n }
            let base = Float(bitPattern: full.load(ordering: .relaxed))
            let goal = duck.load(ordering: .relaxed) ? base * Float(bitPattern: target.load(ordering: .relaxed)) : base
            var got = 0
            if primed {
                got = ring.read(n) { i, x, y in
                    gain += (goal - gain) * (goal < gain ? attack : release)
                    l[i] = x * gain
                    r[i] = y * gain
                }
                if got < n { primed = false }
            }
            for i in got..<n { l[i] = 0; r[i] = 0 }
            silence.pointee = ObjCBool(got == 0)
            return noErr
        }
        engine.attach(source)
        engine.connect(source, to: engine.mainMixerNode, format: f)
    }

    public func setLevels(voice: Float, original: Float, duckDecibels: Double) {
        node.volume = voice
        full.store(original.bitPattern, ordering: .relaxed)
        target.store(Ducking.gain(decibels: duckDecibels).bitPattern, ordering: .relaxed)
    }

    // MARK: voice (main thread)

    public func begin(_ segment: UInt32, sourceEnd: TimeInterval) { queue.begin(segment, sourceEnd: sourceEnd) }
    public func end(_ segment: UInt32) { queue.end(segment); advance() }
    public func cancel(_ segment: UInt32) { queue.cancel(segment) }
    public func append(_ segment: UInt32, _ pcm: Data) {
        if let d = queue.append(segment, pcm) { schedule(d) }
        advance()
    }

    private func advance() {
        if let c = queue.current {
            if let faster = queue.catchUpRate, pitch.rate < Float(faster) { pitch.rate = Float(faster) }
            if outstanding == 0, c.ended {
                onProgress(c.segment, c.samples)
                queue.finishCurrent()
                duck.store(false, ordering: .relaxed)
                onFinished(c.segment, played)
            } else if outstanding == 0, c.samples > 0, !starved {
                starved = true
                buffer = min(maxBuffer, buffer + 0.08)       // arrived too late once: allow more next time
            } else if progressGate() { onProgress(c.segment, played) }
        }
        while true {
            let now = Uplink.now
            switch queue.step(now: now, buffer: buffer) {
            case .none: return
            case .dropped(let s): onDropped(s)
            case .start(let s, let rate):
                let item = queue.current!
                played = 0
                starved = false
                pitch.rate = Float(rate)
                duck.store(true, ordering: .relaxed)
                onStarted(s, rate, now - item.sourceEnd)
                item.pcm.forEach(schedule)
            }
        }
    }
    private var starved = false

    private func schedule(_ d: Data) {
        let n = d.count / 2, b = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n))!
        b.frameLength = AVAudioFrameCount(n)
        d.withUnsafeBytes { raw in
            for i in 0..<n { b.floatChannelData![0][i] = Float(Int16(littleEndian: raw.loadUnaligned(fromByteOffset: i * 2, as: Int16.self))) / 32768 }
        }
        outstanding += 1
        starved = false
        let g = generation
        node.scheduleBuffer(b, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            DispatchQueue.main.async {
                guard let self, g == self.generation else { return }
                self.outstanding -= 1
                self.played += n
            }
        }
    }

    // MARK: device changes

    @objc private func reconfigured() { DispatchQueue.main.async { [weak self] in self?.deviceChanged() } }

    /// Never moves to other speakers by itself: headphones out means sound off.
    private func deviceChanged() {
        let gone = !device.isAlive || OutputDevice(object: device.object) == nil
        let becameSpeaker = !device.isSpeaker && (OutputDevice(object: device.object)?.isSpeaker ?? true)
        let movedToSpeaker = followsDefault && OutputDevice.systemDefault.map { $0.id != device.id && $0.isSpeaker && !device.isSpeaker } ?? true
        if gone || becameSpeaker || movedToSpeaker { return lost("耳機已中斷，口譯已停止，字幕繼續") }
        if followsDefault, OutputDevice.systemDefault?.id != device.id || !engine.isRunning { return lost("restart") }
        if !engine.isRunning { return lost("restart") }
        warnIfHeadsetMode()
    }

    private func lost(_ why: String) { stop(); onLost(why) }

    private func warnIfHeadsetMode() {
        onWarning(device.sampleRate > 0 && device.sampleRate <= 24000 ? "另一個 App 正在使用耳機麥克風，音質會變差" : nil)
    }

    public func stop() {
        generation += 1
        timer?.invalidate()
        timer = nil
        watch?.cancel()
        NotificationCenter.default.removeObserver(self)
        node.stop()
        engine.stop()
        queue.reset()
    }
    deinit { timer?.invalidate(); engine.stop() }
}

/// Same rules, no sound. Lets the probe measure on machines where nobody expects noise.
public final class SilentPlayer: VoiceOutput {
    public var onProgress: (UInt32, Int) -> Void = { _, _ in }
    public var onStarted: (UInt32, Double, TimeInterval) -> Void = { _, _, _ in }
    public var onDropped: (UInt32) -> Void = { _ in }
    public var onFinished: (UInt32, Int) -> Void = { _, _ in }
    public var isIdle: Bool { queue.isEmpty }
    public var onLost: (String) -> Void = { _ in }
    public private(set) var underruns = 0
    /// Samples that arrived, per sentence.
    public private(set) var received: [UInt32: Int] = [:]
    private var queue = VoiceQueue(), timer: Timer?, clock = 0.0, last = Uplink.now, rate = 1.0, dry = false, reported = 0.0
    public init() {
        timer = Timer.scheduledTimer(withTimeInterval: 0.02, repeats: true) { [weak self] _ in self?.advance() }
    }
    public func begin(_ s: UInt32, sourceEnd: TimeInterval) { queue.begin(s, sourceEnd: sourceEnd) }
    public func append(_ s: UInt32, _ pcm: Data) {
        received[s, default: 0] += pcm.count / 2
        _ = queue.append(s, pcm)
        advance()                                          // as the real player does
    }
    public func end(_ s: UInt32) { queue.end(s) }
    public func cancel(_ s: UInt32) { queue.cancel(s) }
    public func stop() { timer?.invalidate(); timer = nil }

    private func advance() {
        let now = Uplink.now, dt = now - last
        last = now
        if let c = queue.current {
            if let faster = queue.catchUpRate { rate = max(rate, faster) }
            let have = Double(c.samples) / 24000
            clock = min(have, clock + dt * rate)
            if clock >= have, !c.ended { if !dry { underruns += 1 }; dry = true } else { dry = false }
            if now - reported >= 0.5 { reported = now; onProgress(c.segment, Int(clock * 24000)) }
            if clock >= have, c.ended { onProgress(c.segment, c.samples); queue.finishCurrent(); onFinished(c.segment, c.samples) }
        }
        while true {
            switch queue.step(now: now, buffer: VoiceQueue.buffer(relayed: false).first) {
            case .none: return
            case .dropped(let s): onDropped(s)
            case .start(let s, let r):
                (clock, rate) = (0, r)
                onStarted(s, r, now - queue.current!.sourceEnd)
            }
        }
    }
}
