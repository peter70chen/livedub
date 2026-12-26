import dnssd
import Foundation
import Wire

/// Announces the service on each approved home interface and nowhere else
/// (not on the VM bridge, not on the tunnel).
final class Bonjour {
    private final class Registration {
        var ref: DNSServiceRef?
        var state = "pending"
    }

    private let name: String, port: UInt16, keyHash: String, queue: DispatchQueue
    private var active: [Interface: Registration] = [:]

    init(name: String, port: UInt16, keyHash: String, queue: DispatchQueue) {
        self.name = name; self.port = port; self.keyHash = keyHash; self.queue = queue
    }

    var status: [String: String] {
        Dictionary(active.map { ($0.key.name, $0.value.state) }, uniquingKeysWith: { a, _ in a })
    }

    func update(_ interfaces: [Interface]) {
        for (i, r) in active where !interfaces.contains(i) || r.state.hasPrefix("error") {
            if let ref = r.ref { DNSServiceRefDeallocate(ref) }
            active[i] = nil
        }
        for i in interfaces where active[i] == nil { active[i] = register(i) }
    }

    private func register(_ i: Interface) -> Registration {
        let r = Registration()
        var txt = Data()
        for pair in ["v=1", "tls=1", "id=\(keyHash.prefix(16))"] {
            txt.append(UInt8(pair.utf8.count)); txt.append(contentsOf: pair.utf8)
        }
        let callback: DNSServiceRegisterReply = { _, _, error, _, _, _, context in
            let r = Unmanaged<Registration>.fromOpaque(context!).takeUnretainedValue()
            r.state = error == kDNSServiceErr_NoError ? "registered"
                : error == kDNSServiceErr_PolicyDenied ? "error: local network permission denied" : "error \(error)"
            log("bonjour", ["state": r.state])
        }
        let error = txt.withUnsafeBytes {
            DNSServiceRegister(&r.ref, 0, i.index, name, Proto.service, "local.", nil, port.bigEndian,
                               UInt16(txt.count), $0.baseAddress, callback, Unmanaged.passUnretained(r).toOpaque())
        }
        if error == kDNSServiceErr_NoError, let ref = r.ref {
            DNSServiceSetDispatchQueue(ref, queue)
        } else {
            r.state = "error \(error)"
        }
        return r
    }
}
