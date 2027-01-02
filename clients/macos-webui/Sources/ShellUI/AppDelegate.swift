import AppKit
import Foundation
import ShellCore

@MainActor
public final class AppDelegate: NSObject, NSApplicationDelegate {
    private var window: NSWindow!
    private var shell: WebShell!
    private var supervisor: CoreSupervisor?
    private var connecting = false
    private var showingError = false
    private var signalSources: [DispatchSourceSignal] = []

    public override init() { super.init() }

    public func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()
        handleTerminationSignals()

        let environment = ProcessInfo.processInfo.environment
        let presenter = NativePresenter()
        shell = WebShell(presenter: presenter, developerTools: environment["ORI_WEBUI_DEVTOOLS"] == "1")
        shell.onLoadFailure = { [weak self] in self?.showError($0) }

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1440, height: 900),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.title = "OpenRadioInspector"
        window.minSize = NSSize(width: 960, height: 640)
        window.center()
        window.setFrameAutosaveName("OpenRadioInspectorMain")
        presenter.window = window
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support")
        do {
            let config = try ShellConfiguration(environment: environment, bundle: Bundle.main.bundleURL,
                                                applicationSupport: support)
            let supervisor = CoreSupervisor(configuration: config)
            supervisor.onUnexpectedExit = { [weak self] error in
                Task { @MainActor in self?.showError(error.localizedDescription) }
            }
            self.supervisor = supervisor
            connect()
        } catch {
            showError(error.localizedDescription)
        }
    }

    public func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    public func applicationWillTerminate(_ notification: Notification) {
        shell?.stop()
        supervisor?.stop()
    }

    private func handleTerminationSignals() {
        for number in [SIGTERM, SIGINT] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler {
                MainActor.assumeIsolated { NSApp.terminate(nil) }
            }
            source.resume()
            signalSources.append(source)
        }
    }

    private func connect() {
        guard let supervisor, !connecting else { return }
        connecting = true
        showingError = false
        window.contentView = statusView("Запуск ядра… / Starting the core…", retry: false)
        Task { @MainActor in
            defer { connecting = false }
            do {
                let connection = try await supervisor.connect()
                let url = connection.url
                window.subtitle = [url.host, url.port.map(String.init)].compactMap { $0 }.joined(separator: ":")
                window.contentView = shell.webView
                window.makeFirstResponder(shell.webView)
                shell.load(url)
            } catch {
                showError(error.localizedDescription)
            }
        }
    }

    private func showError(_ message: String) {
        shell.stop()
        showingError = true
        window.subtitle = ""
        window.contentView = statusView(message, retry: supervisor != nil)
    }

    private func statusView(_ message: String, retry: Bool) -> NSView {
        let label = NSTextField(wrappingLabelWithString: message)
        label.alignment = .center
        label.isSelectable = true
        label.preferredMaxLayoutWidth = 560
        let stack = NSStackView(views: [label])
        stack.orientation = .vertical
        stack.spacing = 16
        if retry {
            let button = NSButton(title: "Повторить / Retry", target: self, action: #selector(retryConnection))
            button.keyEquivalent = "\r"
            stack.addArrangedSubview(button)
        }
        stack.translatesAutoresizingMaskIntoConstraints = false
        let container = NSView(frame: window.contentView?.frame ?? NSRect(x: 0, y: 0, width: 1440, height: 900))
        container.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: container.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: container.centerYAnchor),
            label.widthAnchor.constraint(lessThanOrEqualToConstant: 560),
        ])
        return container
    }

    @objc private func retryConnection() { connect() }
    @objc private func reloadPage() { showingError ? connect() : shell.reload() }
    @objc private func goHome() { showingError ? connect() : shell.home() }
    @objc private func goBack() { shell.webView.goBack() }
    @objc private func goForward() { shell.webView.goForward() }
    @objc private func zoomIn() { shell.webView.pageZoom = min(2.5, shell.webView.pageZoom + 0.1) }
    @objc private func zoomOut() { shell.webView.pageZoom = max(0.6, shell.webView.pageZoom - 0.1) }
    @objc private func zoomReset() { shell.webView.pageZoom = 1.0 }

    private func setupMainMenu() {
        let mainMenu = NSMenu()
        func menu(_ title: String, _ items: [(String, Selector, String)]) -> NSMenu {
            let holder = NSMenuItem()
            let menu = NSMenu(title: title)
            holder.submenu = menu
            mainMenu.addItem(holder)
            for (name, action, key) in items {
                menu.addItem(withTitle: name, action: action, keyEquivalent: key)
            }
            return menu
        }
        _ = menu("", [
            ("Hide OpenRadioInspector", #selector(NSApplication.hide(_:)), "h"),
            ("Quit OpenRadioInspector", #selector(NSApplication.terminate(_:)), "q"),
        ])
        _ = menu("Edit", [
            ("Undo", Selector(("undo:")), "z"),
            ("Redo", Selector(("redo:")), "Z"),
            ("Cut", #selector(NSText.cut(_:)), "x"),
            ("Copy", #selector(NSText.copy(_:)), "c"),
            ("Paste", #selector(NSText.paste(_:)), "v"),
            ("Select All", #selector(NSText.selectAll(_:)), "a"),
        ])
        _ = menu("View", [
            ("Reload", #selector(reloadPage), "r"),
            ("Home", #selector(goHome), "H"),
            ("Back", #selector(goBack), "["),
            ("Forward", #selector(goForward), "]"),
            ("Zoom In", #selector(zoomIn), "+"),
            ("Zoom Out", #selector(zoomOut), "-"),
            ("Actual Size", #selector(zoomReset), "0"),
        ])
        NSApp.windowsMenu = menu("Window", [
            ("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
            ("Close", #selector(NSWindow.performClose(_:)), "w"),
        ])
        NSApp.mainMenu = mainMenu
    }
}
