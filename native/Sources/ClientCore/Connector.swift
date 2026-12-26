import Foundation
import Network
import Wire

public enum Target: Equatable { case automatic, manual(host: String, port: UInt16), remote(RemoteEndpoint) }

public struct Credentials: Codable, Equatable {
    public var deviceID: String, token: String
    public init(deviceID: String, token: String) { self.deviceID = deviceID; self.token = token }
}

public protocol CredentialStore {
    func load(server: String) -> Credentials?
    func save(_ c: Credentials?, server: String)
}

/// Finds the server on the home network. Matches on the pinned key, so the MBP counts once
/// even though it is announced on two subnets, and other machines are ignored.
public enum Discovery {
    public static func find(keyHash: String, timeout: TimeInterval) async throws -> NWEndpoint? {
        let queue = DispatchQueue(label: "browse")
        let params = NWParameters()
        params.includePeerToPeer = false
        let browser = NWBrowser(for: .bonjourWithTXTRecord(type: Proto.service, domain: "local."), using: params)
        defer { browser.cancel() }
        return try await withCheckedThrowingContinuation { c in
            nonisolated(unsafe) var done = false                // only touched on `queue`
            @Sendable func finish(_ r: Result<NWEndpoint?, Error>) {
                if !done { done = true; c.resume(with: r) }
            }
            browser.browseResultsChangedHandler = { results, _ in
                for r in results {
                    if case .bonjour(let txt) = r.metadata, txt["v"] == "1", let id = txt["id"], !id.isEmpty, keyHash.hasPrefix(id) {
                        return finish(.success(r.endpoint))
                    }
                }
            }
            browser.stateUpdateHandler = { state in
                switch state {
                case .waiting(.dns(let code)) where code == DNSServiceErrorType(kDNSServiceErr_PolicyDenied):
                    finish(.failure(LinkError.localNetworkDenied))
                case .failed(let e): finish(.failure(LinkError.unreachable("\(e)")))
                default: break
                }
            }
            browser.start(queue: queue)
            queue.asyncAfter(deadline: .now() + timeout) { finish(.success(nil)) }
        }
    }
}

public struct Connected {
    public let link: Link
    public var iterator: AsyncStream<Link.Message>.AsyncIterator
    public let route: String, host: String
}

public struct Connector {
    public var server: ServerInfo, store: CredentialStore, deviceName: String
    public var progress: (String) -> Void = { _ in }

    public init(server: ServerInfo, store: CredentialStore, deviceName: String) {
        self.server = server; self.store = store; self.deviceName = deviceName
    }

    /// Bonjour, then Tailscale; or only the address typed in by hand. Another path is tried
    /// solely because a path is unreachable, never to get around a refusal.
    public func connect(_ target: Target, pin: String?) async throws -> Connected {
        if case .remote(let r) = target { return try await remote(r, invite: pin) }
        if case .manual(let host, let port) = target {
            return try await attempt(Self.endpoint(host, port), host, timeout: 5, pin: pin)
        }
        var denied = false
        progress("正在搜尋區網…")
        do {
            if let endpoint = try await Discovery.find(keyHash: server.keyHash, timeout: 3) {
                do { return try await attempt(endpoint, "家中網路", timeout: 3, pin: pin) } catch LinkError.timeout {
                } catch LinkError.unreachable { } catch LinkError.closed { }
            }
        } catch LinkError.localNetworkDenied { denied = true } catch LinkError.unreachable { }
        progress(denied ? "沒有區域網路權限，改用 Tailscale…" : "區網找不到伺服器，改用 Tailscale…")
        do {
            return try await attempt(Self.endpoint(server.tailscaleHost, server.port),
                                     server.tailscaleHost, timeout: 5, pin: pin)
        } catch let e as LinkError {
            switch e {
            case .timeout, .unreachable, .closed: throw denied ? LinkError.localNetworkDenied : e
            default: throw e
            }
        }
    }

    /// A WebSocket to `.hostPort` with an IP literal fails with ECONNABORTED on macOS 27.2;
    /// the URL form works for addresses and names alike.
    static func endpoint(_ host: String, _ port: UInt16) throws -> NWEndpoint {
        var c = URLComponents()
        (c.scheme, c.host, c.port, c.path) = ("wss", host.trimmingCharacters(in: .whitespaces), Int(port), "/")
        guard let url = c.url, c.host?.isEmpty == false else { throw LinkError.unreachable("bad address") }
        return .url(url)
    }

    private func attempt(_ endpoint: NWEndpoint, _ host: String, timeout: TimeInterval, pin: String?) async throws -> Connected {
        let link = Link(to: endpoint, keyHash: server.keyHash)
        try await link.open(timeout: timeout)
        let watchdog = Task { try await Task.sleep(for: .seconds(10)); link.close() }
        defer { watchdog.cancel() }
        var it = link.messages.makeAsyncIterator()
        guard case .json(let hello)? = await it.next(), hello["type"] as? String == "auth.required", hello["v"] as? Int == 1 else {
            link.close()
            throw LinkError.closed
        }
        if let pin {
            link.send(["type": "auth.pin", "pin": pin, "device_name": deviceName])
        } else if let c = store.load(server: server.keyHash) {
            link.send(["type": "auth.token", "device_id": c.deviceID, "token": c.token])
        } else {
            link.close()
            throw LinkError.refused(code: "pairing_required", retryAfter: nil)
        }
        guard case .json(let reply)? = await it.next() else { throw LinkError.closed }
        guard reply["type"] as? String == "auth.ok" else {
            link.close()
            let code = reply["code"] as? String ?? "refused"
            if code == "invalid_token" { store.save(nil, server: server.keyHash) }
            throw LinkError.refused(code: code, retryAfter: (reply["retry_after_ms"] as? Double).map { $0 / 1000 })
        }
        if let token = reply["token"] as? String, let id = reply["device_id"] as? String {
            store.save(Credentials(deviceID: id, token: token), server: server.keyHash)
        }
        return Connected(link: link, iterator: it, route: reply["route"] as? String ?? "?", host: host)
    }
}

/// Token in the login keychain, readable only by this app's signature.
public struct KeychainStore: CredentialStore {
    public init() {}
    private func query(_ server: String) -> [CFString: Any] {
        [kSecClass: kSecClassGenericPassword, kSecAttrService: (Bundle.main.bundleIdentifier ?? "org.livedub.LiveDub") + ".device", kSecAttrAccount: server]
    }
    public func load(server: String) -> Credentials? {
        var q = query(server), out: CFTypeRef?
        q[kSecReturnData] = true
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data else { return nil }
        return try? JSONDecoder().decode(Credentials.self, from: d)
    }
    public func save(_ c: Credentials?, server: String) {
        SecItemDelete(query(server) as CFDictionary)
        guard let c, let d = try? JSONEncoder().encode(c) else { return }
        var q = query(server)
        q[kSecValueData] = d
        q[kSecAttrLabel] = "LiveDub 裝置金鑰"
        SecItemAdd(q as CFDictionary, nil)
    }
}
