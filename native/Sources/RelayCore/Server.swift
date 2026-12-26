import Foundation
import Network
import Wire

/// Live sessions and theater videos that somebody has open. The Mac stays awake for either.
func viewers(_ stats: [String: Any]) -> Int {
    (stats["active"] as? Int ?? 0) + ((stats["gateway"] as? [String: Any])?["active"] as? Int ?? 0)
}

/// TLS WebSocket front door. Everything here runs on `queue`.
public final class Server {
    static let authTimeout = 60.0, maxConnections = 16, maxPending = 1 << 20

    private final class Peer {
        let id: UInt32, socket: NWConnection, ip: IPv4
        var route: Route, device: Device?, pending = 0
        init(id: UInt32, socket: NWConnection, ip: IPv4, route: Route) {
            self.id = id; self.socket = socket; self.ip = ip; self.route = route
        }
    }

    public let queue = DispatchQueue(label: "relay")
    public let config: Config
    let identity: Identity
    public let pins = PinDesk()
    public let devices: DeviceStore
    private let root: URL
    private let worker: WorkerProcess
    private var listener: NWListener!
    private var listening = false
    private var bonjour: Bonjour!
    private var admin: AdminHTTP!
    private let monitor = NWPathMonitor()
    private var interfaces = Interface.current()
    private var peers: [UInt32: Peer] = [:]
    private var nextID: UInt32 = 1
    private var stats: [String: Any] = [:]
    private var statsAt = Date.distantPast
    private var counters: [String: Int] = [:]
    private var awake: NSObjectProtocol?
    private let startedAt = Date()
    public var onChange: () -> Void = {}

    public init(root: URL) throws {
        self.root = root
        config = try Config.load(root: root)
        identity = try Identity.load(root: root)
        devices = try DeviceStore(url: root.appending(path: "run/devices.json"))
        worker = WorkerProcess(root: root, mt: config.mt, queue: queue)
    }

