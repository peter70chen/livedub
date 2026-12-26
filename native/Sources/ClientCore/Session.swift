import Combine
import Foundation
import Wire

public enum Voice: String, CaseIterable {
    case off, taiwanFemale = "taiwan_f", taiwanMale = "taiwan_m", meijia, qwen, kokoro
    /// Runs a 3 GiB model on the GPU of the server; the others keep working when memory is short.
    public var isHeavy: Bool { self == .taiwanFemale || self == .taiwanMale || self == .qwen }
}

public struct SessionSettings: Equatable {
    public var source = "en", voice = Voice.off, capture = CaptureTarget.browsers, target = Target.automatic
    public var outputDevice: String?, screenCapture = false
    public init() {}
}

/// The only place that decides what state we are in. Main thread only.
@MainActor
public final class SessionController: ObservableObject {
    public enum State: Equatable {
        case stopped, connecting(String), pairing(message: String?), warming, running, paused
        case busy(String, until: Date), failed(String)
    }

    @Published public private(set) var state = State.stopped
    @Published public private(set) var captions = CaptionBook()
    @Published public private(set) var route = ""
    @Published public private(set) var host = ""
    @Published public private(set) var rtt: TimeInterval?
    @Published public private(set) var level: Float = 0
    @Published public private(set) var notice: String?
    @Published public private(set) var voiceNote: String?
    @Published public private(set) var timing = ""

    public var settings = SessionSettings()
    /// Injection points; the app uses the defaults.
    public var makeSource: (SessionSettings, _ mute: Bool) -> AudioSource = {
        $0.screenCapture && $0.voice == .off ? ScreenAudio() : ProcessTap($0.capture, mute: $1)
    }
    public var makePlayer: ((_ original: StereoRing?, _ rate: Double, _ relayed: Bool) throws -> VoiceOutput)?
    public var onEvent: (_ type: String, _ fields: [String: Any]) -> Void = { _, _ in }
    public var applyLevels: (Player) -> Void = { _ in }

    private var connector: Connector
    private var wanted = false, job: Task<Void, Never>?, link: Channel?
    private var sid = "", epoch: UInt32 = 0, serverPaused = false
    private var source: AudioSource?, uplink: Uplink?, player: VoiceOutput?
    private var housekeeping: Timer?, pin: String?
    private var activity: NSObjectProtocol?
    private var muted = false, draining = false
    private var forASR: StereoRing?, captureRate = 0.0
    private var requested = SessionSettings()            // what the current epoch was asked for

    public init(connector: Connector) {
        self.connector = connector
        self.connector.progress = { [weak self] s in Task { @MainActor in if case .connecting = self?.state { self?.state = .connecting(s) } } }
        housekeeping = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
    }

    public var isOn: Bool { wanted }

    // MARK: intents

    private static let unknownLanguage = "無法判斷語言，請手動選擇來源語言", catchingUp = "口譯追趕中"

    public func toggle() { wanted ? pause() : start() }

    public func start(pin: String? = nil) {
        self.pin = pin
        wanted = true
        notice = nil
        if let link, serverPaused, state == .paused { return resume(on: link) }
        guard job == nil else { return }
        job = Task { await run() }
    }

    /// Stops listening and speaking at once, before the server has even answered.
    public func pause() {
        wanted = false
        stopAudio()
        captions.reset()
        if let link, epoch > 0, !serverPaused {
            link.send(["type": "session.pause", "sid": sid, "epoch": Int(epoch)])
            state = .paused
        } else if link == nil {
            job?.cancel()
            job = nil
            state = .stopped
        }
    }

    public func stop() {
        wanted = false
        stopAudio()
        if let link { link.send(["type": "session.stop", "sid": sid, "epoch": Int(epoch)]); link.close() }
        job?.cancel()
        job = nil
        link = nil
        captions.reset()
        state = .stopped
    }

    /// Language, voice, headphones or capture source changed.
    public func apply(_ new: SessionSettings) {
        guard new != settings else { return }
        let reconnect = new.target != settings.target
        settings = new
        voiceNote = nil
        guard wanted else {
            if reconnect { stop() }
            return
        }
        if reconnect { stop(); start(); return }
        restartEpoch()
    }

    private func restartEpoch() {
        guard let link, epoch > 0 else { return }
        stopAudio()
        captions.reset()
        if !serverPaused { link.send(["type": "session.pause", "sid": sid, "epoch": Int(epoch)]) }
        state = .warming
    }

    private func resume(on link: Channel) {
        state = .warming
        link.send(configuration("session.resume", epoch: epoch + 1).merging(["sid": sid]) { a, _ in a })
    }

