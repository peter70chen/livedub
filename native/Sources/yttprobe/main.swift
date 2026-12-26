// Test client. Uses the shipping client code, minus the UI.
//   yttprobe run    --server FILE --cred FILE [--pin-stdin] --wav FILE --lang en --voice off|taiwan_f|taiwan_m|meijia|qwen|kokoro [--target auto|host] [--out FILE]
//                   [--expect-chain] [--expect-voice] [--allow-late-drop: a drop the trace proves followed the 3 s rule]
//     exit 0: everything finished and is correct; 4: finished with problems; 9: not finished before --limit
//   yttprobe pair   --server FILE --cred FILE --target auto|host   (PIN on stdin)
//   yttprobe browse --server FILE
//   yttprobe tap    --pid N [--mute] [--seconds S]
//   yttprobe audio
import AVFoundation
import ClientCore
import Foundation
import Wire

setvbuf(stdout, nil, _IOLBF, 0)
var args = Array(CommandLine.arguments.dropFirst())
func opt(_ name: String) -> String? { args.firstIndex(of: "--" + name).flatMap { args.indices.contains($0 + 1) ? args[$0 + 1] : nil } }
// Nothing here may outlive its purpose: hard deadline for every command.
let deadline = opt("limit").flatMap(Double.init) ?? 90
DispatchQueue.global().asyncAfter(deadline: .now() + deadline) { FileHandle.standardError.write(Data("probe deadline\n".utf8)); exit(9) }
let command = args.isEmpty ? "help" : args.removeFirst()
func flag(_ name: String) -> Bool { args.contains("--" + name) }
func fail(_ s: String) -> Never { FileHandle.standardError.write(Data((s + "\n").utf8)); exit(1) }

struct FileStore: CredentialStore {
    let url: URL
    func load(server: String) -> Credentials? { (try? Data(contentsOf: url)).flatMap { try? JSONDecoder().decode(Credentials.self, from: $0) } }
    func save(_ c: Credentials?, server: String) {
        try? FileManager.default.removeItem(at: url)
        if let c, let d = try? JSONEncoder().encode(c) {
            FileManager.default.createFile(atPath: url.path, contents: d, attributes: [.posixPermissions: 0o600])
        }
    }
}

func serverInfo() -> ServerInfo {
    guard let path = opt("server"), let d = FileManager.default.contents(atPath: path), let o = jsonObject(d),
          let hash = o["key_hash"] as? String, let port = o["ws_port"] as? Int, let ts = o["tailscale_host"] as? String else { fail("--server client.json") }
    return ServerInfo(keyHash: opt("wrong-key") != nil ? String(repeating: "0", count: 64) : hash, port: UInt16(port), tailscaleHost: ts)
}

@MainActor func session() -> SessionController {
    guard let cred = opt("cred") else { fail("--cred FILE") }
    let info = serverInfo()
    let c = SessionController(connector: Connector(server: info, store: FileStore(url: URL(filePath: cred)),
                                                   deviceName: "yttprobe@" + ProcessInfo.processInfo.hostName))
    var s = SessionSettings()
    s.source = opt("lang") ?? "en"
    guard let voice = Voice(rawValue: opt("voice") ?? "off") else { fail("unknown --voice") }
    s.voice = voice
    if let t = opt("target"), t != "auto" { s.target = .manual(host: t, port: info.port) }
    c.settings = s
    return c
}

