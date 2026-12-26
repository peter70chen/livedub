import Foundation
import Security
import Wire

public struct Config: Decodable {
    public var ws_port: UInt16
    public var admin_port: UInt16
    public var name: String
    public var lan_cidrs: [String]
    public var tailnet_peers: [String]
    public var mt: String

    public static func load(root: URL) throws -> Config {
        try JSONDecoder().decode(Config.self, from: Data(contentsOf: root.appending(path: "run/service.json")))
    }

    public var policy: PeerPolicy {
        PeerPolicy(lan: lan_cidrs.compactMap(CIDR.init), tailnetPeers: Set(tailnet_peers.compactMap(IPv4.init)))
    }
}

public struct Identity {
    public let identity: sec_identity_t
    public let keyHash: String

    /// Memory-only import: a background service must not depend on keychain access prompts (H2).
    public static func load(root: URL) throws -> Identity {
        let p12 = try Data(contentsOf: root.appending(path: "run/server.p12"))
        let pass = try String(contentsOf: root.appending(path: "run/server.pass"), encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        var items: CFArray?
        let status = SecPKCS12Import(p12 as CFData, [kSecImportExportPassphrase: pass,
                                                    kSecImportToMemoryOnly: true] as CFDictionary, &items)
        guard status == errSecSuccess, let first = (items as? [[CFString: Any]])?.first,
              let ref = first[kSecImportItemIdentity] else { throw NSError(domain: NSOSStatusErrorDomain, code: Int(status)) }
        let identity = ref as! SecIdentity
        var cert: SecCertificate?
        SecIdentityCopyCertificate(identity, &cert)
        guard let cert, let hash = Wire.keyHash(of: cert), let sec = sec_identity_create(identity) else {
            throw NSError(domain: NSOSStatusErrorDomain, code: Int(errSecInvalidCertificateRef))
        }
        return Identity(identity: sec, keyHash: hash)
    }
}

/// Event codes and numbers only. Never PINs, tokens, transcripts or translations.
public func log(_ event: String, _ fields: [String: Any] = [:]) {
    var f = fields
    f["event"] = event
    f["t"] = (Date().timeIntervalSince1970 * 1000).rounded() / 1000
    FileHandle.standardError.write(jsonData(f) + Data("\n".utf8))
}