    private func configuration(_ type: String, epoch: UInt32) -> [String: Any] {
        requested = settings
        return ["type": type, "v": 1, "epoch": Int(epoch), "source": settings.source, "target": "zh-TW",
         "mode": settings.voice == .off ? "captions" : "voice", "voice": settings.voice.rawValue,
         "input": "pcm16le/16000/1", "output": "pcm16le/24000/1"]
    }

    // MARK: connection loop

    private func run() async {
        var delay = 1.0
        while wanted, !Task.isCancelled {
            state = .connecting("連線中…")
            do {
                let code = pin
                pin = nil
                var c = try await connector.connect(settings.target, pin: code)
                guard wanted, !Task.isCancelled else { c.link.close(); break }
                delay = 1
                notice = nil                               // whatever it said about connecting is over
                c.link.onRTT = { [weak self] t in Task { @MainActor in self?.rtt = t } }
                begin(on: c.link, route: c.route, host: c.host)
                let mine = c.link
                while let m = await c.iterator.next() { if link === mine { handle(m) } }
                stopAudio()
                link = nil
                rtt = nil
                if Task.isCancelled { return }
                if case .busy(_, let until) = state {
                    try? await Task.sleep(for: .seconds(max(0.5, until.timeIntervalSinceNow) + .random(in: 0...1)))
                    continue
                }
                if case .failed = state { wanted = false; break }
                if case .pairing = state { wanted = false; break }
                if wanted { notice = "連線中斷，重新連線中" }
            } catch let e as LinkError {
                switch e {
                case .refused(let code, let wait):
                    wanted = false
                    if case .remote = settings.target { state = .pairing(message: Self.inviteMessage(code, wait)); break }
                    state = .pairing(message: code == "pairing_required" ? nil
                        : code == "invalid_pin" ? "配對碼不正確或已過期，請在 MacBook Pro 重新產生"
                        : code == "rate_limited" ? "輸入錯誤太多次，請 \(Int((wait ?? 300) / 60) + 1) 分鐘後再試" : "這台裝置需要重新配對")
                case .wrongServer:
                    wanted = false
                    state = .failed("伺服器身分不符，已拒絕連線")
                case .localNetworkDenied:
                    wanted = false
                    state = .failed("沒有「區域網路」權限，Tailscale 也連不上。請到系統設定 → 隱私權與安全性 → 區域網路開啟")
                case .timeout, .closed, .unreachable:
                    onEvent("connect_failed", ["error": "\(e)"])
                    if case .remote(let r) = settings.target { notice = "連不上 \(r.name)" } else if case .manual = settings.target { notice = "連不上指定的主機" } else { notice = "找不到伺服器，請確認 MacBook Pro 已開機" }
                }
            } catch { notice = "\(error)" }
            guard wanted, !Task.isCancelled else { break }
            state = .connecting("\(Int(delay.rounded())) 秒後重試…")
            try? await Task.sleep(for: .seconds(delay + .random(in: 0...delay * 0.3)))
            delay = min(delay * 2, 30)
        }
        guard !Task.isCancelled else { return }
        job = nil
        link = nil
        switch state {
        case .connecting, .warming, .running, .paused: state = .stopped
        default: break
        }
    }

    func begin(on channel: Channel, route: String, host: String) {
        wanted = true
        (link, self.route, self.host) = (channel, route, host)
        (sid, epoch, serverPaused) = ("", 0, false)
        onEvent("connected", ["route": route])
        state = .warming
        channel.send(configuration("session.start", epoch: 1))
    }

    func handle(_ m: Link.Message) {
        switch m {
        case .voice(let f):
            if f.epoch == epoch, wanted { player?.append(f.segment, f.pcm) }
        case .json(let o):
            let type = o["type"] as? String ?? ""
            onEvent(type, o)
            if type == "error" { return failed(o) }
            if let s = o["sid"] as? String, sid.isEmpty { sid = s }
            guard let s = o["sid"] as? String, s == sid else { return }
            let e = UInt32(o["epoch"] as? Int ?? 0)
            if type == "session.warming" { epoch = e; serverPaused = false; return }
            guard e == epoch else { return }
            event(type, o)
        }
    }

    static func inviteMessage(_ code: String, _ wait: TimeInterval?) -> String? {
        switch code {
        case "invite_required": nil
        case "invalid_invite": "邀請碼不正確、已使用過或已過期，請向屋主索取新的"
        case "rate_limited": "輸入錯誤太多次，請 \(Int((wait ?? 60) / 60) + 1) 分鐘後再試"
        case "invite_ended", "revoked", "expired": "此邀請碼已到期或由屋主停用"
        default: "伺服器拒絕：\(code)"
        }
    }

    private static let busyReasons = ["memory": "伺服器記憶體吃緊", "guest_capacity": "翻譯主機目前滿載", "quota": "今天的使用時間已用完"]

