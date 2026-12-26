import Foundation
import Wire

/// Invitations are kept by the worker's gateway. Its management socket is a file only this user can open, so
/// nothing that comes through a tunnel can reach it.
public struct InviteDesk {
    let socket: URL
    public init(root: URL) { socket = root.appending(path: "run/gateway.sock") }

    public var isOpen: Bool { FileManager.default.fileExists(atPath: socket.path) }

    public func list() -> [[String: Any]] { call("GET", "/invites")?["invites"] as? [[String: Any]] ?? [] }
    public func create(note: String, owner: Bool) -> [String: Any]? {
        call("POST", "/invites", ["note": note, "tier": owner ? "owner" : "guest"])
    }
    public func revoke(_ id: String) -> Bool { call("DELETE", "/invites/\(id)")?["revoked"] != nil }

    private func call(_ method: String, _ path: String, _ body: [String: Any]? = nil) -> [String: Any]? {
        guard isOpen else { return nil }
        let p = Process(), out = Pipe(), input = Pipe()
        p.executableURL = URL(filePath: "/usr/bin/curl")
        p.arguments = ["-s", "-m", "3", "--unix-socket", socket.path, "-X", method]
            + (body == nil ? [] : ["-H", "Content-Type: application/json", "--data-binary", "@-"]) + ["http://localhost" + path]
        (p.standardOutput, p.standardInput, p.standardError) = (out, input, FileHandle.nullDevice)
        guard (try? p.run()) != nil else { return nil }
        if let body { try? input.fileHandleForWriting.write(contentsOf: jsonData(body)) }
        try? input.fileHandleForWriting.close()
        let data = out.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return jsonObject(data)
    }
}
