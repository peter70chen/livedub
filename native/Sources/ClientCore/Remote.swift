import Foundation
import Wire

/// `LD-XXXX-XXXX`, optionally with the server it belongs to: `LD-XXXX-XXXX@dub.example.com`.
public struct InviteCode: Equatable {
    public let code: String, host: String?

    private static let pattern = try! NSRegularExpression(
        pattern: #"(?<![A-Z0-9-])LD-([0-9A-Z]{4})-([0-9A-Z]{4})(?![A-Z0-9-])(?:@((?:[A-Z0-9-]+\.)+[A-Z]{2,}(?::[0-9]{1,5})?))?"#,
        options: .caseInsensitive)

    /// The first code in a text, e.g. a whole chat message on the clipboard.
    public static func find(in text: String) -> InviteCode? {
        let s = String(text.prefix(4096)), all = NSRange(s.startIndex..., in: s)
        for m in pattern.matches(in: s, range: all) {
            func part(_ i: Int) -> String? { Range(m.range(at: i), in: s).map { String(s[$0]) } }
            // Crockford Base32: O is read as 0, I and L as 1; U does not exist.
            let body = (part(1)! + part(2)!).uppercased().map { ["O": "0", "I": "1", "L": "1"][$0] ?? $0 }
            guard !body.contains("U") else { continue }
            return InviteCode(code: "LD-\(String(body.prefix(4)))-\(String(body.suffix(4)))", host: part(3)?.lowercased())
        }
        return nil
    }
}

/// A LiveDub server behind a public or tailnet name. The certificate is checked the normal way.
public struct RemoteEndpoint: Equatable {
    public let host: String, port: Int?

    /// `wss://`, `https://`, or nothing in front. Unencrypted addresses are refused.
    public init?(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let c = URLComponents(string: t.contains("://") ? t : "https://" + t), ["https", "wss"].contains(c.scheme?.lowercased()),
              c.user == nil, c.password == nil, let h = c.host?.lowercased(), h.contains("."), !h.hasSuffix("."),
              c.port.map({ (1...65535).contains($0) }) ?? true else { return nil }
        host = h
        port = c.port == 443 ? nil : c.port
    }

    public static func isURL(_ text: String) -> Bool { text.contains("://") }

    public var name: String { host + (port.map { ":\($0)" } ?? "") }
    public var base: String { "https://" + name }
    public var socket: URL { URL(string: "wss://\(name)/ws/translate")! }
    public func api(_ path: String) -> URL { URL(string: "\(base)/api/v1/\(path)")! }
    /// Under which name its token is in the keychain.
    var account: String { "remote:" + name }
}

public enum YouTubeLink {
    /// The id of the video, from an address or a text with one in it.
    public static func videoID(in text: String) -> String? {
        for word in text.split(whereSeparator: \.isWhitespace) {
            let w = String(word)
            guard let c = URLComponents(string: w.contains("://") ? w : "https://" + w), let host = c.host?.lowercased() else { continue }
            let parts = c.path.split(separator: "/").map(String.init)
            var id: String?
            if host == "youtu.be" { id = parts.first } else if host == "youtube.com" || host.hasSuffix(".youtube.com") {
                if parts.first == "watch" { id = c.queryItems?.first { $0.name == "v" }?.value }
                else if parts.count > 1, ["shorts", "live", "embed"].contains(parts[0]) { id = parts[1] }
            }
            if let id, id.count == 11, id.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_") }) { return id }
        }
        return nil
    }
}

extension Connector {
    /// An invite code is exchanged once; afterwards the token in the keychain is enough.
    func remote(_ r: RemoteEndpoint, invite: String?) async throws -> Connected {
        progress("正在連線到 \(r.name)…")
        if let invite {
            let o = try await call(r, "pair", token: nil, body: ["invite_code": invite, "device_label": deviceName])
            guard let token = o["device_token"] as? String else { throw LinkError.unreachable("no token") }
            store.save(Credentials(deviceID: r.name, token: token), server: r.account)
        }
        guard let c = store.load(server: r.account) else { throw LinkError.refused(code: "invite_required", retryAfter: nil) }
        do { _ = try await call(r, "me", token: c.token, body: nil) } catch LinkError.refused(let code, let wait) {
            if code == "unauthorized" { store.save(nil, server: r.account) }
            throw LinkError.refused(code: code == "unauthorized" ? "invite_ended" : code, retryAfter: wait)
        }
        let link = Link(to: r.socket, token: c.token)
        try await link.open(timeout: 10)
        var it = link.messages.makeAsyncIterator()
        guard case .json(let hello)? = await it.next(), hello["type"] as? String == "auth.ok" else { link.close(); throw LinkError.closed }
        return Connected(link: link, iterator: it, route: "remote", host: r.name)
    }

    private func call(_ r: RemoteEndpoint, _ path: String, token: String?, body: [String: Any]?) async throws -> [String: Any] {
        var q = URLRequest(url: r.api(path), cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        if let token { q.setValue("Bearer " + token, forHTTPHeaderField: "Authorization") }
        if let body {
            q.httpMethod = "POST"
            q.setValue("application/json", forHTTPHeaderField: "Content-Type")
            q.httpBody = jsonData(body)
        }
        let s = URLSession(configuration: .ephemeral)
        defer { s.finishTasksAndInvalidate() }
        let reply: (Data, URLResponse)
        do { reply = try await s.data(for: q) } catch { throw LinkError.unreachable("\((error as NSError).code)") }
        let status = (reply.1 as? HTTPURLResponse)?.statusCode ?? 0, o = jsonObject(reply.0) ?? [:]
        if status == 200 { return o }
        guard let code = o["error"] as? String else { throw LinkError.unreachable("HTTP \(status)") }    // the tunnel answered, not LiveDub
        let wait = o["retry_after_ms"] as? Double ?? 0
        throw LinkError.refused(code: code, retryAfter: wait > 0 ? wait / 1000 : nil)
    }

    /// Forgets the token of a server that has ended our access.
    func forget(_ target: Target) {
        if case .remote(let r) = target { store.save(nil, server: r.account) }
    }

    /// Address of the theater in the browser, signed in already. Uses a short connection of its own.
    public func theater(_ target: Target, video: String) async throws -> URL {
        var c = try await connect(target, pin: nil)
        let link = c.link, watchdog = Task { try await Task.sleep(for: .seconds(8)); link.close() }
        defer { watchdog.cancel(); link.close() }
        link.send(["type": "theater.link", "url": "https://youtu.be/" + video])
        while let m = await c.iterator.next() {
            guard case .json(let o) = m else { continue }
            if o["type"] as? String == "theater.link", let s = o["url"] as? String, let url = URL(string: s),
               url.scheme == "https" || url.host() == "127.0.0.1" { return url }
            if o["type"] as? String == "theater.link" { throw LinkError.refused(code: o["code"] as? String ?? "theater_unavailable", retryAfter: nil) }
            if o["type"] as? String == "error" { break }             // a server from before there was a theater
        }
        throw LinkError.refused(code: "theater_unavailable", retryAfter: nil)
    }
}
