import XCTest
@testable import ClientCore

final class RemoteTests: XCTestCase {
    func testInviteCodeIsFoundInAMessage() {
        let full = InviteCode.find(in: "給你 LiveDub 邀請碼：LD-7K9P-X4M2@dub.example.com，7 天內有效")
        XCTAssertEqual(full, InviteCode(code: "LD-7K9P-X4M2", host: "dub.example.com"))
        XCTAssertEqual(InviteCode.find(in: "  LD-7K9P-X4M2\n"), InviteCode(code: "LD-7K9P-X4M2", host: nil))
        XCTAssertEqual(InviteCode.find(in: "ld-oil0-abcd")?.code, "LD-0110-ABCD")
        XCTAssertEqual(InviteCode.find(in: "LD-7K9P-X4M2@node.tailnet.ts.net:8443")?.host, "node.tailnet.ts.net:8443")
    }

    func testOtherClipboardTextIsLeftAlone() {
        for text in ["", "hello", "LD-7K9P", "LD-7K9P-X4M", "LD-7K9P-X4M22", "XLD-7K9P-X4M2", "LD-UUUU-AAAA", "12345678", "LD-7K9P-X4M2-9999"] {
            XCTAssertNil(InviteCode.find(in: text), text)
        }
    }

    func testRemoteEndpoint() throws {
        for text in ["wss://dub.example.com", "https://DUB.example.com/", "dub.example.com", " https://dub.example.com:443/theater "] {
            XCTAssertEqual(RemoteEndpoint(text)?.base, "https://dub.example.com", text)
        }
        let r = try XCTUnwrap(RemoteEndpoint("wss://node.tailnet.ts.net:8443/ws/translate"))
        XCTAssertEqual(r.socket.absoluteString, "wss://node.tailnet.ts.net:8443/ws/translate")
        XCTAssertEqual(r.api("pair").absoluteString, "https://node.tailnet.ts.net:8443/api/v1/pair")
        for text in ["ws://dub.example.com", "http://dub.example.com", "https://user:pw@dub.example.com", "https://", "ftp://a.b", "localhost", "https://a.b:99999"] {
            XCTAssertNil(RemoteEndpoint(text), text)
        }
    }

    func testYouTubeLinks() {
        for text in ["https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=3s", "https://youtu.be/dQw4w9WgXcQ?si=x", "看看這部 https://youtube.com/shorts/dQw4w9WgXcQ",
                     "m.youtube.com/watch?app=desktop&v=dQw4w9WgXcQ"] {
            XCTAssertEqual(YouTubeLink.videoID(in: text), "dQw4w9WgXcQ", text)
        }
        for text in ["https://www.youtube.com/", "https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ", "https://example.com/watch?v=dQw4w9WgXcQ",
                     "https://youtu.be/short", "https://notyoutube.com/watch?v=dQw4w9WgXcQ"] {
            XCTAssertNil(YouTubeLink.videoID(in: text), text)
        }
    }
}
