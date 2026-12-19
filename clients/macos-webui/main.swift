import AppKit
import Foundation
import WebKit

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var coreProcess: Process?
    private var coreStdinPipe: Pipe?
    private var pendingDownloadURL: URL?

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()

        let config = WKWebViewConfiguration()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")
        webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1440, height: 900), configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsMagnification = true

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1440, height: 900),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.center()
        window.title = "OpenRadioInspector"
        window.minSize = NSSize(width: 960, height: 640)
        window.contentView = webView
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        Task {
            await connectOrLaunchCore()
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationWillTerminate(_ notification: Notification) {
        shutdownOwnedCore()
    }

    private func connectOrLaunchCore() async {
        let env = ProcessInfo.processInfo.environment
        if let explicit = env["ORI_WEBUI_URL"], let url = URL(string: explicit) {
            webView.load(URLRequest(url: url))
            return
        }
        let defaultHealth = URL(string: "http://127.0.0.1:8770/api/v1/health")!
        if await isCoreHealthy(defaultHealth) {
            let modern = URL(string: "http://127.0.0.1:8770/modern/")!
            window.subtitle = "127.0.0.1:8770"
            webView.load(URLRequest(url: modern))
            return
        }
        do {
            let baseURL = try await launchBundledCore()
            window.subtitle = baseURL.host.map { "\($0):\(baseURL.port ?? 80)" } ?? baseURL.absoluteString
            webView.load(URLRequest(url: baseURL.appendingPathComponent("modern/")))
        } catch {
            let html = """
            <!doctype html><meta charset="utf-8">
            <body style="font-family:-apple-system,sans-serif;background:#0b1220;color:#e2e8f0;padding:40px">
            <h2>OpenRadioInspector Core Unavailable</h2>
            <p>\(error.localizedDescription)</p>
            <p>Start <code>ori-core</code> on <code>http://127.0.0.1:8770</code> or bundle <code>Contents/Helpers/ori-core</code>.</p>
            </body>
            """
            webView.loadHTMLString(html, baseURL: nil)
        }
    }

    private func isCoreHealthy(_ url: URL) async -> Bool {
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.2
        do {
            let (_, resp) = try await URLSession.shared.data(for: req)
            return (resp as? HTTPURLResponse)?.statusCode == 200
        } catch {
            return false
        }
    }

    private func launchBundledCore() async throws -> URL {
        let bundleURL = Bundle.main.bundleURL
        let helper = bundleURL.appendingPathComponent("Contents/Helpers/ori-core")
        guard FileManager.default.isExecutableFile(atPath: helper.path) else {
            throw NSError(
                domain: "OpenRadioInspector",
                code: 1,
                userInfo: [NSLocalizedDescriptionKey: "Bundled helper not found at \(helper.path)"]
            )
        }
        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("OpenRadioInspector", isDirectory: true)
        try FileManager.default.createDirectory(at: appSupport, withIntermediateDirectories: true)
        let readyFile = FileManager.default.temporaryDirectory
            .appendingPathComponent("ori-webui-\(ProcessInfo.processInfo.processIdentifier).ready")
        try? FileManager.default.removeItem(at: readyFile)

        let proc = Process()
        let stdinPipe = Pipe()
        proc.executableURL = helper
        proc.arguments = [
            "--mode", "live",
            "--allow-serial",
            "--data-dir", appSupport.path,
            "--host", "127.0.0.1",
            "--port", "0",
            "--control-port", "0",
            "--ready-file", readyFile.path,
            "--stdin-lifeline",
        ]
        proc.standardInput = stdinPipe
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        try proc.run()
        self.coreProcess = proc
        self.coreStdinPipe = stdinPipe

        for _ in 0..<150 {
            if let text = try? String(contentsOf: readyFile, encoding: .utf8),
               let first = text.split(whereSeparator: \.isNewline).first,
               let url = URL(string: String(first)) {
                try? FileManager.default.removeItem(at: readyFile)
                return url
            }
            if !proc.isRunning {
                break
            }
            try await Task.sleep(for: .milliseconds(100))
        }
        throw NSError(
            domain: "OpenRadioInspector",
            code: 2,
            userInfo: [NSLocalizedDescriptionKey: "ori-core exited before publishing its ready endpoint."]
        )
    }

    private func shutdownOwnedCore() {
        try? coreStdinPipe?.fileHandleForWriting.close()
        coreStdinPipe = nil
        if let proc = coreProcess, proc.isRunning {
            proc.terminate()
        }
        coreProcess = nil
    }

    // MARK: - Downloads (JSON exports from WebUI)

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        preferences: WKWebpagePreferences,
        decisionHandler: @escaping (WKNavigationActionPolicy, WKWebpagePreferences) -> Void
    ) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download, preferences)
        } else {
            decisionHandler(.allow, preferences)
        }
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        decisionHandler(navigationResponse.canShowMIMEType ? .allow : .download)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    nonisolated func download(
        _ download: WKDownload,
        decideDestinationUsing response: URLResponse,
        suggestedFilename: String,
        completionHandler: @escaping (URL?) -> Void
    ) {
        Task { @MainActor in
            let panel = NSSavePanel()
            panel.nameFieldStringValue = suggestedFilename
            panel.canCreateDirectories = true
            if panel.runModal() == .OK, let url = panel.url {
                try? FileManager.default.removeItem(at: url)
                self.pendingDownloadURL = url
                completionHandler(url)
            } else {
                completionHandler(nil)
            }
        }
    }

    // MARK: - Menu & Shortcuts

    @objc private func reloadPage() {
        webView.reload()
    }

    @objc private func zoomIn() {
        webView.pageZoom = min(2.5, webView.pageZoom + 0.1)
    }

    @objc private func zoomOut() {
        webView.pageZoom = max(0.6, webView.pageZoom - 0.1)
    }

    @objc private func zoomReset() {
        webView.pageZoom = 1.0
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        appMenu.addItem(withTitle: "Quit OpenRadioInspector", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editItem.submenu = editMenu
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

        let viewItem = NSMenuItem()
        mainMenu.addItem(viewItem)
        let viewMenu = NSMenu(title: "View")
        viewItem.submenu = viewMenu
        viewMenu.addItem(withTitle: "Reload", action: #selector(reloadPage), keyEquivalent: "r")
        viewMenu.addItem(withTitle: "Zoom In", action: #selector(zoomIn), keyEquivalent: "+")
        viewMenu.addItem(withTitle: "Zoom Out", action: #selector(zoomOut), keyEquivalent: "-")
        viewMenu.addItem(withTitle: "Actual Size", action: #selector(zoomReset), keyEquivalent: "0")

        NSApp.mainMenu = mainMenu
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = MainActor.assumeIsolated { AppDelegate() }
app.delegate = delegate
app.run()
