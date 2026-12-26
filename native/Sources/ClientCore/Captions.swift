import Foundation

public struct CaptionLine: Identifiable, Equatable {
    public var id: UInt32                // segment
    public var text: String
    public var partial: Bool             // still being spoken: shown lighter
    public var shownAt: Date

    public init(id: UInt32, text: String, partial: Bool, shownAt: Date) {
        self.id = id; self.text = text; self.partial = partial; self.shownAt = shownAt
    }
}

/// What is on screen: the last two final captions plus at most one partial.
public struct CaptionBook: Equatable {
    public private(set) var lines: [CaptionLine] = []
    private var newest: UInt32 = 0
    public init() {}

    public mutating func reset() { self = CaptionBook() }

    /// `replaces`: the unfinished caption this one is going to complete, so that both are never shown together.
    public mutating func partial(_ segment: UInt32, _ text: String, replaces: [UInt32] = [], now: Date = Date()) {
        guard segment > newest else { return }       // late: the final is already out
        lines.removeAll { $0.partial || replaces.contains($0.id) }
        lines.append(.init(id: segment, text: text, partial: true, shownAt: now))
        trim()
    }

    public mutating func final(_ segment: UInt32, _ text: String, replaces: [UInt32], now: Date = Date()) {
        guard segment > newest else { return }
        newest = segment
        lines.removeAll { replaces.contains($0.id) || $0.partial }
        lines.append(.init(id: segment, text: text, partial: false, shownAt: now))
        trim()
    }

    /// Nothing trustworthy came out of the speech the partial was showing.
    public mutating func reject(replaces: [UInt32] = []) { lines.removeAll { $0.partial || replaces.contains($0.id) } }

    private mutating func trim() { while lines.count > 2 { lines.removeFirst() } }

    /// Fades finished captions after a while; long ones stay longer.
    public mutating func expire(now: Date = Date()) {
        lines.removeAll { now.timeIntervalSince($0.shownAt) > ($0.partial ? 10 : max(5, min(10, Double($0.text.count) * 0.25 + 2))) }
    }
}