    public func start() throws {
        let tls = NWProtocolTLS.Options()
        sec_protocol_options_set_local_identity(tls.securityProtocolOptions, identity.identity)
        sec_protocol_options_set_min_tls_protocol_version(tls.securityProtocolOptions, .TLSv13)
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        tcp.enableKeepalive = true
        tcp.keepaliveIdle = 15
        let params = NWParameters(tls: tls, tcp: tcp)
        (params.defaultProtocolStack.internetProtocol as! NWProtocolIP.Options).version = .v4
        params.requiredLocalEndpoint = .hostPort(host: .ipv4(.any), port: .init(rawValue: config.ws_port)!)
        params.allowLocalEndpointReuse = true
        let ws = NWProtocolWebSocket.Options(.version13)
        ws.autoReplyPing = true
        ws.maximumMessageSize = Proto.maxJSON
        ws.setClientRequestHandler(queue) { [weak self] protocols, headers in
            let browser = headers.contains { $0.name.lowercased() == "origin" }
            let ok = protocols.contains(Proto.subprotocol) && !browser
            if !ok { self?.count("handshake_rejected") }
            return .init(status: ok ? .accept : .reject, subprotocol: ok ? Proto.subprotocol : nil)
        }
        params.defaultProtocolStack.applicationProtocols.insert(ws, at: 0)

        listener = try NWListener(using: params)
        listener.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                listening = true
                bonjour.update(config.policy.homeInterfaces(interfaces))
                log("listening", ["port": Int(config.ws_port)])
            case .failed(let e):
                log("listener_failed", ["error": "\(e)"])
                exit(1)                       // launchd restarts us; never move to another port silently
            default: break
            }
        }
        listener.newConnectionHandler = { [weak self] in self?.accept($0) }
        bonjour = Bonjour(name: config.name, port: config.ws_port, keyHash: identity.keyHash, queue: queue)

        let token = try String(contentsOf: root.appending(path: "run/admin.token"), encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        admin = try AdminHTTP(port: config.admin_port, token: token, queue: queue) { [weak self] in
            self?.admin($0, $1, $2) ?? (503, "text/plain", Data())
        }
        worker.onMessage = { [weak self] in self?.fromWorker($0) }
        worker.onExit = { [weak self] in
            guard let self else { return }
            stats = [:]
            Array(peers.values).forEach { self.drop($0, notifyWorker: false) }
        }
        worker.onStart = { [weak self] in self?.tellDevices() }
        queue.async { self.worker.start() }
        monitor.pathUpdateHandler = { [weak self] _ in self?.networkChanged() }
        monitor.start(queue: queue)
        listener.start(queue: queue)
    }

    public func stop() {
        worker.stop()
        listener.cancel()
    }

    private func networkChanged() {
        interfaces = Interface.current()
        if listening { bonjour.update(config.policy.homeInterfaces(interfaces)) }
        for p in peers.values where config.policy.route(peer: p.ip, local: nil, interfaces: interfaces) == nil { drop(p) }
    }

    /// Browser sessions opened from a paired device end when that device is removed.
    private func tellDevices() {
        worker.send(.init(0, .json, jsonData(["type": "devices", "ids": devices.devices.map(\.id)])))
    }

    private func count(_ key: String) { counters[key, default: 0] += 1 }

    // MARK: connections

    private func accept(_ c: NWConnection) {
        // Checked before start(): a refused peer never gets a TLS handshake.
        guard case .hostPort(host: .ipv4(let address), _) = c.endpoint,
              let ip = IPv4(raw: address.rawValue.reduce(0) { $0 << 8 | UInt32($1) }) as IPv4?,
              let route = config.policy.route(peer: ip, local: nil, interfaces: interfaces),
              peers.count < Self.maxConnections else {
            count("source_rejected")
            c.cancel()
            return
        }
        let p = Peer(id: nextID, socket: c, ip: ip, route: route)
        nextID &+= 1
        peers[p.id] = p
        c.stateUpdateHandler = { [weak self, weak p] state in
            guard let self, let p else { return }
            switch state {
            case .ready:
                // After a rejected upgrade Network.framework answers 400 but still reports .ready.
                let ws = p.socket.metadata(definition: NWProtocolWebSocket.definition) as? NWProtocolWebSocket.Metadata
                guard ws?.selectedSubprotocol == Proto.subprotocol else { return drop(p) }
                var local: IPv4?
                if case .hostPort(host: .ipv4(let a), _)? = p.socket.currentPath?.localEndpoint {
                    local = IPv4(raw: a.rawValue.reduce(0) { $0 << 8 | UInt32($1) })
                }
                guard let local, config.policy.route(peer: ip, local: local, interfaces: interfaces) == route else {
                    count("source_rejected")
                    return drop(p)
                }
                send(p, ["type": "auth.required", "v": 1, "name": config.name])
                receive(p)
            case .failed, .cancelled: drop(p)
            default: break
            }
        }
        c.start(queue: queue)
        queue.asyncAfter(deadline: .now() + Self.authTimeout) { [weak self, weak p] in
            if let self, let p, p.device == nil { drop(p) }
        }
    }

    private func drop(_ p: Peer, notifyWorker: Bool = true) {
        guard peers.removeValue(forKey: p.id) != nil else { return }
        if p.device != nil, notifyWorker { worker.send(.init(p.id, .close)) }
        p.socket.cancel()
        onChange()
    }

    private func receive(_ p: Peer) {
        p.socket.receiveMessage { [weak self, weak p] data, context, _, error in
            guard let self, let p, peers[p.id] != nil else { return }
            let meta = context?.protocolMetadata(definition: NWProtocolWebSocket.definition) as? NWProtocolWebSocket.Metadata
            guard error == nil, let meta else { return drop(p) }
            switch meta.opcode {
            case .text:
                if let data { p.device == nil ? authenticate(p, data) : worker.send(.init(p.id, .json, data)) }
            case .binary:
                guard p.device != nil, let data else { return drop(p) }
                worker.send(.init(p.id, .binary, data))
            case .close: return drop(p)
            default: break
            }
            receive(p)
        }
    }

    private func send(_ p: Peer, _ object: [String: Any], thenDrop: Bool = false) {
        send(p, jsonData(object), .text, thenDrop: thenDrop)
    }

    private func send(_ p: Peer, _ data: Data, _ opcode: NWProtocolWebSocket.Opcode, thenDrop: Bool = false) {
        p.pending += data.count
        guard p.pending <= Self.maxPending else {          // reads too slowly: only this one goes
            count("slow_client")
            return drop(p)
        }
        let context = NWConnection.ContentContext(identifier: "m", metadata: [NWProtocolWebSocket.Metadata(opcode: opcode)])
        p.socket.send(content: data, contentContext: context, isComplete: true, completion: .contentProcessed { [weak self, weak p] error in
            guard let self, let p else { return }
            p.pending -= data.count
            if error != nil || thenDrop { drop(p) }
        })
    }

    private func authenticate(_ p: Peer, _ data: Data) {
        guard let m = jsonObject(data), let type = m["type"] as? String else { return drop(p) }
        switch type {
        case "auth.token":
            guard let id = m["device_id"] as? String, let token = m["token"] as? String,
                  let device = devices.authenticate(id: id, token: token) else {
                count("token_rejected")
                return send(p, ["type": "error", "code": "invalid_token", "retryable": false], thenDrop: true)
            }
            admit(p, device, token: nil)
        case "auth.pin":
            switch pins.check(m["pin"] as? String ?? "", from: p.ip) {
            case .accepted:
                guard let (device, token) = try? devices.add(name: m["device_name"] as? String ?? "") else { return drop(p) }
                count("paired")
                admit(p, device, token: token)
            case .limited(let wait):
                count("pin_limited")
                send(p, ["type": "error", "code": "rate_limited", "retryable": true, "retry_after_ms": Int(wait * 1000)], thenDrop: true)
            case .wrong, .noPinActive:                     // same answer: do not reveal whether a PIN is active
                count("pin_rejected")
                send(p, ["type": "error", "code": "invalid_pin", "retryable": false], thenDrop: true)
            }
        default: drop(p)
        }
    }

    private func admit(_ p: Peer, _ device: Device, token: String?) {
        p.device = device
        var ok: [String: Any] = ["type": "auth.ok", "device_id": device.id, "route": p.route.rawValue]
        ok["token"] = token
        send(p, ok)
        worker.send(.init(p.id, .open, jsonData(["route": p.route.rawValue, "device": device.id, "name": device.name])))
        log("connected", ["conn": Int(p.id), "route": p.route.rawValue])
        onChange()
    }

    private func fromWorker(_ m: PipeMessage) {
        if m.connection == 0 {
            stats = jsonObject(m.body) ?? [:]
            statsAt = Date()
            let active = viewers(stats)
            if active > 0, awake == nil {                  // only while someone is watching
                awake = ProcessInfo.processInfo.beginActivity(options: [.userInitiated, .idleSystemSleepDisabled], reason: "翻譯進行中")
            } else if active == 0, let a = awake {
                ProcessInfo.processInfo.endActivity(a)
                awake = nil
            }
            onChange()
            return
        }
        guard let p = peers[m.connection] else { return }
        switch m.kind {
        case .json: send(p, m.body, .text)
        case .binary: send(p, m.body, .binary)
        case .close:                                       // let queued messages leave first
            queue.asyncAfter(deadline: .now() + 0.3) { [weak self, weak p] in if let self, let p { drop(p, notifyWorker: false) } }
        case .open: break
        }
    }

    // MARK: management

    public func revoke(_ id: String) -> Bool {
        guard (try? devices.revoke(id)) == true else { return false }
        peers.values.filter { $0.device?.id == id }.forEach { drop($0) }
        tellDevices()
        return true
    }

    public var health: [String: Any] {
        let fresh = Date().timeIntervalSince(statsAt) < 10
        let ok = stats["worker"] as? String == "ok" && fresh
        let announced = bonjour?.status ?? [:]
        let ready = listening && ok
        return ["status": !ready ? (Date().timeIntervalSince(startedAt) < 60 ? "starting" : "unavailable")
                    : announced.values.allSatisfy { $0 == "registered" } && !announced.isEmpty ? "ready" : "degraded",
                "ok": ready, "listening": listening, "bonjour": announced,
                "tailnet": interfaces.contains { $0.name.hasPrefix("utun") && PeerPolicy.cgnat.contains($0.address) },
                "worker_pid": Int(worker.pid ?? 0), "worker_restarts": max(0, worker.restarts),
                "connections": peers.count, "paired_devices": devices.devices.count, "stats": stats]
    }

    private func metrics() -> String {
        var out: [String] = []
        func walk(_ prefix: String, _ v: Any) {
            switch v {
            case let d as [String: Any]: d.sorted { $0.key < $1.key }.forEach { walk(prefix + "_" + $0.key, $0.value) }
            case let n as NSNumber: out.append("\(prefix) \(n)")
            default: break
            }
        }
        walk("ytt", health.filter { $0.key != "bonjour" })
        walk("ytt_relay", counters)
        return out.joined(separator: "\n") + "\n"
    }

    private func admin(_ method: String, _ path: String, _ authorized: Bool) -> (Int, String, Data) {
        func json(_ code: Int, _ o: [String: Any]) -> (Int, String, Data) { (code, "application/json", jsonData(o) + Data("\n".utf8)) }
        switch (method, path) {
        case ("GET", "/health"): let h = health; return json(h["ok"] as! Bool ? 200 : 503, h)
        case ("GET", "/metrics"): return (200, "text/plain", Data(metrics().utf8))
        default: break
        }
        guard authorized else { return json(403, ["error": "forbidden"]) }
        let iso = ISO8601DateFormatter()
        switch (method, path) {
        case ("POST", "/pair"):
            let pin = pins.issue()
            log("pin_issued")
            return json(200, ["pin": pin, "expires": iso.string(from: pins.expires!)])
        case ("GET", "/devices"):
            return json(200, ["devices": devices.devices.map {
                ["id": $0.id, "name": $0.name, "created": iso.string(from: $0.created), "last_used": iso.string(from: $0.lastUsed)] }])
        case ("POST", _) where path.hasPrefix("/revoke/"):
            return revoke(String(path.dropFirst(8))) ? json(200, ["revoked": true]) : json(404, ["error": "unknown device"])
        default: return json(404, ["error": "not found"])
        }
    }
}