    private func failed(_ o: [String: Any]) {
        if let code = o["code"] as? String, ["revoked", "expired"].contains(code), case .remote = settings.target {
            stopAudio()
            connector.forget(settings.target)
            state = .pairing(message: Self.inviteMessage(code, nil))
            link?.close()
            return
        }
        if o["code"] as? String == "busy" {
            let wait = (o["retry_after_ms"] as? Double ?? 3000) / 1000
            let why = Self.busyReasons[o["reason"] as? String ?? ""] ?? "使用中 \(o["active"] as? Int ?? 0)／\(o["limit"] as? Int ?? 0)"
            state = .busy(why, until: Date().addingTimeInterval(wait))
            if o["sid"] != nil {                           // resume refused: still connected and paused
                DispatchQueue.main.asyncAfter(deadline: .now() + wait) { [weak self] in
                    guard let self, wanted, let link, case .busy = state else { return }
                    resume(on: link)
                }
            }
        } else {
            state = .failed("伺服器拒絕：\(o["code"] as? String ?? "")")
            link?.close()
        }
    }

    private func event(_ type: String, _ o: [String: Any]) {
        let segment = UInt32(o["segment"] as? Int ?? 0), text = o["text"] as? String ?? ""
        let replaces = (o["replaces"] as? [Int] ?? []).map(UInt32.init)
        switch type {
        case "session.ready":
            guard wanted else { return pause() }
            guard requested == settings else { return restartEpoch() }   // changed while warming up
            startAudio(credit: o["credit_frames"] as? Int ?? 25, voice: o["mode"] as? String == "voice")
        case "session.paused":
            serverPaused = true
            if wanted, let link { resume(on: link) } else { state = .paused }
        case "session.closed":
            if o["reason"] as? String == "idle_timeout" { wanted = false; notice = "閒置太久，已結束。按開始可重新連線" }
            if o["reason"] as? String == "quota" { state = .failed("今天的使用時間已用完，明天會自動恢復") }
            if o["reason"] as? String == "model_unavailable" { state = .failed("伺服器的模型無法載入") }
        case "session.idle": notice = "目前沒有人說話，偵測到語音會自動繼續"
        case "session.active": notice = nil
        case "flow.ack": uplink?.acknowledge(through: o["through_seq"] as? Int ?? 0, credit: o["credit_frames"] as? Int ?? 0)
        case "caption.partial": captions.partial(segment, text, replaces: replaces)
        case "caption.final":
            captions.final(segment, text, replaces: replaces)
            if notice == Self.unknownLanguage { notice = nil }
            timing = "辨識 \(o["asr_ms"] as? Int ?? 0)・翻譯 \(o["mt_ms"] as? Int ?? 0) 毫秒"
        case "segment.rejected":
            captions.reject(replaces: replaces)
            if o["code"] as? String == "language_unknown" { notice = Self.unknownLanguage }
        case "tts.begin": player?.begin(segment, sourceEnd: (uplink?.origin ?? 0) + (o["end_us"] as? Double ?? 0) / 1e6)
        case "tts.end": player?.end(segment)
        case "tts.cancel": player?.cancel(segment)
        case "voice.unavailable":
            voiceNote = ["voice_capacity": "口譯名額已滿，先提供字幕", "engine_in_use": "另一種語音正在使用中，先提供字幕",
                         "memory": "MacBook Pro 記憶體不足以載入這個語音，先提供字幕",
                         "shared_load": "有其他裝置加入，為了不延遲字幕，口譯已改為字幕。可改用「美佳」",
                         "owner_active": "屋主使用中，暫時只提供字幕",
                         "overload": "伺服器負載過高，已改為字幕"][o["reason"] as? String ?? ""] ?? "口譯暫時無法使用，先提供字幕"
            draining = muted                               // the sentence being spoken is finished first (B4)
            returnSoundToBrowser()
        case "voice.suspended":
            voiceNote = o["reason"] as? String == "qwen_busy" ? "MacBook Pro 正在執行其他 AI 工作，暫時只有字幕"
                : o["reason"] as? String == "second_vm" ? "MacBook Pro 正在執行第二台虛擬機，記憶體不足，只提供字幕"
                : settings.voice.isHeavy ? "MacBook Pro 記憶體吃緊，暫時只有字幕。可在「口譯聲音」改選「美佳」" : "MacBook Pro 記憶體吃緊，暫時只有字幕"
        case "voice.resumed": voiceNote = nil
        default: break
        }
    }

    // MARK: audio

