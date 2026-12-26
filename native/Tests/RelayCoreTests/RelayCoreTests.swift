import Wire
import XCTest
@testable import RelayCore

final class WireTests: XCTestCase {
    func testSharedVectors() throws {
        let url = URL(filePath: #filePath).deletingLastPathComponent().appending(path: "../../../protocol/v1/vectors.json")
        let vectors = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as! [[String: Any]]
        XCTAssertGreaterThan(vectors.count, 8)
        for v in vectors {
            let hex = (v["header"] as! String).replacingOccurrences(of: " ", with: "")
            var d = Data(stride(from: 0, to: hex.count, by: 2).map {
                UInt8(hex.dropFirst($0).prefix(2), radix: 16)! })
            d.append(Data(count: v["payload_len"] as! Int))
            let dir = Frame.Direction(rawValue: UInt8(v["direction"] as! Int))!
            if v["valid"] as! Bool {
                let f = try Frame.decode(d, dir)
                XCTAssertEqual([Int(f.epoch), Int(f.segment), Int(f.seq), Int(f.ptsMicros)], v["fields"] as! [Int])
                XCTAssertEqual(f.encoded(), d)
            } else {
                XCTAssertThrowsError(try Frame.decode(d, dir), v["name"] as! String)
            }
        }
    }

    func testPipeSurvivesAnyFragmentation() throws {
        let all = [PipeMessage(1, .open, Data("{}".utf8)), PipeMessage(7, .binary, Data(count: 664)), PipeMessage(1, .close)]
        let bytes = all.reduce(Data()) { $0 + $1.encoded() }
        for size in [1, 3, 9, 100, bytes.count] {
            var p = PipeParser(), got: [PipeMessage] = []
            for i in stride(from: 0, to: bytes.count, by: size) { got += try p.feed(bytes[i..<min(i + size, bytes.count)]) }
            XCTAssertEqual(got, all)
        }
        var p = PipeParser()
        XCTAssertThrowsError(try p.feed(Data([0xff, 0xff, 0xff, 0xff])))
    }
}

final class PolicyTests: XCTestCase {
    func i(_ n: String, _ a: String, _ c: String) -> Interface { .init(name: n, index: 1, address: IPv4(a)!, subnet: CIDR(c)!) }
    lazy var ifs = [i("lo0", "127.0.0.1", "127.0.0.0/8"), i("en8", "192.168.1.10", "192.168.1.0/24"),
                    i("en0", "192.168.100.10", "192.168.100.0/24"), i("bridge100", "192.168.64.1", "192.168.64.0/24"),
                    i("utun4", "100.64.0.10", "100.64.0.10/32")]
    let policy = PeerPolicy(lan: [CIDR("192.168.1.0/24")!, CIDR("192.168.100.0/24")!],
                            tailnetPeers: [IPv4("100.64.0.20")!])

    func testRoutes() {
        for (peer, want) in [("127.0.0.1", Route.loopback), ("192.168.1.20", .lan), ("192.168.100.20", .lan),
                             ("100.64.0.20", .tailscale), ("100.64.0.10", .tailscale),
                             ("192.168.64.2", nil), ("192.168.2.1", nil), ("192.168.0.255", nil), ("10.0.0.5", nil),
                             ("100.64.0.30", nil), ("100.63.255.255", nil), ("100.128.0.0", nil), ("8.8.8.8", nil)] {
            XCTAssertEqual(policy.route(peer: IPv4(peer)!, local: nil, interfaces: ifs), want, peer)
        }
    }

    func testLocalAddressMustMatchThePath() {
        XCTAssertNil(policy.route(peer: IPv4("100.64.0.20")!, local: IPv4("192.168.1.10"), interfaces: ifs))
        XCTAssertEqual(policy.route(peer: IPv4("192.168.1.20")!, local: IPv4("192.168.1.10"), interfaces: ifs), .lan)
        XCTAssertNil(policy.route(peer: IPv4("192.168.1.20")!, local: IPv4("192.168.64.1"), interfaces: ifs))
    }

    func testAwayFromHomeOrWithoutTunnelNothingIsTrusted() {
        let cafe = [i("en0", "192.168.7.20", "192.168.7.0/24")]
        XCTAssertNil(policy.route(peer: IPv4("192.168.7.21")!, local: nil, interfaces: cafe))
        XCTAssertNil(policy.route(peer: IPv4("192.168.1.20")!, local: nil, interfaces: cafe))
        XCTAssertNil(policy.route(peer: IPv4("100.64.0.20")!, local: nil, interfaces: cafe))
        XCTAssertEqual(policy.homeInterfaces(ifs).map(\.name), ["en8", "en0"])
    }
}

final class AuthTests: XCTestCase {
    var now = Date(timeIntervalSince1970: 1_000_000)
    lazy var desk = PinDesk { self.now }
    let a = IPv4("192.168.1.10")!

