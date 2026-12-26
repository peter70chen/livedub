import XCTest
@testable import ClientCore
import Wire

final class VoiceQueueTests: XCTestCase {
    func item(_ q: inout VoiceQueue, _ s: UInt32, end: Double, seconds: Double, ended: Bool = true) {
        q.begin(s, sourceEnd: end)
        _ = q.append(s, Data(count: Int(seconds * 48000)))
        if ended { q.end(s) }
    }

    func testRates() {
        XCTAssertEqual([0, 1.2, 1.3, 2.2, 2.3, 3, 60].map(VoiceQueue.rate), [1, 1, 1.1, 1.1, 1.15, 1.15, 1.15])
    }

    /// REVIEW-OPUS B4: five seconds of audio received within two used to cancel itself.
    func testSentenceBeingSpokenIsNeverTouched() {
        var q = VoiceQueue()
        item(&q, 1, end: 0, seconds: 5)
        XCTAssertEqual(q.step(now: 1, buffer: 0.12), .start(segment: 1, rate: 1))
        item(&q, 2, end: 2, seconds: 3)
        XCTAssertEqual(q.catchUpRate, 1.1)
        XCTAssertEqual(q.step(now: 5, buffer: 0.12), .none)
        XCTAssertEqual(q.step(now: 5.01, buffer: 0.12), .dropped(2))
        XCTAssertNil(q.catchUpRate)
        XCTAssertEqual(q.step(now: 30, buffer: 0.12), .none)
        q.cancel(1)
        XCTAssertEqual(q.current?.segment, 1)
    }

    func testOnlyOldestUnstartedIsDroppedAndOnlyBeyondThreeSeconds() {
        var q = VoiceQueue()
        item(&q, 1, end: 0, seconds: 1); item(&q, 2, end: 4, seconds: 1); item(&q, 3, end: 8, seconds: 1)
        XCTAssertEqual(q.step(now: 6.1, buffer: 0.12), .dropped(1))
        XCTAssertEqual(q.step(now: 6.1, buffer: 0.12), .start(segment: 2, rate: 1.1))
        q.finishCurrent()
        XCTAssertEqual(q.step(now: 11, buffer: 0.12), .start(segment: 3, rate: 1.15))
    }

    func testWaitsForJitterBufferUnlessComplete() {
        var q = VoiceQueue()
        item(&q, 1, end: 0, seconds: 0.08, ended: false)
        XCTAssertEqual(q.step(now: 0.5, buffer: 0.12), .none)
        q.end(1)
        XCTAssertEqual(q.step(now: 0.5, buffer: 0.12), .start(segment: 1, rate: 1))
        XCTAssertNotNil(q.append(1, Data(count: 4)))
    }
}

final class CaptionBookTests: XCTestCase {
    func texts(_ b: CaptionBook) -> [String] { b.lines.map(\.text) }

    func testReplaceMergesSplitSentence() {
        var b = CaptionBook()
        b.final(1, "前一句。", replaces: [])
        b.partial(2, "我不")
        b.final(2, "我認為他", replaces: [])
        XCTAssertEqual(texts(b), ["前一句。", "我認為他"])
        b.final(3, "我不認為他會去。", replaces: [2])
        XCTAssertEqual(texts(b), ["前一句。", "我不認為他會去。"])
    }

    func testLatePartialAndDuplicatesIgnored() {
        var b = CaptionBook()
        b.final(5, "定稿", replaces: [])
        b.partial(5, "過時"); b.partial(4, "更舊"); b.final(5, "重複", replaces: [])
        XCTAssertEqual(texts(b), ["定稿"])
        b.partial(6, "新的")
        XCTAssertTrue(b.lines[1].partial)
        b.reject()
        XCTAssertEqual(texts(b), ["定稿"])
    }

    func testAtMostTwoLinesAndExpiry() {
        var b = CaptionBook()
        let t = Date()
        for i in 1...4 { b.final(UInt32(i), "第\(i)句", replaces: [], now: t) }
        XCTAssertEqual(texts(b), ["第3句", "第4句"])
        b.expire(now: t.addingTimeInterval(4)); XCTAssertEqual(b.lines.count, 2)
        b.expire(now: t.addingTimeInterval(11)); XCTAssertEqual(b.lines.count, 0)
    }
}

final class AudioTests: XCTestCase {
    func testRingWrapsAndNeverOverwrites() {
        let r = StereoRing(frames: 8)
        var next: Float = 0, expect: Float = 0
        for n in [5, 3, 7, 8, 1, 6, 8, 8] {
            let before = r.count, base = next
            r.write(n) { (base + Float($0), -(base + Float($0))) }
            next += Float(r.count - before)
            r.read(n - 1) { _, l, rr in XCTAssertEqual(l, expect); XCTAssertEqual(rr, -expect); expect += 1 }
        }
        XCTAssertLessThanOrEqual(r.count, 8)
    }