switch command {
case "browse":
    Task {
        let t = Date()
        do { print(try await Discovery.find(keyHash: serverInfo().keyHash, timeout: 4).map { "found \($0)" } ?? "not found",
                   String(format: "%.2fs", -t.timeIntervalSinceNow)) } catch { print("error \(error)") }
        exit(0)
    }
    RunLoop.main.run()

case "pair", "run":
    let c = MainActor.assumeIsolated { session() }
    let pin = command == "pair" || flag("pin-stdin") ? readLine().map { String($0.filter(\.isNumber).suffix(8)) } : nil
    let t0 = Uplink.now
    var log: [[String: Any]] = []
    var speechStart = 0.0, check = TraceCheck(), lastEvent = Uplink.now
    MainActor.assumeIsolated {
        var states = ""
        Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { _ in
            MainActor.assumeIsolated {
                let s = "\(c.state)"
                if s != states { states = s; print(String(format: "%7.2f state %@", Uplink.now - t0, s)) }
                switch c.state {
                case .pairing(let m): print("refused: \(m ?? "needs pairing")"); exit(2)
                case .failed(let m): print("failed: \(m)"); exit(3)
                default: break
                }
            }
        }
        if command == "pair" {
            c.onEvent = { type, o in
                if type == "connected" { print("paired via \(o["route"] ?? "?")"); c.stop(); DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { exit(0) } }
            }
            c.start(pin: pin)
            return
        }
        guard let wav = opt("wav") else { fail("--wav FILE") }
        let fixture: FixtureSource
        do { fixture = try FixtureSource(url: URL(filePath: wav)) } catch { fail("\(error)") }
        c.makeSource = { _, _ in speechStart = Uplink.now; return fixture }
        let silent = SilentPlayer()
        c.makePlayer = { _, _, _ in silent }
        c.onEvent = { type, o in
            let now = Uplink.now
            var e = o
            e["t"] = ((now - t0) * 1000).rounded() / 1000
            e["since_start"] = ((now - speechStart) * 1000).rounded() / 1000
            if let end = o["end_us"] as? Double, type == "caption.final" { e["e2e_ms"] = Int((now - speechStart) * 1000 - end / 1000) }
            log.append(e)
            check.event(type, e, at: now - t0)
            if type != "flow.ack" {
                lastEvent = now
                let keys = ["segment", "rev", "replaces", "incomplete", "forced", "e2e_ms", "queue_ms", "asr_ms", "mt_ms", "first_chunk_ms", "samples", "lag_ms", "rate", "reason", "code", "route", "mode", "voice", "text"]
                print(String(format: "%7.2f %@", now - t0, type), keys.compactMap { k in o[k].map { "\(k)=\($0)" } ?? e[k].map { "\(k)=\($0)" } }.joined(separator: " "))
            }
            if type == "session.ready" {
                let over = now + fixture.duration
                Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { timer in
                    MainActor.assumeIsolated {
                        // The recording is over, everything begun is done, and it has stayed quiet.
                        guard Uplink.now > over, check.settled, silent.isIdle, Uplink.now - lastEvent > 2 else { return }
                        timer.invalidate()
                        let problems = check.problems(expectVoice: flag("expect-voice"), expectChain: flag("expect-chain"), allowLateDrop: flag("allow-late-drop"), received: silent.received)
                        print("complete:", check.summary)
                        problems.forEach { print("PROBLEM", $0) }
                        print("rtt_ms", c.rtt.map { Int($0 * 1000) } ?? -1, "underruns", silent.underruns, "route", c.route)
                        if let out = opt("out") {
                            FileManager.default.createFile(atPath: out, contents: try! JSONSerialization.data(withJSONObject: ["events": log, "rtt": c.rtt ?? -1, "route": c.route, "underruns": silent.underruns]))
                        }
                        c.stop()
                        print(problems.isEmpty ? "PASS" : "FAIL")
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { exit(problems.isEmpty ? 0 : 4) }
                    }
                }
            }
        }
        c.start(pin: pin)
    }
    RunLoop.main.run()

case "tap":
    guard let pid = opt("pid").flatMap({ pid_t($0) }) else { fail("--pid N") }
    let ring = StereoRing(frames: 1 << 20), tap = ProcessTap(.safari, mute: flag("mute"), extraPIDs: [pid])
    do {
        let rate = try tap.start(into: [ring])
        print("tap running rate=\(rate) target_playing=\(tap.targetIsPlaying ?? false) mute=\(flag("mute"))")
        Thread.sleep(forTimeInterval: Double(opt("seconds") ?? "3")!)
        var peak: Float = 0
        let n = ring.read(ring.count) { _, l, _ in peak = max(peak, abs(l)) }
        tap.stop()
        print("frames=\(n) peak=\(peak) \(peak > 0 ? "NONZERO" : "ALL ZERO (no permission, or silence)")")
    } catch { fail("tap failed: \(error)") }

case "audio":
    for p in AudioProcess.all() { print("process", p.pid, p.bundleID, p.isPlaying ? "PLAYING" : "-") }
    for d in OutputDevice.all() { print("output", d.name, d.isSpeaker ? "speaker" : "headphones/other") }
    var a = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyTapList, mScope: kAudioObjectPropertyScopeGlobal, mElement: 0), n: UInt32 = 0
    AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &n)
    print("taps in system", n / 4)
    print("default", OutputDevice.systemDefault?.name ?? "none")

default: fail("yttprobe run|pair|browse|tap|audio")
}