    func testPinLifecycle() {
        XCTAssertEqual(desk.check("00000000", from: a), .noPinActive)
        let pin = desk.issue()
        XCTAssertEqual(pin.count, 8)
        XCTAssertEqual(desk.check(pin, from: a), .accepted)
        now += PinDesk.lifetime + 1
        XCTAssertEqual(desk.check(pin, from: a), .noPinActive)
    }

    func testPeerCooldownDoesNotAffectOthers() {
        let pin = desk.issue(), wrong = pin == "00000000" ? "00000001" : "00000000"
        for _ in 0..<5 { XCTAssertEqual(desk.check(wrong, from: a), .wrong) }
        guard case .limited = desk.check(pin, from: a) else { return XCTFail("should be limited") }
        XCTAssertEqual(desk.check(pin, from: IPv4("192.168.1.11")!), .accepted)
        now += 301
        XCTAssertEqual(desk.check(pin, from: a), .accepted)
    }

    func testGlobalLimit() {
        let pin = desk.issue(), wrong = pin == "00000000" ? "00000001" : "00000000"
        for n in 0..<30 { XCTAssertEqual(desk.check(wrong, from: IPv4(raw: 0xC0A80100 + UInt32(n / 5))), .wrong) }
        guard case .limited = desk.check(pin, from: IPv4("192.168.1.200")!) else { return XCTFail() }
        now += 61
        XCTAssertEqual(desk.check(pin, from: IPv4("192.168.1.200")!), .accepted)
    }

    func testDeviceTokens() throws {
        let url = FileManager.default.temporaryDirectory.appending(path: "ytt-\(randomHex(4)).json")
        defer { try? FileManager.default.removeItem(at: url) }
        let store = try DeviceStore(url: url)
        let (d, token) = try store.add(name: "Home\nMac")
        XCTAssertEqual(d.name, "HomeMac")
        XCTAssertEqual(token.count, 64)
        XCTAssertFalse(try String(contentsOf: url, encoding: .utf8).contains(token))
        XCTAssertEqual(try FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? Int, 0o600)
        let reopened = try DeviceStore(url: url)
        XCTAssertNotNil(reopened.authenticate(id: d.id, token: token))
        XCTAssertNil(reopened.authenticate(id: d.id, token: randomHex(32)))
        XCTAssertTrue(try reopened.revoke(d.id))
        XCTAssertNil(reopened.authenticate(id: d.id, token: token))
    }
}

final class GuardNoteTests: XCTestCase {
    /// The worker sends one reason per voice; reading it as a single string showed nothing.
    func testReasonPerVoiceIsShown() throws {
        func note(_ json: String) throws -> String? {
            guardNote(try JSONSerialization.jsonObject(with: Data(json.utf8)) as! [String: Any])
        }
        XCTAssertNil(try note(#"{"voice_guard": {"kokoro": null, "qwen": null}}"#))
        XCTAssertEqual(try note(#"{"voice_guard": {"kokoro": "qwen_busy", "qwen": "qwen_busy"}}"#), "Qwen 生成中，口譯暫停（只給字幕）")
        XCTAssertEqual(try note(#"{"voice_guard": {"kokoro": null, "qwen": "memory"}}"#), "記憶體吃緊，自然語音暫停（美佳可用）")
        XCTAssertEqual(try note(#"{"voice_guard": {"kokoro": "second_vm", "qwen": "second_vm"}}"#), "第二台虛擬機執行中，口譯暫停（只給字幕）")
        XCTAssertNil(try note("{}"))
    }
}

final class AwakeTests: XCTestCase {
    func testTheaterAloneKeepsTheMacAwake() throws {
        func count(_ json: String) throws -> Int { viewers(try JSONSerialization.jsonObject(with: Data(json.utf8)) as! [String: Any]) }
        XCTAssertEqual(try count(#"{"active": 0, "gateway": {"active": 1, "jobs": 3}}"#), 1)
        XCTAssertEqual(try count(#"{"active": 2, "gateway": "off"}"#), 2)
        XCTAssertEqual(try count(#"{"active": 0, "gateway": {"active": 0, "jobs": 3}}"#), 0)     // nobody has them open
        XCTAssertEqual(try count("{}"), 0)
    }
}
