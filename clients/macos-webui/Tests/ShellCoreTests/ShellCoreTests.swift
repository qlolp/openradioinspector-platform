import Foundation
import XCTest
@testable import ShellCore
#if canImport(Glibc)
import Glibc
#endif

private let origin = WebOrigin(URL(string: "http://127.0.0.1:8770/modern/")!)!

final class PolicyTests: XCTestCase {
    private let policy = NavigationPolicy(origin: origin)

    private func decide(_ s: String, _ frame: NavigationFrame = .main, download: Bool = false, user: Bool = false) -> NavigationDecision {
        policy.decide(url: URL(string: s), frame: frame, isDownload: download, userActivated: user)
    }

    func testOriginNormalization() {
        XCTAssertEqual(WebOrigin(URL(string: "HTTPS://Example.COM/a")!), WebOrigin(scheme: "https", host: "example.com", port: 443))
        XCTAssertEqual(WebOrigin(scheme: "http", host: "a", port: 0)?.port, 80)
        XCTAssertNil(WebOrigin(URL(string: "http://user@127.0.0.1:8770/")!))
        XCTAssertNil(WebOrigin(URL(string: "file:///etc/hosts")!))
    }

    func testNavigation() {
        XCTAssertEqual(decide("http://127.0.0.1:8770/modern/#main"), .allow)
        XCTAssertEqual(decide("http://127.0.0.1:8770/"), .allow)
        let same = "http://127.0.0.1:8770/modern/renderer-lab.html"
        XCTAssertEqual(decide(same, .newWindow), .openInPlace(URL(string: same)!))
        let external = "https://example.com/doc"
        XCTAssertEqual(decide(external), .cancel)
        XCTAssertEqual(decide(external, user: true), .openExternally(URL(string: external)!))
        XCTAssertEqual(decide(external, .newWindow, user: true), .openExternally(URL(string: external)!))
        XCTAssertEqual(decide(external, .sub, user: true), .cancel)
        XCTAssertEqual(decide("http://127.0.0.1:8771/"), .cancel)
        XCTAssertEqual(decide("https://127.0.0.1:8770/"), .cancel)
        for bad in ["file:///etc/passwd", "javascript:alert(1)", "data:text/html,x", "about:blank", "x-app://run"] {
            XCTAssertEqual(decide(bad, user: true), .cancel, bad)
        }
        XCTAssertEqual(decide("about:blank", .sub), .allow)
        XCTAssertEqual(policy.decide(url: nil, frame: .main, isDownload: false, userActivated: true), .cancel)
    }

    func testDownloads() {
        XCTAssertEqual(decide("blob:http://127.0.0.1:8770/1234", download: true), .download)
        XCTAssertEqual(decide("blob:http://127.0.0.1:8770/1234"), .download)
        XCTAssertEqual(decide("blob:https://example.com/1234", download: true), .cancel)
        XCTAssertEqual(decide("https://example.com/a.json", download: true, user: true), .cancel)
        XCTAssertEqual(decide("data:application/json,{}", download: true), .download)
        let url = URL(string: "http://127.0.0.1:8770/api/v1/x")
        XCTAssertEqual(policy.decideResponse(url: url, isMainFrame: true, canShow: true, contentDisposition: "Attachment; filename=a.json"), .download)
        XCTAssertEqual(policy.decideResponse(url: url, isMainFrame: true, canShow: false, contentDisposition: nil), .download)
        XCTAssertEqual(policy.decideResponse(url: url, isMainFrame: true, canShow: true, contentDisposition: "inline"), .allow)
        XCTAssertEqual(policy.decideResponse(url: URL(string: "https://example.com/"), isMainFrame: true, canShow: true, contentDisposition: nil), .cancel)
    }

    func testFilenames() {
        XCTAssertEqual(DownloadNaming.sanitize("sweep-1.json"), "sweep-1.json")
        XCTAssertEqual(DownloadNaming.sanitize("../../etc/passwd"), "passwd")
        XCTAssertEqual(DownloadNaming.sanitize("..\\a:b\n.json"), "a_b.json")
        XCTAssertEqual(DownloadNaming.sanitize(".."), "openradioinspector-export")
        XCTAssertLessThanOrEqual(DownloadNaming.sanitize(String(repeating: "я", count: 300)).utf8.count, 200)
    }

