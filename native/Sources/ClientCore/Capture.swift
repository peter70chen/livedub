import AVFoundation
import CoreAudio
import ScreenCaptureKit

public enum CaptureTarget: String, CaseIterable {
    case browsers, safari, chrome, system

    /// Safari's sound comes from com.apple.WebKit.GPU, which the system starts and which is not
    /// a child of Safari; looking for child processes would miss it (REVIEW-OPUS H4).
    public var bundleIDs: [String] {
        let safari = ["com.apple.Safari", "com.apple.WebKit.GPU", "com.apple.SafariTechnologyPreview"]
        let chrome = ["com.google.Chrome", "com.google.Chrome.helper"]
        switch self {
        case .safari: return safari
        case .chrome: return chrome
        case .browsers: return safari + chrome + ["com.microsoft.edgemac", "com.microsoft.edgemac.helper",
            "org.mozilla.firefox", "com.brave.Browser", "com.brave.Browser.helper",
            "company.thebrowser.Browser", "company.thebrowser.browser.helper"]
        case .system: return []
        }
    }
}

public protocol AudioSource: AnyObject {
    /// Interleaved stereo at `sampleRate` goes to every ring until `stop`.
    func start(into rings: [StereoRing]) throws -> Double
    func stop()
    /// True while the chosen app is really playing something; nil when unknown.
    var targetIsPlaying: Bool? { get }
}

public struct AudioProcess {
    public let object: AudioObjectID, pid: pid_t, bundleID: String, isPlaying: Bool

    public static func all() -> [AudioProcess] {
        AudioObjectID.system.list(kAudioHardwarePropertyProcessObjectList).map {
            AudioProcess(object: $0, pid: $0.value(kAudioProcessPropertyPID, pid_t(0)) ?? 0,
                         bundleID: $0.string(kAudioProcessPropertyBundleID) ?? "",
                         isPlaying: ($0.value(kAudioProcessPropertyIsRunningOutput, UInt32(0)) ?? 0) != 0)
        }
    }
}

/// Core Audio process tap in a private aggregate device that contains only the tap: no output
/// device in it means a Bluetooth headset cannot drive the capture clock (H7).
public final class ProcessTap: AudioSource {
    static let prefix = (Bundle.main.bundleIdentifier ?? "org.livedub.LiveDub") + ".tap."

    private let target: CaptureTarget, extraPIDs: [pid_t], mute: Bool
    private var tap = AudioObjectID(0), aggregate = AudioObjectID(0), io: AudioDeviceIOProcID?
    private var watch: PropertyWatch?
    private var included: Set<AudioObjectID> = []
    private var rings: [StereoRing] = []
    private var rate = 48000.0
    public var onFailure: (Error) -> Void = { _ in }

    /// `mute` lets the app replay the original itself, quieter, while a translation speaks (B7).
    public init(_ target: CaptureTarget, mute: Bool, extraPIDs: [pid_t] = []) {
        self.target = target; self.mute = mute; self.extraPIDs = extraPIDs
    }

    private func wanted() -> [AudioProcess] {
        let ids = Set(target.bundleIDs), me = getpid()
        return AudioProcess.all().filter { $0.pid != me && (ids.contains($0.bundleID) || extraPIDs.contains($0.pid)) }
    }

    public var targetIsPlaying: Bool? {
        target == .system ? AudioProcess.all().contains { $0.isPlaying && $0.pid != getpid() } : wanted().contains { $0.isPlaying }
    }

    public func start(into rings: [StereoRing]) throws -> Double {
        self.rings = rings
        try build()
        if target != .system {   // browsers replace their audio process at will
            watch = PropertyWatch([(.system, kAudioHardwarePropertyProcessObjectList)], debounce: 0.2) { [weak self] in
                guard let self, Set(wanted().map(\.object)) != included else { return }
                teardown()
                let before = rate
                do {
                    try build()
                    if rate != before { throw AudioError(status: 0, what: "取樣率改變") }
                } catch { onFailure(error) }
            }
        }
        return rate
    }

