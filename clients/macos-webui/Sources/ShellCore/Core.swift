import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
#if canImport(Glibc)
import Glibc
#endif

public enum ShellError: Error, Equatable, LocalizedError {
    case invalidSetting(String)
    case missingCore(String)
    case portOccupied(Int)
    case coreExited(Int32, String)
    case coreTimeout
    case unexpectedEndpoint(String)
    case missingWebUI

    public var errorDescription: String? {
        switch self {
        case .invalidSetting(let name):
            return "Недопустимое значение \(name). / Invalid value of \(name)."
        case .missingCore(let path):
            return "В приложении нет ядра ori-core. Пересоберите или переустановите приложение. / The bundled ori-core is missing: \(path)"
        case .portOccupied(let port):
            return "Порт 127.0.0.1:\(port) занят другой программой. Освободите его и повторите. / Port \(port) is used by another program."
        case .coreExited(let status, let detail):
            let base = "Ядро ori-core завершилось (код \(status)). / ori-core exited with status \(status)."
            return detail.isEmpty ? base : base + "\n\n" + detail
        case .coreTimeout:
            return "Ядро ori-core не запустилось вовремя. / ori-core did not become ready in time."
        case .unexpectedEndpoint(let value):
            return "ori-core сообщил неожиданный адрес / unexpected endpoint: \(value)"
        case .missingWebUI:
            return "В этом ядре нет интерфейса /modern/. / This core does not serve /modern/."
        }
    }
}

public struct ShellConfiguration: Equatable {
    /// A fixed port keeps the web origin, and with it localStorage, stable across launches.
    public static let defaultPort = 8770

    public var port: Int
    public var dataDirectory: URL
    public var helper: URL
    public var explicitURL: URL?
    public var allowSerial: Bool
    public var developerTools: Bool

    public init(environment: [String: String], bundle: URL, applicationSupport: URL) throws {
        port = Self.defaultPort
        if let raw = environment["ORI_WEBUI_PORT"] {
            guard let value = Int(raw), (1024...65535).contains(value) else {
                throw ShellError.invalidSetting("ORI_WEBUI_PORT")
            }
            port = value
        }
        dataDirectory = applicationSupport.appendingPathComponent("OpenRadioInspector", isDirectory: true)
        if let raw = environment["ORI_WEBUI_DATA_DIR"] {
            guard raw.hasPrefix("/") else { throw ShellError.invalidSetting("ORI_WEBUI_DATA_DIR") }
            dataDirectory = URL(fileURLWithPath: raw, isDirectory: true)
        }
        helper = bundle.appendingPathComponent("Contents/Helpers/ori-core")
        if let raw = environment["ORI_WEBUI_URL"] {
            guard let url = URL(string: raw), let origin = WebOrigin(url),
                  origin.scheme == "https" || ["127.0.0.1", "localhost", "::1"].contains(origin.host) else {
                throw ShellError.invalidSetting("ORI_WEBUI_URL")
            }
            explicitURL = url
        }
        allowSerial = environment["ORI_WEBUI_NO_SERIAL"] != "1"
        developerTools = environment["ORI_WEBUI_DEVTOOLS"] == "1"
    }

    public var localBase: URL { URL(string: "http://127.0.0.1:\(port)")! }
    public var localStart: URL { URL(string: "http://127.0.0.1:\(port)/modern/")! }

    public func requireHelper() throws {
        var isDirectory: ObjCBool = false
        let fm = FileManager.default
        guard fm.fileExists(atPath: helper.path, isDirectory: &isDirectory), !isDirectory.boolValue,
              fm.isExecutableFile(atPath: helper.path) else {
            throw ShellError.missingCore(helper.path)
        }
    }

