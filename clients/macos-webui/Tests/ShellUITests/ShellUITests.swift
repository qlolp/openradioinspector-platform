import AppKit
import Foundation
import ShellCore
import WebKit
import XCTest
@testable import ShellUI

@MainActor
final class FakePresenter: ShellPresenter {
    var files: [URL]?
    var destination: URL?
    var fileRequests: [Bool] = []
    var suggested: [String] = []
    var external: [URL] = []
    var dialogs: [String] = []
    var errors: [String] = []

    func chooseFiles(multiple: Bool, directories: Bool, completion: @escaping ([URL]?) -> Void) {
        fileRequests.append(multiple); completion(files)
    }
    func chooseDestination(suggestedName: String, completion: @escaping (URL?) -> Void) {
        suggested.append(suggestedName); completion(destination)
    }
    func alert(_ message: String, completion: @escaping () -> Void) { dialogs.append(message); completion() }
    func confirm(_ message: String, completion: @escaping (Bool) -> Void) { dialogs.append(message); completion(true) }
    func prompt(_ message: String, defaultText: String?, completion: @escaping (String?) -> Void) {
        dialogs.append(message); completion("answer")
    }
    func openExternally(_ url: URL) { external.append(url) }
    func reportError(_ message: String) { errors.append(message) }
}

private func loopbackSocket() -> (Int32, Int) {
    let s = socket(AF_INET, SOCK_STREAM, 0)
    var addr = sockaddr_in()
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_addr.s_addr = inet_addr("127.0.0.1")
    var len = socklen_t(MemoryLayout<sockaddr_in>.size)
    withUnsafeMutablePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            _ = Darwin.bind(s, $0, len)
            _ = getsockname(s, $0, &len)
        }
    }
    return (s, Int(UInt16(bigEndian: addr.sin_port)))
}

private func startPageServer() -> Int {
    signal(SIGPIPE, SIG_IGN)
    let (s, port) = loopbackSocket()
    listen(s, 32)
    Thread.detachNewThread {
        while true {
            let c = accept(s, nil, nil)
            if c < 0 { return }
            Thread.detachNewThread {
                defer { close(c) }
                var buf = [UInt8](repeating: 0, count: 8192)
                let n = read(c, &buf, buf.count)
                guard n > 0 else { return }
                let req = String(decoding: buf[0..<n], as: UTF8.self)
                var head = "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                var body = "<!doctype html><title>page</title><body><input id=f type=file multiple></body>"
                if req.hasPrefix("GET /export") {
                    head = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Disposition: attachment; filename=export.json\r\n"
                    body = "{\"ok\":true}"
                } else if req.hasPrefix("GET /redirect") {
                    head = "HTTP/1.1 302 Found\r\nLocation: http://localhost:\(port)/elsewhere\r\n"
                    body = ""
                }
                let resp = head + "Content-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n" + body
                _ = resp.withCString { write(c, $0, strlen($0)) }
            }
        }
    }
    return port
}

@MainActor
final class ShellUITests: XCTestCase {
    private var presenter: FakePresenter!
    private var shell: WebShell!
    private var window: NSWindow!
    private var dir: URL!
    private var failures: [String] = []
    private var loads = 0

