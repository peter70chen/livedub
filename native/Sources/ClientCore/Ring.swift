import Synchronization

/// Single-producer single-consumer ring of interleaved stereo frames. The audio callback side
/// neither allocates nor locks.
public final class StereoRing: @unchecked Sendable {
    private let storage: UnsafeMutablePointer<Float>
    private let mask: Int
    private let head = Atomic<Int>(0), tail = Atomic<Int>(0)

    public init(frames: Int) {
        var n = 1
        while n < frames { n *= 2 }
        mask = n - 1
        storage = .allocate(capacity: n * 2)
        storage.initialize(repeating: 0, count: n * 2)
    }
    deinit { storage.deallocate() }

    public var count: Int { head.load(ordering: .acquiring) - tail.load(ordering: .acquiring) }

    /// Producer. Frames that do not fit are discarded.
    public func write(_ n: Int, _ frame: (Int) -> (Float, Float)) {
        let h = head.load(ordering: .relaxed), room = mask + 1 - (h - tail.load(ordering: .acquiring))
        let m = min(n, room)
        for i in 0..<m {
            let (l, r) = frame(i), p = ((h + i) & mask) * 2
            storage[p] = l
            storage[p + 1] = r
        }
        head.store(h + m, ordering: .releasing)
    }

    /// Consumer. Returns how many frames were delivered.
    @discardableResult
    public func read(_ n: Int, _ frame: (Int, Float, Float) -> Void) -> Int {
        let t = tail.load(ordering: .relaxed), m = min(n, head.load(ordering: .acquiring) - t)
        for i in 0..<m {
            let p = ((t + i) & mask) * 2
            frame(i, storage[p], storage[p + 1])
        }
        tail.store(t + m, ordering: .releasing)
        return m
    }

    public func skip(_ n: Int) { read(n) { _, _, _ in } }
}
