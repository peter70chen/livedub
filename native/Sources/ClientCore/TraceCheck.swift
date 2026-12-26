import Foundation

/// Decides whether a recorded session is complete and correct. Used by yttprobe, so that a test run
/// succeeds because of what happened and not because time ran out.
public struct TraceCheck {
    struct Final { var incomplete: Bool, replacedBy: Int?, replaces: [Int] }
    private var finals: [Int: Final] = [:], partials: Set<Int> = [], openPartial: Int?
    private var begun: Set<Int> = [], ended: [Int: Int] = [:], started: Set<Int> = [], finished: [Int: Int] = [:]
    private var lost: [Int: String] = [:], faults: [String] = []
    private var sourceEnd: [Int: Double] = [:]
    /// Sentences given up by the 3 s rule, proven from the trace: how late, and behind which sentence.
    public private(set) var lateDrops: [Int: (lag: Double, behind: Int)] = [:]
    public private(set) var voice = false
    public init() {}

    /// `at` is when the event arrived, in seconds.
    public mutating func event(_ type: String, _ o: [String: Any], at: Double = 0) {
        let s = o["segment"] as? Int ?? 0
        switch type {
        case "session.ready", "session.active": voice = o["mode"] as? String == "voice"
        case "voice.unavailable": voice = false
        case "caption.partial": partials.insert(s); openPartial = s
        case "caption.final":
            openPartial = nil
            let replaces = o["replaces"] as? [Int] ?? []
            for r in replaces {
                guard let old = finals[r] else { faults.append("\(s) replaces \(r), which was never shown"); continue }
                if !old.incomplete { faults.append("\(s) replaces \(r), which was complete") }
                if let by = old.replacedBy { faults.append("\(r) replaced twice, by \(by) and \(s)") }
                finals[r]?.replacedBy = s
            }
            if finals[s] != nil { faults.append("final \(s) sent twice") }
            if let ms = o["e2e_ms"] as? Int { sourceEnd[s] = at - Double(ms) / 1000 }
            finals[s] = Final(incomplete: o["incomplete"] as? Bool ?? false, replacedBy: nil, replaces: replaces)
        case "segment.rejected": openPartial = nil; faults.append("segment \(s) rejected: \(o["code"] ?? "")")
        case "tts.begin": begun.insert(s)
        case "tts.end": ended[s] = o["samples"] as? Int ?? 0
        case "tts.cancel": lost[s] = "cancelled: \(o["code"] ?? "")"
            if o["code"] as? String == "stale" { noteLate(s, at) }
        case "playback.dropped": lost[s] = "dropped as too late"; noteLate(s, at)
        case "playback.started":
            started.insert(s)
            if let lag = o["lag_ms"] as? Int, lag > Int(VoiceQueue.dropAfter * 1000) {
                faults.append("sentence \(s) started \(lag) ms late")
            }
        case "playback.finished": finished[s] = o["samples"] as? Int ?? 0
        case "error", "audio_failed", "connect_failed": faults.append("\(type) \(o["code"] ?? "")")
        default: break
        }
    }

    /// Only an unstarted sentence, over the limit, waiting behind one that is being spoken.
    private mutating func noteLate(_ s: Int, _ at: Double) {
        guard !started.contains(s), let end = sourceEnd[s], at - end > VoiceQueue.dropAfter,
              let playing = started.first(where: { finished[$0] == nil }) else { return }
        lateDrops[s] = (at - end, playing)
    }

    private var shown: [Int] { finals.filter { $0.value.replacedBy == nil }.keys.sorted() }

    /// Provisional text shown, cut, replaced by a merged translation, and that one complete.
    public var chains: [[Int]] {
        shown.filter { !finals[$0]!.incomplete }.compactMap { last in
            var chain = [last]
            while let r = finals[chain[0]]?.replaces.first { chain.insert(r, at: 0) }
            return chain.count > 1 && partials.contains(chain[0]) ? chain : nil
        }
    }

    /// Everything that was begun is over, including the sound.
    public var settled: Bool {
        openPartial == nil && !finals.isEmpty && begun.allSatisfy { ended[$0] != nil || lost[$0] != nil }
            && started.allSatisfy { finished[$0] != nil }
            && (!voice || shown.allSatisfy { finished[$0] != nil || lost[$0] != nil })
    }

    public func problems(expectVoice: Bool, expectChain: Bool, allowLateDrop: Bool = false, received: [UInt32: Int]) -> [String] {
        var out = faults
        if finals.isEmpty { out.append("no final caption") }
        if partials.isEmpty { out.append("no partial caption") }
        if expectChain, chains.isEmpty { out.append("no partial, replace, final chain") }
        if !settled { out.append("not finished") }
        guard expectVoice else { return out }
        if !voice { out.append("voice was not available at the end") }
        for s in shown {
            if allowLateDrop, lateDrops[s] != nil { continue }
            if let why = lost[s] { out.append("sentence \(s) \(why)"); continue }
            guard let n = ended[s], n > 0 else { out.append("sentence \(s) was never spoken"); continue }
            if received[UInt32(s)] != n { out.append("sentence \(s): \(received[UInt32(s)] ?? 0) of \(n) samples arrived") }
            if finished[s] != n { out.append("sentence \(s): \(finished[s] ?? 0) of \(n) samples played") }
        }
        for s in begun where finals[s]?.replacedBy != nil { out.append("sentence \(s) was spoken although it was replaced") }
        return out
    }

    public var summary: String {
        "partials \(partials.count) finals \(finals.count) shown \(shown.count) chains \(chains) spoken \(finished.count) lost \(lost.count)"
            + lateDrops.sorted { $0.key < $1.key }.map { String(format: "\nlate drop: sentence %d, %.2f s after its original, behind sentence %d", $0.key, $0.value.lag, $0.value.behind) }.joined()
    }
}