    private func startAudio(credit: Int, voice: Bool) {
        stopAudio()
        guard let link else { return }
        let forASR = StereoRing(frames: 96_000)            // tapped before any gain: ducking cannot hurt recognition
        let original = voice ? StereoRing(frames: 24_000) : nil
        do {
            let rate = try startSource(voice, into: [forASR] + (original.map { [$0] } ?? []))
            if voice { try startPlayer(original, rate) }
            (self.forASR, captureRate) = (forASR, rate)
            let u = Uplink(ring: forASR, rate: rate, epoch: epoch, credit: credit) { link.send($0) }
            u.onLevel = { [weak self] p in DispatchQueue.main.async { MainActor.assumeIsolated { self?.meter(p) } } }
            u.start()
            uplink = u
            muted = voice
            state = .running
            activity = ProcessInfo.processInfo.beginActivity(options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical], reason: "即時翻譯")
        } catch { audioFailed(error) }
    }

    private func startSource(_ mute: Bool, into rings: [StereoRing]) throws -> Double {
        let s = makeSource(settings, mute), rate = try s.start(into: rings)
        source = s
        (s as? ProcessTap)?.onFailure = { [weak self] e in MainActor.assumeIsolated { self?.audioFailed(e) } }
        (s as? ScreenAudio)?.onFailure = { [weak self] e in Task { @MainActor in self?.audioFailed(e) } }
        return rate
    }

    private var relayed: Bool { route == "tailscale" || route == "remote" }

    private func startPlayer(_ original: StereoRing?, _ rate: Double) throws {
        let p: VoiceOutput
        if let makePlayer { p = try makePlayer(original, rate, relayed) } else {
            let real = try Player(deviceID: settings.outputDevice, original: original, originalRate: rate, relayed: relayed)
            real.onWarning = { [weak self] w in MainActor.assumeIsolated { self?.voiceNote = w } }
            applyLevels(real)
            p = real
        }
        p.onProgress = { [weak self] s, n in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.link?.send(["type": "playback.progress", "epoch": Int(self.epoch), "segment": Int(s), "played_samples": n])
            }
        }
        p.onStarted = { [weak self] s, rate, lag in
            MainActor.assumeIsolated {
                if self?.voiceNote == Self.catchingUp { self?.voiceNote = nil }
                self?.onEvent("playback.started", ["segment": Int(s), "rate": rate, "lag_ms": Int(lag * 1000)])
            }
        }
        p.onDropped = { [weak self] s in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.link?.send(["type": "playback.dropped", "epoch": Int(self.epoch), "segment": Int(s)])
                self.onEvent("playback.dropped", ["segment": Int(s)])
                self.voiceNote = Self.catchingUp
            }
        }
        p.onFinished = { [weak self] s, n in
            MainActor.assumeIsolated {
                self?.onEvent("playback.finished", ["segment": Int(s), "samples": n])
                DispatchQueue.main.async { self?.returnSoundToBrowser() }     // not from inside the player
            }
        }
        p.onLost = { [weak self] why in
            MainActor.assumeIsolated {
                guard let self else { return }
                if why != "restart" {                      // headphones gone: captions only, no speakers
                    self.settings.voice = .off
                    self.notice = why
                    self.onEvent("headphones_lost", [:])
                }
                self.restartEpoch()
            }
        }
        player = p
    }

    public func refreshLevels() { if let p = player as? Player { applyLevels(p) } }

    /// The server ended voice for good. Once the last sentence has been spoken, the browser gets its
    /// own sound back. The epoch goes on, so captions in progress are not lost.
    private func returnSoundToBrowser() {
        guard draining, player?.isIdle ?? true else { return }
        draining = false
        guard muted, let forASR else { return }
        player?.stop()
        player = nil
        source?.stop()
        source = nil
        muted = false
        (settings.voice, requested.voice) = (.off, .off)
        do {
            guard try startSource(false, into: [forASR]) == captureRate else { return restartEpoch() }
        } catch { return audioFailed(error) }
        onEvent("captions_only", [:])
        state = .running                                   // published again: the app updates its own setting
    }

    private func audioFailed(_ e: Error) {
        stopAudio()
        wanted = false
        if let link, epoch > 0, !serverPaused { link.send(["type": "session.pause", "sid": sid, "epoch": Int(epoch)]) }
        state = .failed("無法擷取聲音：\(e)。請檢查系統設定 → 隱私權與安全性 → 螢幕與系統音訊錄製")
        onEvent("audio_failed", ["error": "\(e)"])
    }

    private func stopAudio() {
        uplink?.stop()
        player?.stop()
        source?.stop()                                     // the tap goes last-in first-out; the browser is audible again
        (uplink, player, source) = (nil, nil, nil)
        (muted, draining, forASR) = (false, false, nil)
        level = 0
        if let activity { ProcessInfo.processInfo.endActivity(activity) }
        activity = nil
    }

    private func meter(_ peak: Float) {
        level = peak
    }

    private func tick() {
        captions.expire()
        returnSoundToBrowser()
    }
}
