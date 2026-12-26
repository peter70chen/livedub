import Foundation
import Wire

/// Owns the Python worker: starts it, moves messages, restarts it when it dies.
public final class WorkerProcess {
    private let root: URL, arguments: [String]
    private let queue: DispatchQueue                 // callbacks arrive here
    private let writer = DispatchQueue(label: "worker.write")
    private var process: Process?
    private var input: FileHandle?
    private var startedAt = Date.distantPast
    private var delay = 1.0
    private var stopping = false
    public private(set) var restarts = -1
    public var onMessage: (PipeMessage) -> Void = { _ in }
    public var onExit: () -> Void = {}
    public var onStart: () -> Void = {}

    public init(root: URL, mt: String, queue: DispatchQueue) {
        self.root = root
        self.queue = queue
        arguments = ["-u", "-m", "server.worker", "--models", root.appending(path: "models").path, "--mt", mt]
    }

    public var pid: Int32? { process?.isRunning == true ? process?.processIdentifier : nil }

    public func start() {
        let p = Process(), stdin = Pipe(), stdout = Pipe()
        p.executableURL = root.appending(path: ".venv/bin/python")
        p.arguments = arguments
        p.currentDirectoryURL = root.appending(path: "src")
        p.environment = ["HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "PYTHONUTF8": "1",
                         "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"]
        p.standardInput = stdin
        p.standardOutput = stdout
        p.standardError = openLog()
        var parser = PipeParser()
        stdout.fileHandleForReading.readabilityHandler = { [weak self, weak p] h in
            let data = h.availableData
            if data.isEmpty { h.readabilityHandler = nil; return }
            do {
                let messages = try parser.feed(data)
                self?.queue.async { messages.forEach { self?.onMessage($0) } }
            } catch {
                log("worker_pipe_corrupt")
                h.readabilityHandler = nil
                p?.terminate()
            }
        }
        p.terminationHandler = { [weak self] p in self?.queue.async { self?.exited(p) } }
        fcntl(stdin.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
        restarts += 1
        startedAt = Date()
        do { try p.run() } catch { log("worker_start_failed", ["error": "\(error)"]); retry(); return }
        process = p
        input = stdin.fileHandleForWriting
        log("worker_started", ["pid": p.processIdentifier])
        onStart()
    }

    private func openLog() -> FileHandle {
        let url = root.appending(path: "logs/worker.log")
        if let size = try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize, size > 5_000_000 {
            rename(url.path, url.path + ".1")
        }
        let fd = open(url.path, O_WRONLY | O_APPEND | O_CREAT, 0o600)
        return fd >= 0 ? FileHandle(fileDescriptor: fd, closeOnDealloc: true) : .standardError
    }

    private func exited(_ p: Process) {
        guard p === process else { return }
        log("worker_exited", ["status": p.terminationStatus])
        process = nil
        input = nil
        onExit()
        retry()
    }

    private func retry() {
        guard !stopping else { return }
        delay = Date().timeIntervalSince(startedAt) > 60 ? 1 : min(delay * 2, 60)
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in self?.start() }
    }

    public func send(_ m: PipeMessage) {
        guard let input else { return }
        let data = m.encoded()
        writer.async { try? input.write(contentsOf: data) }
    }

    public func stop() {
        stopping = true
        process?.terminate()
    }
}