    public func coreArguments(readyFile: URL) -> [String] {
        var args = ["--mode", "live"]
        if allowSerial { args.append("--allow-serial") }
        return args + [
            "--data-dir", dataDirectory.path,
            "--host", "127.0.0.1",
            "--port", String(port),
            "--control-port", "0",
            "--ready-file", readyFile.path,
            "--stdin-lifeline",
        ]
    }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

public enum CoreProbe {
    public static func isCoreHealth(_ body: Data) -> Bool {
        guard let root = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              root["contract"] as? String == "openradioinspector-platform",
              let data = root["data"] as? [String: Any] else { return false }
        return data["status"] as? String == "ok"
    }

    static func get(_ url: URL, timeout: TimeInterval) async -> (HTTPURLResponse, Data)? {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = timeout
        config.timeoutIntervalForResource = timeout * 2
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.connectionProxyDictionary = [:]
        let session = URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        return await withCheckedContinuation { continuation in
            session.dataTask(with: url) { data, response, _ in
                if let http = response as? HTTPURLResponse {
                    continuation.resume(returning: (http, data ?? Data()))
                } else {
                    continuation.resume(returning: nil)
                }
            }.resume()
        }
    }

    public static func isHealthy(_ base: URL, timeout: TimeInterval = 1.5) async -> Bool {
        guard let (response, body) = await get(base.appendingPathComponent("api/v1/health"), timeout: timeout),
              response.statusCode == 200 else { return false }
        return isCoreHealth(body)
    }

    public static func servesWebUI(_ start: URL) async -> Bool {
        guard let (response, _) = await get(start, timeout: 5) else { return false }
        return response.statusCode == 200 && (response.mimeType ?? "").lowercased() == "text/html"
    }

    /// True when something accepts TCP connections on the loopback port.
    public static func isPortOccupied(_ port: Int) -> Bool {
        #if canImport(Glibc)
        let fd = socket(AF_INET, Int32(SOCK_STREAM.rawValue), 0)
        #else
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        #endif
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = in_port_t(UInt16(port).bigEndian)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        return withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) == 0
            }
        }
    }
}

/// Owns one `ori-core` child process. Use from a single actor.
public final class CoreSupervisor {
    public let configuration: ShellConfiguration
    public var startupTimeout: TimeInterval = 30
    public var shutdownGrace: TimeInterval = 8
    /// Called on an arbitrary queue when a ready core exits without being asked to.
    public var onUnexpectedExit: ((ShellError) -> Void)?

    private var process: Process?
    private var lifeline: FileHandle?
    private var workDirectory: URL?
    private var exitWatch: ExitWatch?

    private final class ExitWatch {
        private let lock = NSLock()
        private var handler: ((Int32) -> Void)?
        private var exited: Int32?
        private var armed = false

        func arm(_ handler: @escaping (Int32) -> Void) {
            lock.lock()
            armed = true
            self.handler = handler
            let status = exited
            lock.unlock()
            if let status { handler(status) }
        }

        func disarm() {
            lock.lock(); armed = false; handler = nil; lock.unlock()
        }

        func fire(_ status: Int32) {
            lock.lock()
            exited = status
            let handler = armed ? self.handler : nil
            lock.unlock()
            handler?(status)
        }
    }

    public init(configuration: ShellConfiguration) {
        self.configuration = configuration
    }

    public var isRunning: Bool { process?.isRunning ?? false }
    public var processIdentifier: Int32? { process?.processIdentifier }

    public enum Connection: Equatable {
        case explicit(URL), attached(URL), owned(URL)

        public var url: URL {
            switch self {
            case .explicit(let url), .attached(let url), .owned(let url): return url
            }
        }
    }

    public func connect() async throws -> Connection {
        if let url = configuration.explicitURL { return .explicit(url) }
        try configuration.requireHelper()
        if isRunning { return .owned(configuration.localStart) }
        stop()
        if await CoreProbe.isHealthy(configuration.localBase) {
            guard await CoreProbe.servesWebUI(configuration.localStart) else { throw ShellError.missingWebUI }
            return .attached(configuration.localStart)
        }
        if CoreProbe.isPortOccupied(configuration.port) { throw ShellError.portOccupied(configuration.port) }
        do {
            try await launch()
            guard await CoreProbe.servesWebUI(configuration.localStart) else { throw ShellError.missingWebUI }
        } catch {
            stop()
            throw error
        }
        let log = workDirectory?.appendingPathComponent("stderr.log")
        let callback = onUnexpectedExit
        exitWatch?.arm { status in
            callback?(.coreExited(status, CoreSupervisor.tail(of: log)))
        }
        return .owned(configuration.localStart)
    }