    func testStagedDownloadKeepsOriginalUntilCommit() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let target = dir.appendingPathComponent("out.json")
        try Data("old".utf8).write(to: target)
        let failed = try StagedDownload(destination: target)
        try Data("partial".utf8).write(to: failed.staging)
        failed.discard()
        XCTAssertEqual(try String(contentsOf: target, encoding: .utf8), "old")
        let ok = try StagedDownload(destination: target)
        XCTAssertFalse(FileManager.default.fileExists(atPath: ok.staging.path))
        try Data("new".utf8).write(to: ok.staging)
        try ok.commit()
        XCTAssertEqual(try String(contentsOf: target, encoding: .utf8), "new")
    }

    func testCrashBudget() {
        var budget = CrashBudget()
        let now = Date()
        for _ in 0..<3 { XCTAssertTrue(budget.allowReload(now: now)) }
        XCTAssertFalse(budget.allowReload(now: now))
        XCTAssertTrue(budget.allowReload(now: now.addingTimeInterval(61)))
    }
}

func makeTempDir() throws -> URL {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ori-test-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    return dir
}

private func listenLoopback() -> (Int32, Int) {
    #if canImport(Glibc)
    let s = socket(AF_INET, Int32(SOCK_STREAM.rawValue), 0)
    #else
    let s = socket(AF_INET, SOCK_STREAM, 0)
    #endif
    var addr = sockaddr_in()
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_addr.s_addr = inet_addr("127.0.0.1")
    var len = socklen_t(MemoryLayout<sockaddr_in>.size)
    withUnsafeMutablePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            _ = bind(s, $0, len)
            _ = getsockname(s, $0, &len)
        }
    }
    return (s, Int(UInt16(bigEndian: addr.sin_port)))
}

func freePort() -> Int {
    let (s, port) = listenLoopback()
    close(s)
    return port
}

/// Minimal loopback HTTP server; lives for the rest of the test process.
final class StubServer {
    let port: Int

    init(health: String, servesUI: Bool = true) {
        let (s, port) = listenLoopback()
        self.port = port
        listen(s, 16)
        Thread.detachNewThread {
            while true {
                let c = accept(s, nil, nil)
                if c < 0 { return }
                var buf = [UInt8](repeating: 0, count: 4096)
                let n = read(c, &buf, buf.count)
                if n > 0 {
                    let req = String(decoding: buf[0..<n], as: UTF8.self)
                    let isHealth = req.hasPrefix("GET /api/v1/health")
                    let body = isHealth ? health : "<html></html>"
                    let status = isHealth || servesUI ? "200 OK" : "404 Not Found"
                    let type = isHealth ? "application/json" : "text/html; charset=utf-8"
                    let resp = "HTTP/1.1 \(status)\r\nContent-Type: \(type)\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n\(body)"
                    _ = resp.withCString { write(c, $0, strlen($0)) }
                }
                close(c)
            }
        }
    }
}

final class CoreTests: XCTestCase {
    private var dir: URL!
    private let health = #"{"contract":"openradioinspector-platform","contract_version":1,"data":{"status":"ok"}}"#