    func testDuckingReachesMinus15dBWithinAttack() {
        XCTAssertEqual(Ducking.gain(decibels: -15), 0.1778, accuracy: 0.001)
        XCTAssertEqual(Ducking.gain(decibels: -60), 0)
        var g: Float = 1
        for _ in 0..<Int(0.08 * 48000) { g += (0.1778 - g) * Ducking.step(0.08, rate: 48000) }
        XCTAssertEqual(g, 0.1778, accuracy: 0.05)
    }

    /// Resampled audio must keep real time: end_us maps back to the capture clock.
    func testUplinkHonoursCreditAndSurvivesAStall() {
        let ring = StereoRing(frames: 96000), lock = NSLock()
        var got: [Frame] = []
        let u = Uplink(ring: ring, rate: 48000, epoch: 3, credit: 10) { f in lock.withLock { got.append(f) } }
        u.start()
        ring.write(48000) { let v = sinf(Float($0) * 0.05) * 0.5; return (v, v) }
        Thread.sleep(forTimeInterval: 0.15)
        XCTAssertEqual(lock.withLock { got.map(\.seq) }, Array(0..<10))
        u.acknowledge(through: 9, credit: 10)
        Thread.sleep(forTimeInterval: 0.1)
        u.stop()
        let seqs = lock.withLock { got.map(\.seq) }
        XCTAssertEqual(seqs.count, 20)          // sending resumes although frames in between were dropped
        XCTAssertEqual(seqs, seqs.sorted())
        XCTAssertGreaterThan(seqs[10], 10)
        XCTAssertTrue(got.allSatisfy { $0.epoch == 3 && $0.pcm.count == 640 })
        XCTAssertGreaterThan(u.droppedFrames, 0)
    }

    func testSafariIsCapturedThroughWebKitGPU() {
        XCTAssertTrue(CaptureTarget.safari.bundleIDs.contains("com.apple.WebKit.GPU"))
        XCTAssertTrue(CaptureTarget.browsers.bundleIDs.contains("com.google.Chrome.helper"))
    }
}

private final class Recorder: Channel {
    var sent: [[String: Any]] = []
    func send(_ object: [String: Any]) { sent.append(object) }
    func send(_: Frame) {}
    func close() {}
}

private final class QuietSource: AudioSource {
    let targetIsPlaying: Bool? = nil
    var running = false
    func start(into _: [StereoRing]) throws -> Double { running = true; return 48000 }
    func stop() { running = false }
}

private struct NoStore: CredentialStore {
    func load(server _: String) -> Credentials? { nil }
    func save(_: Credentials?, server _: String) {}
}

/// Server to player: the trace is what the real worker sends when overload strikes in the middle of
/// a sentence. tests/test_voice_rules.py checks that the worker still produces exactly this.
final class VoiceEndingTests: XCTestCase {
    @MainActor func testSentenceIsHeardToItsEndAndTheEpochGoesOn() throws {
        let url = URL(filePath: #filePath).deletingLastPathComponent().appending(path: "../../../protocol/v1/voice-ending.json")
        let trace = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as! [[String: Any]]
        let total = trace.compactMap { $0["voice"] != nil && $0["seq"] != nil ? $0["samples"] as? Int : nil }.reduce(0, +)
        XCTAssertEqual(total, 38400)                       // 1.6 s

        let c = SessionController(connector: Connector(server: .init(keyHash: "", port: 1, tailscaleHost: ""), store: NoStore(), deviceName: "t"))
        c.settings.voice = .kokoro
        var sources: [(mute: Bool, source: QuietSource)] = [], events: [String] = [], finished: [Int] = [], check = TraceCheck()
        let player = SilentPlayer(), channel = Recorder()
        c.makeSource = { _, mute in let s = QuietSource(); sources.append((mute, s)); return s }
        c.makePlayer = { _, _, _ in player }
        c.onEvent = { type, o in
            events.append(type)
            check.event(type, o)
            if type == "playback.finished" { finished.append(o["samples"] as! Int) }
        }
        c.begin(on: channel, route: "loopback", host: "")
        for x in trace {                                   // far faster than it can be spoken
            if let type = x["type"] as? String {
                c.handle(.json(x.merging(["sid": "s"]) { a, _ in a }))
                XCTAssertEqual(type, events.last)
            } else {
                c.handle(.voice(Frame(direction: .down, epoch: 1, segment: UInt32(x["voice"] as! Int), seq: UInt32(x["seq"] as! Int),
                                      ptsMicros: 0, pcm: Data(count: (x["samples"] as! Int) * 2))))
            }
        }
        RunLoop.main.run(until: Date().addingTimeInterval(0.5))
        XCTAssertTrue(events.contains("voice.unavailable"))
        XCTAssertFalse(player.isIdle)                      // still speaking although voice is over
        XCTAssertEqual(sources.map(\.mute), [true])
        XCTAssertEqual(c.captions.lines.last?.text, "譯：two is here.")

        let limit = Date().addingTimeInterval(4)
        while !events.contains("captions_only"), Date() < limit { RunLoop.main.run(until: Date().addingTimeInterval(0.05)) }
        XCTAssertEqual(finished, [total])
        XCTAssertEqual(sources.map(\.mute), [true, false]) // the browser has its own sound back
        XCTAssertEqual(sources.map(\.source.running), [false, true])
        XCTAssertEqual(c.state, .running)
        XCTAssertEqual(c.settings.voice, .off)
        XCTAssertFalse(channel.sent.contains { ($0["type"] as? String)?.hasPrefix("session.pause") == true })
        XCTAssertTrue(check.settled)
        c.stop()
    }
}

final class TraceCheckTests: XCTestCase {
    private func run(_ events: [(String, [String: Any])]) -> TraceCheck { events.reduce(into: TraceCheck()) { $0.event($1.0, $1.1) } }
    private func final(_ s: Int, _ replaces: [Int] = [], incomplete: Bool = false) -> (String, [String: Any]) {
        ("caption.final", ["segment": s, "replaces": replaces, "incomplete": incomplete])
    }
    private func spoken(_ s: Int, played: Int = 100) -> [(String, [String: Any])] {
        [("tts.begin", ["segment": s]), ("playback.started", ["segment": s]), ("tts.end", ["segment": s, "samples": 100]),
         ("playback.finished", ["segment": s, "samples": played])]
    }
    private var opening: [(String, [String: Any])] {
        [("session.ready", ["mode": "voice"]), ("caption.partial", ["segment": 1]), final(1, incomplete: true), final(2, [1])]
    }