    private func launch() async throws {
        let fm = FileManager.default
        try fm.createDirectory(at: configuration.dataDirectory, withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        // ori-core refuses symlinked path components such as /var -> /private/var.
        guard let resolved = realpath(configuration.dataDirectory.path, nil) else {
            throw CocoaError(.fileReadNoSuchFile)
        }
        var launchConfig = configuration
        launchConfig.dataDirectory = URL(fileURLWithPath: String(cString: resolved), isDirectory: true)
        free(resolved)
        let work = fm.temporaryDirectory.appendingPathComponent("ori-webui-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: work, withIntermediateDirectories: false,
                               attributes: [.posixPermissions: 0o700])
        workDirectory = work
        let ready = work.appendingPathComponent("ready")
        let log = work.appendingPathComponent("stderr.log")
        _ = fm.createFile(atPath: log.path, contents: nil, attributes: [.posixPermissions: 0o600])
        let logHandle = try FileHandle(forWritingTo: log)
        defer { try? logHandle.close() }

        let proc = Process()
        let pipe = Pipe()
        let watch = ExitWatch()
        proc.executableURL = configuration.helper
        proc.arguments = launchConfig.coreArguments(readyFile: ready)
        // Supervisor identity variables belong to another launcher and would abort startup.
        proc.environment = ProcessInfo.processInfo.environment.filter { !$0.key.hasPrefix("ORI_RUNTIME_") }
        proc.standardInput = pipe
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = logHandle
        proc.terminationHandler = { watch.fire($0.terminationStatus) }
        try proc.run()
        process = proc
        lifeline = pipe.fileHandleForWriting
        exitWatch = watch
        try? pipe.fileHandleForReading.close()

        let expected = "http://127.0.0.1:\(configuration.port)"
        let deadline = Date().addingTimeInterval(startupTimeout)
        while Date() < deadline {
            if let text = try? String(contentsOf: ready, encoding: .utf8), text.hasSuffix("\n") {
                let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
                guard value == expected else { throw ShellError.unexpectedEndpoint(value) }
                return
            }
            guard proc.isRunning else {
                if CoreProbe.isPortOccupied(configuration.port) { throw ShellError.portOccupied(configuration.port) }
                throw ShellError.coreExited(proc.terminationStatus, Self.tail(of: log))
            }
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        throw ShellError.coreTimeout
    }

    private static func tail(of log: URL?) -> String {
        guard let log, let handle = try? FileHandle(forReadingFrom: log) else { return "" }
        defer { try? handle.close() }
        let size = (try? handle.seekToEnd()) ?? 0
        try? handle.seek(toOffset: size > 2000 ? size - 2000 : 0)
        let data = (try? handle.readToEnd()) ?? Data()
        return String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func waitForExit(_ proc: Process, _ seconds: TimeInterval) -> Bool {
        let deadline = Date().addingTimeInterval(seconds)
        while proc.isRunning && Date() < deadline { usleep(50_000) }
        return !proc.isRunning
    }

    /// Closes the lifeline so the core releases devices and the archive, then escalates.
    public func stop() {
        exitWatch?.disarm()
        exitWatch = nil
        try? lifeline?.close()
        lifeline = nil
        if let proc = process, proc.isRunning, !waitForExit(proc, shutdownGrace) {
            proc.terminate()
            if !waitForExit(proc, 2) {
                kill(proc.processIdentifier, SIGKILL)
                _ = waitForExit(proc, 2)
            }
        }
        process = nil
        if let work = workDirectory { try? FileManager.default.removeItem(at: work) }
        workDirectory = nil
    }
}