    override func setUpWithError() throws {
        signal(SIGPIPE, SIG_IGN)
        dir = try makeTempDir()
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: dir)
    }

    private func config(_ env: [String: String] = [:], port: Int = 8770) throws -> ShellConfiguration {
        var all = ["ORI_WEBUI_PORT": String(port), "ORI_WEBUI_DATA_DIR": dir.appendingPathComponent("data").path]
        all.merge(env) { $1 }
        return try ShellConfiguration(environment: all, bundle: dir.appendingPathComponent("App.app"), applicationSupport: dir)
    }

    private func fakeCore(_ body: String) throws {
        let helper = try config().helper
        try FileManager.default.createDirectory(at: helper.deletingLastPathComponent(), withIntermediateDirectories: true)
        let script = """
        #!/bin/bash
        while [ $# -gt 0 ]; do
          case "$1" in --ready-file) ready="$2";; --port) port="$2";; esac
          shift
        done
        \(body)

        """
        try script.write(to: helper, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: helper.path)
    }

    private func failure(_ supervisor: CoreSupervisor) async -> ShellError? {
        do { _ = try await supervisor.connect(); return nil } catch { return error as? ShellError }
    }

    func testConfiguration() throws {
        let base = try ShellConfiguration(environment: [:], bundle: dir, applicationSupport: dir)
        XCTAssertEqual(base.localStart.absoluteString, "http://127.0.0.1:8770/modern/")
        XCTAssertEqual(base.dataDirectory.lastPathComponent, "OpenRadioInspector")
        let args = base.coreArguments(readyFile: dir)
        XCTAssertTrue(args.contains("--allow-serial"))
        XCTAssertTrue(args.contains("--stdin-lifeline"))
        XCTAssertEqual(args[args.firstIndex(of: "--port")! + 1], "8770")
        XCTAssertFalse(try config(["ORI_WEBUI_NO_SERIAL": "1"]).coreArguments(readyFile: dir).contains("--allow-serial"))
        XCTAssertNotNil(try config(["ORI_WEBUI_URL": "https://node.example/modern/"]).explicitURL)
        XCTAssertNotNil(try config(["ORI_WEBUI_URL": "http://localhost:5173/"]).explicitURL)
        for bad in [["ORI_WEBUI_URL": "http://node.example/"], ["ORI_WEBUI_URL": "file:///tmp/x"],
                    ["ORI_WEBUI_PORT": "0"], ["ORI_WEBUI_DATA_DIR": "relative"]] {
            XCTAssertThrowsError(try config(bad))
        }
    }

    func testHealthContract() {
        XCTAssertTrue(CoreProbe.isCoreHealth(Data(health.utf8)))
        XCTAssertFalse(CoreProbe.isCoreHealth(Data(#"{"data":{"status":"ok"}}"#.utf8)))
        XCTAssertFalse(CoreProbe.isCoreHealth(Data("<html>".utf8)))
    }

    func testCoreIsMandatoryEvenWhenNodeRuns() async throws {
        let server = StubServer(health: health)
        let cfg = try config(port: server.port)
        let error = await failure(CoreSupervisor(configuration: cfg))
        XCTAssertEqual(error, .missingCore(cfg.helper.path))
    }

    func testAttachesToRunningCore() async throws {
        try fakeCore("exit 9")
        let server = StubServer(health: health)
        let cfg = try config(port: server.port)
        let connection = try await CoreSupervisor(configuration: cfg).connect()
        XCTAssertEqual(connection, .attached(cfg.localStart))
    }

    func testRefusesForeignServiceAndCoreWithoutUI() async throws {
        try fakeCore("exit 9")
        let foreign = StubServer(health: "{}")
        let occupied = await failure(CoreSupervisor(configuration: try config(port: foreign.port)))
        XCTAssertEqual(occupied, .portOccupied(foreign.port))
        let bare = StubServer(health: health, servesUI: false)
        let missing = await failure(CoreSupervisor(configuration: try config(port: bare.port)))
        XCTAssertEqual(missing, .missingWebUI)
    }

    func testStartupFailures() async throws {
        let port = freePort()
        try fakeCore("echo 'archive locked' >&2; exit 3")
        let exited = await failure(CoreSupervisor(configuration: try config(port: port)))
        XCTAssertEqual(exited, .coreExited(3, "archive locked"))

        try fakeCore("echo http://127.0.0.1:1 > \"$ready\"; cat >/dev/null")
        let wrong = await failure(CoreSupervisor(configuration: try config(port: port)))
        XCTAssertEqual(wrong, .unexpectedEndpoint("http://127.0.0.1:1"))

        try fakeCore("exec sleep 60")
        let slow = CoreSupervisor(configuration: try config(port: port))
        slow.startupTimeout = 0.3
        slow.shutdownGrace = 0.2
        let timeout = await failure(slow)
        XCTAssertEqual(timeout, .coreTimeout)
        XCTAssertFalse(slow.isRunning)
    }

    func testRealCoreKeepsOriginAndStops() async throws {
        guard let core = ProcessInfo.processInfo.environment["ORI_TEST_CORE"] else {
            throw XCTSkip("ORI_TEST_CORE is not set")
        }
        let cfg = try config(["ORI_WEBUI_NO_SERIAL": "1"], port: freePort())
        try FileManager.default.createDirectory(at: cfg.helper.deletingLastPathComponent(), withIntermediateDirectories: true)
        try FileManager.default.createSymbolicLink(atPath: cfg.helper.path, withDestinationPath: core)

        let first = CoreSupervisor(configuration: cfg)
        let a = try await first.connect()
        XCTAssertEqual(a, .owned(cfg.localStart))
        let second = CoreSupervisor(configuration: cfg)
        let attached = try await second.connect()
        XCTAssertEqual(attached, .attached(cfg.localStart))
        second.stop()
        XCTAssertTrue(first.isRunning)
        first.stop()
        XCTAssertFalse(CoreProbe.isPortOccupied(cfg.port))

        let crashed = expectation(description: "unexpected exit")
        second.onUnexpectedExit = { _ in crashed.fulfill() }
        let b = try await second.connect()
        XCTAssertEqual(b, a)
        kill(try XCTUnwrap(second.processIdentifier), SIGKILL)
        await fulfillment(of: [crashed], timeout: 10)
        second.stop()
    }
}