    func testCompleteChainPasses() {
        let c = run(opening + spoken(2))
        XCTAssertTrue(c.settled)
        XCTAssertEqual(c.chains, [[1, 2]])
        XCTAssertEqual(c.problems(expectVoice: true, expectChain: true, received: [2: 100]), [])
    }

    func testLateStartFailsEvenIfAllSamplesArrive() {
        var events = spoken(2)
        events[1].1["lag_ms"] = 3001
        let trace = run(opening + events)
        XCTAssertEqual(trace.problems(expectVoice: true, expectChain: true, received: [2: 100]),
                       ["sentence 2 started 3001 ms late"])
    }

    func testUnfinishedPlaybackIsNotSettled() {
        XCTAssertFalse(run(opening).settled)
        XCTAssertFalse(run(opening + spoken(2).dropLast()).settled)
        XCTAssertFalse(run([("caption.partial", ["segment": 1])]).settled)
    }

    /// A late drop is accepted only when asked for, and only when the trace proves the 3 s rule applied.
    func testOnlyAProvenLateDropIsAccepted() {
        func trace(cancelAt: Double, playing: Bool = true, code: String = "stale") -> [String] {
            var c = TraceCheck()
            c.event("session.ready", ["mode": "voice"])
            c.event("caption.partial", ["segment": 1])
            c.event("caption.final", ["segment": 1, "e2e_ms": 2000], at: 10)
            c.event("caption.final", ["segment": 2, "e2e_ms": 2000], at: 10)
            let said = spoken(1)
            for e in said.prefix(playing ? 3 : 4) { c.event(e.0, e.1, at: 11) }
            c.event("tts.cancel", ["segment": 2, "code": code], at: cancelAt)
            if playing { c.event(said[3].0, said[3].1, at: 20) }
            XCTAssertFalse(c.problems(expectVoice: true, expectChain: false, received: [1: 100]).isEmpty)
            return c.problems(expectVoice: true, expectChain: false, allowLateDrop: true, received: [1: 100])
        }
        XCTAssertEqual(trace(cancelAt: 14.05), [])
        XCTAssertEqual(trace(cancelAt: 11), ["sentence 2 cancelled: stale"])
        XCTAssertEqual(trace(cancelAt: 14.05, playing: false), ["sentence 2 cancelled: stale"])
        XCTAssertEqual(trace(cancelAt: 14.05, code: "memory"), ["sentence 2 cancelled: memory"])
    }

    func testEveryFaultIsNamed() {
        let short = run(opening + spoken(2, played: 60)).problems(expectVoice: true, expectChain: true, received: [2: 90])
        XCTAssertEqual(short.count, 2)
        let lost = run(opening + [("tts.cancel", ["segment": 2, "code": "stale"])])
        XCTAssertTrue(lost.settled)
        XCTAssertEqual(lost.problems(expectVoice: true, expectChain: true, received: [:]), ["sentence 2 cancelled: stale"])
        XCTAssertFalse(run([final(1), final(2, [1])]).problems(expectVoice: false, expectChain: false, received: [:]).isEmpty)
        XCTAssertTrue(run([("caption.partial", ["segment": 1]), final(1)]).problems(expectVoice: false, expectChain: true, received: [:])
            .contains("no partial, replace, final chain"))
    }
}
