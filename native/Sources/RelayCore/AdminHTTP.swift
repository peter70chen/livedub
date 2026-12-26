import Foundation
import Network
import Wire

/// Loopback-only management: GET /health, /metrics; POST routes need run/admin.token.
final class AdminHTTP {
    typealias Handler = (_ method: String, _ path: String, _ authorized: Bool) -> (Int, String, Data)
    private let listener: NWListener
    private let token: String

    init(port: UInt16, token: String, queue: DispatchQueue, handler: @escaping Handler) throws {
        self.token = token
        let p = NWParameters.tcp
        p.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: .init(rawValue: port)!)
        p.allowLocalEndpointReuse = true
        listener = try NWListener(using: p)
        listener.newConnectionHandler = { c in
            c.start(queue: queue)
            queue.asyncAfter(deadline: .now() + 5) { c.cancel() }
            c.receive(minimumIncompleteLength: 16, maximumLength: 8192) { data, _, _, _ in
                let lines = String(decoding: data ?? Data(), as: UTF8.self).components(separatedBy: "\r\n")
                let request = lines[0].split(separator: " ").map(String.init)
                let headers = Dictionary(lines.dropFirst().compactMap { l -> (String, String)? in
                    guard let i = l.firstIndex(of: ":") else { return nil }
                    return (l[..<i].lowercased(), l[l.index(after: i)...].trimmingCharacters(in: .whitespaces))
                }, uniquingKeysWith: { a, _ in a })
                let host = headers["host"]?.split(separator: ":").first.map(String.init) ?? ""
                var reply = (400, "text/plain", Data("bad request\n".utf8))
                // The Host check stops DNS-rebinding pages from reading this port through a browser.
                if request.count == 3, ["127.0.0.1", "localhost"].contains(host), headers["origin"] == nil {
                    reply = handler(request[0], request[1], constantTimeEqual(headers["x-admin-token"] ?? "", token))
                }
                let head = "HTTP/1.1 \(reply.0) \(reply.0 == 200 ? "OK" : "Error")\r\nContent-Type: \(reply.1); charset=utf-8\r\n"
                    + "Content-Length: \(reply.2.count)\r\nConnection: close\r\n\r\n"
                c.send(content: Data(head.utf8) + reply.2, contentContext: .finalMessage, completion: .contentProcessed { _ in c.cancel() })
            }
        }
        listener.stateUpdateHandler = { if case .failed(let e) = $0 { log("admin_failed", ["error": "\(e)"]); exit(1) } }
        listener.start(queue: queue)
    }
}
