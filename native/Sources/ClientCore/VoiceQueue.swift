import Foundation

/// Playback rules of REVIEW-OPUS B4, free of any audio API.
///
/// Lag is how long ago the original speech of the next *unstarted* sentence ended. The
/// sentence being spoken is never part of the calculation and is never cut off.
public struct VoiceQueue {
    public static let maxRate = 1.15, dropAfter = 3.0
    /// Sound in hand before a sentence starts. The server's pieces are 0.16 s and it needs less than 0.1 s for
    /// each, so this has to cover one of them and the network. After an underrun the player allows itself more, up to `most`.
    public static func buffer(relayed: Bool) -> (first: TimeInterval, most: TimeInterval) { relayed ? (0.16, 0.6) : (0.1, 0.3) }

    public struct Item {
        public let segment: UInt32, sourceEnd: TimeInterval
        public var pcm: [Data] = [], samples = 0, ended = false
    }

    public enum Step: Equatable { case none, dropped(UInt32), start(segment: UInt32, rate: Double) }

    public private(set) var waiting: [Item] = []
    public private(set) var current: Item?
    public init() {}
    public var isEmpty: Bool { current == nil && waiting.isEmpty }

    public static func rate(lag: TimeInterval) -> Double { lag <= 1.2 ? 1 : lag <= 2.2 ? 1.1 : maxRate }

    /// A second sentence can arrive after playback has already started.
    public var catchUpRate: Double? { current != nil && !waiting.isEmpty ? 1.1 : nil }

    public mutating func begin(_ segment: UInt32, sourceEnd: TimeInterval) {
        waiting.append(Item(segment: segment, sourceEnd: sourceEnd))
    }

    /// Returns the audio when it belongs to the sentence being spoken and must be scheduled now.
    public mutating func append(_ segment: UInt32, _ data: Data) -> Data? {
        if current?.segment == segment {
            current!.samples += data.count / 2
            return data
        }
        if let i = waiting.firstIndex(where: { $0.segment == segment }) {
            waiting[i].pcm.append(data)
            waiting[i].samples += data.count / 2
        }
        return nil
    }

    public mutating func end(_ segment: UInt32) {
        if current?.segment == segment { current!.ended = true }
        if let i = waiting.firstIndex(where: { $0.segment == segment }) { waiting[i].ended = true }
    }

    public mutating func cancel(_ segment: UInt32) { waiting.removeAll { $0.segment == segment } }

    /// Call until it returns `.none`. `buffer` is the jitter allowance in seconds.
    public mutating func step(now: TimeInterval, buffer: TimeInterval) -> Step {
        guard let head = waiting.first else { return .none }
        let lag = now - head.sourceEnd
        if lag > Self.dropAfter {
            waiting.removeFirst()
            return .dropped(head.segment)
        }
        guard current == nil else { return .none }
        guard head.ended || Double(head.samples) / 24000 >= buffer else { return .none }
        current = waiting.removeFirst()
        return .start(segment: head.segment, rate: max(catchUpRate ?? 1, Self.rate(lag: lag)))
    }

    public mutating func finishCurrent() { current = nil }
    public mutating func reset() { self = VoiceQueue() }
}
