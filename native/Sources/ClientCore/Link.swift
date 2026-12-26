import Foundation
import Network
import Wire

public struct ServerInfo {
    public var keyHash: String, port: UInt16, tailscaleHost: String
    public init(keyHash: String, port: UInt16, tailscaleHost: String) {
        self.keyHash = keyHash; self.port = port; self.tailscaleHost = tailscaleHost
    }
}

public enum LinkError: Error, Equatable {
    case timeout, closed
    case wrongServer                                    // public key mismatch: never offer to continue
    case localNetworkDenied
    case refused(code: String, retryAfter: TimeInterval?)
    case unreachable(String)
}

/// What a session needs from a connection. Tests replay server messages through their own.
public protocol Channel: AnyObject {
    func send(_ object: [String: Any])
    func send(_ frame: Frame)
    func close()
}

/// One TLS WebSocket to the server. Network.framework is used directly: URLSession is subject
/// to ATS, which would refuse the pinned self-signed certificate.
public final class Link: Channel {
    public enum Message { case json([String: Any]), voice(Frame) }

    static let trace = ProcessInfo.processInfo.environment["YTT_TRACE"] != nil

    public let messages: AsyncStream<Message>
    private let feed: AsyncStream<Message>.Continuation
    private let socket: NWConnection
    private let queue = DispatchQueue(label: "link", qos: .userInitiated)
    private var opened: CheckedContinuation<Void, Error>?
    private var mismatch = false
    private var closed = false
    private var missedPongs = 0
    public var onRTT: (TimeInterval) -> Void = { _ in }

    public convenience init(to endpoint: NWEndpoint, keyHash: String) { self.init(endpoint, keyHash: keyHash, token: nil) }

    /// Through a tunnel: the certificate belongs to the name, and the token goes with the request.
    public convenience init(to url: URL, token: String) { self.init(.url(url), keyHash: nil, token: token) }

    private init(_ endpoint: NWEndpoint, keyHash: String?, token: String?) {
        (messages, feed) = AsyncStream.makeStream()
        let tls = NWProtocolTLS.Options()
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        tcp.connectionTimeout = 10
        let params = NWParameters(tls: tls, tcp: tcp)
        if keyHash != nil { (params.defaultProtocolStack.internetProtocol as! NWProtocolIP.Options).version = .v4 }
        let ws = NWProtocolWebSocket.Options(.version13)
        ws.autoReplyPing = true
        ws.maximumMessageSize = 64 * 1024
        ws.setSubprotocols([Proto.subprotocol])
        if let token { ws.setAdditionalHeaders([("Authorization", "Bearer " + token)]) }
        params.defaultProtocolStack.applicationProtocols.insert(ws, at: 0)
        weak var weakSelf: Link?
        sec_protocol_options_set_min_tls_protocol_version(tls.securityProtocolOptions, .TLSv13)
        if let keyHash {
            sec_protocol_options_set_verify_block(tls.securityProtocolOptions, { _, trust, complete in
                let chain = SecTrustCopyCertificateChain(sec_trust_copy_ref(trust).takeRetainedValue()) as? [SecCertificate]
                let ok = chain?.first.flatMap(Wire.keyHash(of:)) == keyHash
                if !ok { weakSelf?.mismatch = true }
                complete(ok)
            }, queue)
        }
        socket = NWConnection(to: endpoint, using: params)
        weakSelf = self
    }

    public func open(timeout: TimeInterval) async throws {
        try await withCheckedThrowingContinuation { c in
            queue.async { [self] in
                opened = c
                socket.stateUpdateHandler = { [weak self] in self?.changed($0) }
                socket.start(queue: queue)
                queue.asyncAfter(deadline: .now() + timeout) { [weak self] in
                    guard let self, opened != nil else { return }
                    finish(.timeout)
                }
            }
        }
    }

    private func changed(_ s: NWConnection.State) {
        if Self.trace { FileHandle.standardError.write(Data("link \(s)\n".utf8)) }
        switch s {
        case .ready:
            opened?.resume()
            opened = nil
            receive()
            ping()
        case .waiting(let e):
            if case .dns(let code) = e, code == DNSServiceErrorType(kDNSServiceErr_PolicyDenied) { finish(.localNetworkDenied) }
            else if mismatch { finish(.wrongServer) }
        case .failed(let e): finish(mismatch ? .wrongServer : .unreachable("\(e)"))
        case .cancelled: finish(.closed)
        default: break
        }
    }

    private func finish(_ e: LinkError) {
        opened?.resume(throwing: e)
        opened = nil
        guard !closed else { return }
        closed = true
        feed.finish()
        socket.cancel()
    }

    public func close() { queue.async { self.finish(.closed) } }

    private func receive() {
        socket.receiveMessage { [weak self] data, context, _, error in
            guard let self, !closed else { return }
            let meta = context?.protocolMetadata(definition: NWProtocolWebSocket.definition) as? NWProtocolWebSocket.Metadata
            guard error == nil, let meta, meta.opcode != .close else { return finish(.closed) }
            if meta.opcode == .text, let data, let o = jsonObject(data) { feed.yield(.json(o)) }
            if meta.opcode == .binary, let data {
                guard let f = try? Frame.decode(data, .down) else { return finish(.closed) }
                feed.yield(.voice(f))
            }
            receive()
        }
    }

    private func write(_ data: Data?, _ meta: NWProtocolWebSocket.Metadata) {
        guard !closed else { return }
        socket.send(content: data, contentContext: .init(identifier: "m", metadata: [meta]), isComplete: true,
                    completion: .contentProcessed { [weak self] in if $0 != nil { self?.finish(.closed) } })
    }

    public func send(_ object: [String: Any]) {
        queue.async { self.write(jsonData(object), .init(opcode: .text)) }
    }

    public func send(_ frame: Frame) {
        queue.async { self.write(frame.encoded(), .init(opcode: .binary)) }
    }

    private func ping() {
        guard !closed else { return }
        guard missedPongs < 3 else { return finish(.timeout) }
        missedPongs += 1
        let meta = NWProtocolWebSocket.Metadata(opcode: .ping), sent = DispatchTime.now()
        meta.setPongHandler(queue) { [weak self] error in
            guard let self, error == nil else { return }
            missedPongs = 0
            onRTT(Double(DispatchTime.now().uptimeNanoseconds - sent.uptimeNanoseconds) / 1e9)
        }
        write(Data("p".utf8), meta)
        queue.asyncAfter(deadline: .now() + 5) { [weak self] in self?.ping() }
    }
}
