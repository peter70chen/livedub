import CryptoKit
import Foundation
import Security
import Wire

public func randomHex(_ bytes: Int) -> String {
    var b = [UInt8](repeating: 0, count: bytes)
    precondition(SecRandomCopyBytes(kSecRandomDefault, bytes, &b) == errSecSuccess)
    return b.map { String(format: "%02x", $0) }.joined()
}

func constantTimeEqual(_ a: String, _ b: String) -> Bool {
    let x = Array(SHA256.hash(data: Data(a.utf8))), y = Array(SHA256.hash(data: Data(b.utf8)))
    return zip(x, y).reduce(UInt8(0)) { $0 | ($1.0 ^ $1.1) } == 0
}

/// The pairing PIN exists only in memory, only after the owner asks for one, and expires.
/// Its rate limits can never lock out a paired device: tokens do not pass through here.
public final class PinDesk {
    public static let lifetime: TimeInterval = 30 * 60
    static let window: TimeInterval = 300, perPeer = 5, globalPerMinute = 30

    public enum Outcome: Equatable { case accepted, wrong, noPinActive, limited(retryAfter: TimeInterval) }

    private let clock: () -> Date
    private var pin: String?
    public private(set) var expires: Date?
    private var peerFailures: [IPv4: [Date]] = [:]
    private var allFailures: [Date] = []

    public init(clock: @escaping () -> Date = Date.init) { self.clock = clock }

    public func issue() -> String {
        var n: UInt32 = 0
        repeat {   // rejection sampling keeps all 10^8 codes equally likely
            precondition(SecRandomCopyBytes(kSecRandomDefault, 4, &n) == errSecSuccess)
        } while n >= 4_200_000_000
        let p = String(format: "%08d", n % 100_000_000)
        pin = p
        expires = clock().addingTimeInterval(Self.lifetime)
        return p
    }

    public func check(_ candidate: String, from peer: IPv4) -> Outcome {
        let now = clock()
        peerFailures[peer] = peerFailures[peer, default: []].filter { now.timeIntervalSince($0) < Self.window }
        allFailures = allFailures.filter { now.timeIntervalSince($0) < 60 }
        if let mine = peerFailures[peer], mine.count >= Self.perPeer {
            return .limited(retryAfter: Self.window - now.timeIntervalSince(mine.last!))
        }
        if allFailures.count >= Self.globalPerMinute {
            return .limited(retryAfter: 60 - now.timeIntervalSince(allFailures[0]))
        }
        guard let pin, let expires, now < expires else { self.pin = nil; return .noPinActive }
        if constantTimeEqual(pin, candidate) { peerFailures[peer] = nil; return .accepted }
        peerFailures[peer]!.append(now)
        allFailures.append(now)
        return .wrong
    }
}

public struct Device: Codable, Equatable {
    public var id: String, name: String, tokenHash: String, created: Date, lastUsed: Date
}

/// Paired devices. Tokens are 256-bit random, so an unsalted hash is sufficient.
public final class DeviceStore {
    private let url: URL
    public private(set) var devices: [Device]

    public init(url: URL) throws {
        self.url = url
        devices = FileManager.default.fileExists(atPath: url.path)
            ? try JSONDecoder().decode([Device].self, from: Data(contentsOf: url)) : []
    }

    public func add(name: String) throws -> (Device, token: String) {
        let token = randomHex(32), now = Date()
        let clean = String(name.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }.prefix(64))
        let d = Device(id: randomHex(6), name: clean.isEmpty ? "Mac" : clean,
                       tokenHash: sha256Hex(Data(token.utf8)), created: now, lastUsed: now)
        devices.append(d)
        try save()
        return (d, token)
    }

    public func authenticate(id: String, token: String) -> Device? {
        guard let i = devices.firstIndex(where: { $0.id == id }),
              constantTimeEqual(devices[i].tokenHash, sha256Hex(Data(token.utf8))) else { return nil }
        devices[i].lastUsed = Date()
        try? save()
        return devices[i]
    }

    public func revoke(_ id: String) throws -> Bool {
        guard let i = devices.firstIndex(where: { $0.id == id }) else { return false }
        devices.remove(at: i)
        try save()
        return true
    }

    private func save() throws {
        try writePrivate(JSONEncoder().encode(devices), to: url)
    }
}

/// Created 0600 before any content is written, then moved into place.
func writePrivate(_ data: Data, to url: URL) throws {
    let tmp = url.appendingPathExtension("tmp")
    try? FileManager.default.removeItem(at: tmp)
    guard FileManager.default.createFile(atPath: tmp.path, contents: data, attributes: [.posixPermissions: 0o600]),
          rename(tmp.path, url.path) == 0 else { throw CocoaError(.fileWriteUnknown) }
}