    private func description() throws -> CATapDescription {
        let d: CATapDescription
        if target == .system {
            var pid = getpid(), me = AudioObjectID(0), n: UInt32 = 4
            var a = AudioObjectID.address(kAudioHardwarePropertyTranslatePIDToProcessObject)
            _ = AudioObjectGetPropertyData(.system, &a, UInt32(MemoryLayout<pid_t>.size), &pid, &n, &me)
            // Without this exclusion the app would hear, and translate, its own voice.
            guard me != 0 else { throw AudioError(status: 0, what: "無法排除本 App 的聲音") }
            d = CATapDescription(stereoGlobalTapButExcludeProcesses: [me])
        } else {
            let processes = wanted()
            included = Set(processes.map(\.object))
            d = CATapDescription(stereoMixdownOfProcesses: processes.map(\.object))
            if #available(macOS 26.0, *), extraPIDs.isEmpty {
                d.bundleIDs = target.bundleIDs          // also covers a browser opened later
                d.isProcessRestoreEnabled = true
            }
        }
        d.name = "LiveDub"
        d.isPrivate = true
        d.muteBehavior = mute ? .mutedWhenTapped : .unmuted
        return d
    }

    private func build() throws {
        do {
            try check(AudioHardwareCreateProcessTap(description(), &tap), "建立音訊擷取失敗")
            guard let uid = tap.string(kAudioTapPropertyUID),
                  let format = tap.value(kAudioTapPropertyFormat, AudioStreamBasicDescription()) else {
                throw AudioError(status: 0, what: "讀取擷取格式失敗")
            }
            rate = format.mSampleRate
            let interleaved = format.mFormatFlags & kAudioFormatFlagIsNonInterleaved == 0
            let channels = Int(format.mChannelsPerFrame)
            let spec: [String: Any] = [
                kAudioAggregateDeviceNameKey: "LiveDub Tap",
                kAudioAggregateDeviceUIDKey: Self.prefix + UUID().uuidString,
                kAudioAggregateDeviceIsPrivateKey: 1,
                kAudioAggregateDeviceTapAutoStartKey: 0,
                kAudioAggregateDeviceTapListKey: [[kAudioSubTapUIDKey: uid, kAudioSubTapDriftCompensationKey: 1]],
            ]
            try check(AudioHardwareCreateAggregateDevice(spec as CFDictionary, &aggregate), "建立擷取裝置失敗")
            let rings = rings
            try check(AudioDeviceCreateIOProcIDWithBlock(&io, aggregate, nil) { _, input, _, _, _ in
                let list = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: input))
                guard let first = list.first, let a = first.mData?.assumingMemoryBound(to: Float.self) else { return }
                if interleaved {
                    let n = Int(first.mDataByteSize) / 4 / channels, right = channels > 1 ? 1 : 0
                    for r in rings { r.write(n) { (a[$0 * channels], a[$0 * channels + right]) } }
                } else {
                    let n = Int(first.mDataByteSize) / 4
                    let b = list.count > 1 ? list[1].mData?.assumingMemoryBound(to: Float.self) ?? a : a
                    for r in rings { r.write(n) { (a[$0], b[$0]) } }
                }
            }, "建立擷取回呼失敗")
            try check(AudioDeviceStart(aggregate, io), "開始擷取失敗")
        } catch {
            teardown()
            throw error
        }
    }

    private func teardown() {
        if let io { AudioDeviceStop(aggregate, io); AudioDeviceDestroyIOProcID(aggregate, io) }
        if aggregate != 0 { AudioHardwareDestroyAggregateDevice(aggregate) }
        if tap != 0 { AudioHardwareDestroyProcessTap(tap) }
        io = nil
        aggregate = 0
        tap = 0
    }

    public func stop() {
        watch?.cancel()
        watch = nil
        teardown()
    }
    deinit { stop() }
}

/// ScreenCaptureKit: diagnostics and captions only. It needs full screen-recording permission
/// and cannot mute the source, so it never feeds voice mode (H12).
public final class ScreenAudio: NSObject, AudioSource, SCStreamOutput {
    private var stream: SCStream?
    private var rings: [StereoRing] = []
    public let targetIsPlaying: Bool? = nil
    public var onFailure: (Error) -> Void = { _ in }

    public func start(into rings: [StereoRing]) throws -> Double {
        self.rings = rings
        Task { @MainActor in
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
                guard let display = content.displays.first else { throw AudioError(status: 0, what: "找不到螢幕") }
                let cfg = SCStreamConfiguration()
                cfg.capturesAudio = true
                cfg.excludesCurrentProcessAudio = true
                cfg.sampleRate = 48000
                cfg.channelCount = 2
                cfg.width = 2
                cfg.height = 2
                cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)
                let s = SCStream(filter: SCContentFilter(display: display, excludingApplications: [], exceptingWindows: []),
                                 configuration: cfg, delegate: nil)
                try s.addStreamOutput(self, type: .audio, sampleHandlerQueue: DispatchQueue(label: "sck", qos: .userInteractive))
                try await s.startCapture()
                stream = s
            } catch { onFailure(error) }
        }
        return 48000
    }

    public func stream(_: SCStream, didOutputSampleBuffer b: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio, b.isValid else { return }
        try? b.withAudioBufferList { list, _ in
            guard let l = list.first?.mData?.assumingMemoryBound(to: Float.self) else { return }
            let r = list.count > 1 ? list[1].mData?.assumingMemoryBound(to: Float.self) ?? l : l
            for ring in rings { ring.write(b.numSamples) { (l[$0], r[$0]) } }
        }
    }

    public func stop() {
        stream?.stopCapture { _ in }
        stream = nil
    }
}

/// Plays a file into the pipeline in real time, for tests and the probe. No sound is made.
public final class FixtureSource: AudioSource {
    private let samples: [Float], rate: Double
    private var timer: DispatchSourceTimer?, begun: UInt64?
    public let targetIsPlaying: Bool? = true
    public let duration: Double

    public init(url: URL, trailingSilence: Double = 3) throws {
        let f = try AVAudioFile(forReading: url)
        let b = AVAudioPCMBuffer(pcmFormat: f.processingFormat, frameCapacity: AVAudioFrameCount(f.length))!
        try f.read(into: b)
        rate = f.processingFormat.sampleRate
        samples = Array(UnsafeBufferPointer(start: b.floatChannelData![0], count: Int(b.frameLength)))
            + [Float](repeating: 0, count: Int(trailingSilence * rate))
        duration = Double(samples.count) / rate
    }

    public func start(into rings: [StereoRing]) throws -> Double {
        // Started again, it goes on where real time has got to, as a video would.
        let begun = self.begun ?? DispatchTime.now().uptimeNanoseconds
        self.begun = begun
        var sent = Int(Double(DispatchTime.now().uptimeNanoseconds - begun) / 1e9 * rate)
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "fixture", qos: .userInteractive))
        t.schedule(deadline: .now(), repeating: .milliseconds(10), leeway: .milliseconds(1))
        t.setEventHandler { [samples, rate] in
            let due = Int(Double(DispatchTime.now().uptimeNanoseconds - begun) / 1e9 * rate)
            let n = max(0, due - sent), base = sent
            for r in rings { r.write(n) { let v = base + $0 < samples.count ? samples[base + $0] : 0; return (v, v) } }
            sent += n
        }
        t.resume()
        timer = t
        return rate
    }
    public func stop() { timer?.cancel(); timer = nil }
}