    private func makeShell(store: WKWebsiteDataStore? = nil) {
        _ = NSApplication.shared
        presenter = FakePresenter()
        shell = WebShell(presenter: presenter, dataStore: store ?? .nonPersistent())
        shell.onLoadFailure = { [unowned self] in self.failures.append($0) }
        shell.onLoadFinished = { [unowned self] in self.loads += 1 }
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 700),
                          styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = shell.webView
        window.orderFrontRegardless()
    }

    private func openPage() async throws -> Int {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent("ori-ui-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        makeShell()
        let port = startPageServer()
        try await load("http://127.0.0.1:\(port)/")
        return port
    }

    private func load(_ url: String) async throws {
        let before = loads
        shell.load(URL(string: url)!)
        try await wait("load \(url)") { self.loads > before }
    }

    private func wait(_ what: String, timeout: TimeInterval = 20, _ condition: () async throws -> Bool) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if try await condition() { return }
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        XCTFail("Timed out waiting for \(what); failures=\(failures) errors=\(presenter.errors)")
        throw CancellationError()
    }

    @discardableResult
    private func js(_ body: String) async throws -> Any? {
        try await shell.webView.callAsyncJavaScript(body, arguments: [:], in: nil, contentWorld: .page)
    }

    private func click(_ href: String, target: String = "") async throws {
        try await js("""
        const a = document.createElement('a'); a.href = '\(href)'; a.target = '\(target)';
        document.body.appendChild(a); a.click();
        """)
    }

    func testNavigationIsConfined() async throws {
        let port = try await openPage()
        try await click("https://example.com/doc")
        try await wait("external link") { self.presenter.external.count == 1 }
        try await click("https://example.com/new", target: "_blank")
        try await wait("external new window") { self.presenter.external.count == 2 }

        try await js("setTimeout(() => { location.href = 'http://localhost:\(port)/x' }, 0); return 1")
        try await Task.sleep(nanoseconds: 700_000_000)
        try await click("/redirect")
        try await Task.sleep(nanoseconds: 700_000_000)
        let host = try await js("return location.host") as? String
        XCTAssertEqual(host, "127.0.0.1:\(port)")
        XCTAssertEqual(presenter.external.count, 2)

        try await click("#anchor")
        try await Task.sleep(nanoseconds: 300_000_000)
        try await click("https://example.com/after")
        try await wait("external link after fragment") { self.presenter.external.count == 3 }

        try await click("/second", target: "_blank")
        try await wait("same-origin new window") { self.shell.webView.url?.path == "/second" && self.loads >= 2 }
        XCTAssertEqual(failures, [])
    }

    func testFileChooser() async throws {
        _ = try await openPage()
        let file = dir.appendingPathComponent("list.json")
        try Data("{\"a\":1}".utf8).write(to: file)
        presenter.files = [file]
        try await js("document.getElementById('f').click(); return 1")
        try await wait("file selection") {
            (try await self.js("return document.getElementById('f').files.length") as? Int) == 1
        }
        XCTAssertEqual(presenter.fileRequests, [true])
        let text = try await js("return await document.getElementById('f').files[0].text()") as? String
        XCTAssertEqual(text, "{\"a\":1}")
    }

    func testDialogs() async throws {
        _ = try await openPage()
        let result = try await js("alert('a'); return confirm('b') + ':' + prompt('c', 'd')") as? String
        XCTAssertEqual(result, "true:answer")
        XCTAssertEqual(presenter.dialogs, ["a", "b", "c"])
    }

    func testBlobAndAttachmentDownloads() async throws {
        _ = try await openPage()
        let blob = dir.appendingPathComponent("blob.json")
        try Data("old".utf8).write(to: blob)
        presenter.destination = blob
        // Same pattern as clients/web: detached anchor and immediate revocation.
        try await js("""
        const url = URL.createObjectURL(new Blob(['{"blob":1}'], {type: 'application/json'}));
        const a = document.createElement('a'); a.href = url; a.download = 'card.json';
        a.click(); URL.revokeObjectURL(url); return 1
        """)
        try await wait("blob download") { (try? String(contentsOf: blob, encoding: .utf8)) == "{\"blob\":1}" }

        let export = dir.appendingPathComponent("export.json")
        presenter.destination = export
        try await click("/export")
        try await wait("attachment download") { (try? String(contentsOf: export, encoding: .utf8)) == "{\"ok\":true}" }
        XCTAssertEqual(presenter.suggested, ["card.json", "export.json"])
        XCTAssertEqual(failures, [])
        XCTAssertEqual(presenter.errors, [])
    }

    func testRecoversFromContentCrash() async throws {
        _ = try await openPage()
        shell.webViewWebContentProcessDidTerminate(shell.webView)
        try await wait("reload") { self.loads >= 2 }
    }

    func testRealCoreRendersAndKeepsStorage() async throws {
        guard let core = ProcessInfo.processInfo.environment["ORI_TEST_CORE"] else {
            throw XCTSkip("ORI_TEST_CORE is not set")
        }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("ori-ui-\(UUID().uuidString)")
        let (s, port) = loopbackSocket()
        close(s)
        var config = try ShellConfiguration(
            environment: ["ORI_WEBUI_PORT": String(port), "ORI_WEBUI_DATA_DIR": root.path, "ORI_WEBUI_NO_SERIAL": "1"],
            bundle: root, applicationSupport: root)
        config.helper = URL(fileURLWithPath: core)
        let supervisor = CoreSupervisor(configuration: config)
        defer { supervisor.stop(); try? FileManager.default.removeItem(at: root) }

        let store = WKWebsiteDataStore.nonPersistent()
        makeShell(store: store)
        let url = try await supervisor.connect().url; try await load(url.absoluteString)
        try await wait("rendered WebUI", timeout: 40) {
            ((try await self.js("return document.getElementById('root')?.childElementCount ?? 0")) as? Int ?? 0) > 0
        }
        try await js("localStorage.setItem('ori-shell-test', 'kept'); return 1")

        supervisor.stop()
        shell.stop()
        window.close()
        makeShell(store: store)
        let again = try await supervisor.connect().url; try await load(again.absoluteString)
        let kept = try await js("return localStorage.getItem('ori-shell-test')") as? String
        XCTAssertEqual(kept, "kept")
        XCTAssertEqual(failures, [])
    }
}
