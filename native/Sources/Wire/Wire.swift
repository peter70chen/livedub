import CryptoKit
import Foundation
import Security

public enum Proto {
    public static let subprotocol = "yt-translate.v1"
    public static let service = "_yt-translate._tcp"
    public static let maxJSON = 16 * 1024
    public static let upSamples = 320            // 20 ms at 16 kHz
    public static let downBytes = 1920           // 40 ms at 24 kHz
    public static let voiceRate = 24_000.0
}

public enum WireError: Error { case malformed }

extension Data {
    func be<T: FixedWidthInteger>(_ offset: Int, _: T.Type) -> T {
        var v: T = 0
        for i in 0..<MemoryLayout<T>.size { v = v << 8 | T(self[startIndex + offset + i]) }
        return v
    }

    mutating func putBE<T: FixedWidthInteger>(_ v: T) {
        Swift.withUnsafeBytes(of: v.bigEndian) { append(contentsOf: $0) }
    }
}

/// One audio message. Layout: protocol/v1/PROTOCOL.md
public struct Frame: Equatable {
    public enum Direction: UInt8 { case up = 1, down = 2 }
    public static let header = 24

    public var direction: Direction
    public var epoch: UInt32
    public var segment: UInt32
    public var seq: UInt32
    public var ptsMicros: UInt64
    public var pcm: Data

    public init(direction: Direction, epoch: UInt32, segment: UInt32, seq: UInt32, ptsMicros: UInt64, pcm: Data) {
        self.direction = direction; self.epoch = epoch; self.segment = segment
        self.seq = seq; self.ptsMicros = ptsMicros; self.pcm = pcm
    }

    public func encoded() -> Data {
        var d = Data(capacity: Self.header + pcm.count)
        d.append(contentsOf: [1, direction.rawValue, 0, 0])
        d.putBE(epoch); d.putBE(segment); d.putBE(seq); d.putBE(ptsMicros)
        d.append(pcm)
        return d
    }

    public static func decode(_ d: Data, _ direction: Direction) throws -> Frame {
        guard d.count > header, d.be(0, UInt8.self) == 1, d.be(1, UInt8.self) == direction.rawValue,
              d.be(2, UInt16.self) == 0 else { throw WireError.malformed }
        let f = Frame(direction: direction, epoch: d.be(4, UInt32.self), segment: d.be(8, UInt32.self),
                      seq: d.be(12, UInt32.self), ptsMicros: d.be(16, UInt64.self), pcm: Data(d.dropFirst(header)))
        guard f.epoch > 0 else { throw WireError.malformed }
        switch direction {
        case .up: guard f.pcm.count == Proto.upSamples * 2, f.segment == 0 else { throw WireError.malformed }
        case .down: guard f.pcm.count <= Proto.downBytes, f.pcm.count % 2 == 0, f.segment > 0 else { throw WireError.malformed }
        }
        return f
    }
}

/// Relay <-> Python worker framing.
public struct PipeMessage: Equatable {
    public enum Kind: UInt8 { case json = 1, binary = 2, open = 3, close = 4 }
    public var connection: UInt32
    public var kind: Kind
    public var body: Data

    public init(_ connection: UInt32, _ kind: Kind, _ body: Data = Data()) {
        self.connection = connection; self.kind = kind; self.body = body
    }

    public func encoded() -> Data {
        var d = Data(capacity: 9 + body.count)
        d.putBE(UInt32(5 + body.count)); d.putBE(connection); d.append(kind.rawValue); d.append(body)
        return d
    }
}

public struct PipeParser {
    private var buffer = Data()
    public init() {}

    public mutating func feed(_ data: Data) throws -> [PipeMessage] {
        buffer.append(data)
        var out: [PipeMessage] = []
        while buffer.count >= 4 {
            let n = Int(buffer.be(0, UInt32.self))
            guard (5...64 * 1024).contains(n) else { throw WireError.malformed }
            guard buffer.count >= 4 + n else { break }
            guard let kind = PipeMessage.Kind(rawValue: buffer.be(8, UInt8.self)) else { throw WireError.malformed }
            out.append(PipeMessage(buffer.be(4, UInt32.self), kind, Data(buffer.dropFirst(9).prefix(n - 5))))
            buffer = Data(buffer.dropFirst(4 + n))
        }
        return out
    }
}

public func sha256Hex(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

/// SHA-256 of the public key (X9.63 point), which survives certificate renewal.
public func keyHash(of certificate: SecCertificate) -> String? {
    guard let key = SecCertificateCopyKey(certificate),
          let raw = SecKeyCopyExternalRepresentation(key, nil) as Data? else { return nil }
    return sha256Hex(raw)
}

public func jsonObject(_ data: Data) -> [String: Any]? {
    (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
}

public func jsonData(_ object: [String: Any]) -> Data {
    (try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys, .withoutEscapingSlashes])) ?? Data("{}".utf8)
}
