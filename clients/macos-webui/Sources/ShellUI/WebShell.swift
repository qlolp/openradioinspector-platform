import AppKit
import Foundation
import ShellCore
import WebKit

/// Native interactions of the web view, replaceable in tests.
@MainActor
public protocol ShellPresenter: AnyObject {
    func chooseFiles(multiple: Bool, directories: Bool, completion: @escaping ([URL]?) -> Void)
    func chooseDestination(suggestedName: String, completion: @escaping (URL?) -> Void)
    func alert(_ message: String, completion: @escaping () -> Void)
    func confirm(_ message: String, completion: @escaping (Bool) -> Void)
    func prompt(_ message: String, defaultText: String?, completion: @escaping (String?) -> Void)
    func openExternally(_ url: URL)
    func reportError(_ message: String)
}

@MainActor
public final class NativePresenter: ShellPresenter {
    public weak var window: NSWindow?
    public init() {}

    public func chooseFiles(multiple: Bool, directories: Bool, completion: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = multiple
        panel.canChooseDirectories = directories
        panel.canChooseFiles = !directories
        run(panel) { completion($0 ? panel.urls : nil) }
    }

    public func chooseDestination(suggestedName: String, completion: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedName
        panel.canCreateDirectories = true
        run(panel) { completion($0 ? panel.url : nil) }
    }

    private func run(_ panel: NSSavePanel, completion: @escaping (Bool) -> Void) {
        if let window, window.attachedSheet == nil {
            panel.beginSheetModal(for: window) { completion($0 == .OK) }
        } else {
            completion(panel.runModal() == .OK)
        }
    }

    private func makeAlert(_ message: String, cancellable: Bool) -> NSAlert {
        let alert = NSAlert()
        alert.messageText = "OpenRadioInspector"
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        if cancellable { alert.addButton(withTitle: "Отмена / Cancel") }
        return alert
    }

    public func alert(_ message: String, completion: @escaping () -> Void) {
        makeAlert(message, cancellable: false).runModal()
        completion()
    }

    public func confirm(_ message: String, completion: @escaping (Bool) -> Void) {
        completion(makeAlert(message, cancellable: true).runModal() == .alertFirstButtonReturn)
    }

    public func prompt(_ message: String, defaultText: String?, completion: @escaping (String?) -> Void) {
        let alert = makeAlert(message, cancellable: true)
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.window.initialFirstResponder = field
        completion(alert.runModal() == .alertFirstButtonReturn ? field.stringValue : nil)
    }

    public func openExternally(_ url: URL) {
        NSWorkspace.shared.open(url)
    }

    public func reportError(_ message: String) {
        let alert = makeAlert(message, cancellable: false)
        alert.alertStyle = .warning
        if let window, window.attachedSheet == nil {
            alert.beginSheetModal(for: window)
        } else {
            alert.runModal()
        }
    }
}

/// A WKWebView confined to one origin.
@MainActor
public final class WebShell: NSObject, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    public let webView: WKWebView
    public var onLoadFailure: ((String) -> Void)?
    public var onLoadFinished: (() -> Void)?

    private let presenter: ShellPresenter
    private var policy: NavigationPolicy?
    private var startURL: URL?
    private var downloads: [ObjectIdentifier: (WKDownload, StagedDownload)] = [:]
    private var crashes = CrashBudget()
    private var navigating = false

    public init(presenter: ShellPresenter, dataStore: WKWebsiteDataStore? = nil, developerTools: Bool = false) {
        self.presenter = presenter
        let config = WKWebViewConfiguration()
        config.websiteDataStore = dataStore ?? .default()
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1440, height: 900), configuration: config)
        super.init()
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsMagnification = true
        webView.allowsBackForwardNavigationGestures = true
        if #available(macOS 13.3, *) { webView.isInspectable = developerTools }
    }

    public func load(_ url: URL) {
        guard let origin = WebOrigin(url) else { return }
        policy = NavigationPolicy(origin: origin)
        startURL = url
        crashes = CrashBudget()
        webView.load(URLRequest(url: url))
    }

    public func home() {
        if let startURL { webView.load(URLRequest(url: startURL)) }
    }

    public func reload() {
        if let current = webView.url, WebOrigin(current) == policy?.origin, policy != nil {
            webView.reload()
        } else {
            home()
        }
    }

    public func stop() {
        navigating = false
        policy = nil
        startURL = nil
        webView.stopLoading()
        for (download, staged) in downloads.values {
            download.cancel { _ in staged.discard() }
        }
        downloads.removeAll()
    }

    private func isTrusted(_ frame: WKFrameInfo) -> Bool {
        let source = frame.securityOrigin
        guard let policy else { return false }
        return WebOrigin(scheme: source.protocol, host: source.host, port: source.port) == policy.origin
    }

    // MARK: Navigation

    /// Same-document fragment navigations produce no commit callback.
    private func isFragmentChange(_ url: URL?) -> Bool {
        guard let url, url.fragment != nil, let current = webView.url else { return false }
        func page(_ u: URL) -> Substring { u.absoluteString.prefix { $0 != "#" } }
        return page(url) == page(current)
    }

    public func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                        decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void) {
        guard let policy else { return decisionHandler(.cancel) }
        let frame: NavigationFrame = action.targetFrame.map { $0.isMainFrame ? .main : .sub } ?? .newWindow
        // WebKit re-asks for redirects with the original type; a redirect off-origin is never a user click.
        let redirected = frame == .main && navigating
        let decision = policy.decide(url: action.request.url, frame: frame,
                                     isDownload: action.shouldPerformDownload,
                                     userActivated: action.navigationType == .linkActivated && !redirected)
        if frame == .main {
            navigating = decision == .allow && !isFragmentChange(action.request.url)
        }
        switch decision {
        case .allow: decisionHandler(.allow)
        case .download: decisionHandler(.download)
        case .cancel: decisionHandler(.cancel)
        case .openInPlace(let url):
            decisionHandler(.cancel)
            webView.load(URLRequest(url: url))
        case .openExternally(let url):
            decisionHandler(.cancel)
            presenter.openExternally(url)
        }
    }

    public func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                        decisionHandler: @escaping @MainActor @Sendable (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition")
        let decision = policy?.decideResponse(url: response.response.url, isMainFrame: response.isForMainFrame,
                                              canShow: response.canShowMIMEType, contentDisposition: disposition)
        switch decision {
        case .allow?: decisionHandler(.allow)
        case .download?: decisionHandler(.download)
        default: decisionHandler(.cancel)
        }
    }

    public func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        navigating = false
        onLoadFinished?()
    }

    public func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        handle(error)
    }

    public func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        handle(error)
    }

    private func handle(_ error: Error) {
        navigating = false
        let error = error as NSError
        if error.domain == NSURLErrorDomain && error.code == NSURLErrorCancelled { return }
        // 102: frame load interrupted by a policy change (download or blocked link); 204: media handled by plug-in.
        if error.domain == "WebKitErrorDomain" && (error.code == 102 || error.code == 204) { return }
        guard policy != nil else { return }
        onLoadFailure?(error.localizedDescription)
    }

    public func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        navigating = false
        guard policy != nil else { return }
        if crashes.allowReload() {
            reload()
        } else {
            onLoadFailure?("Процесс WebKit неоднократно завершился. / The WebKit process keeps terminating.")
        }
    }

    public func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        navigating = false
    }

    // MARK: UI delegate

    public func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                        for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        nil
    }

    public func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                        initiatedByFrame frame: WKFrameInfo,
                        completionHandler: @escaping @MainActor @Sendable ([URL]?) -> Void) {
        guard isTrusted(frame) else { return completionHandler(nil) }
        presenter.chooseFiles(multiple: parameters.allowsMultipleSelection,
                              directories: parameters.allowsDirectories) { completionHandler($0) }
    }

    public func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                        initiatedByFrame frame: WKFrameInfo,
                        completionHandler: @escaping @MainActor @Sendable () -> Void) {
        guard isTrusted(frame) else { return completionHandler() }
        presenter.alert(message) { completionHandler() }
    }

    public func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                        initiatedByFrame frame: WKFrameInfo,
                        completionHandler: @escaping @MainActor @Sendable (Bool) -> Void) {
        guard isTrusted(frame) else { return completionHandler(false) }
        presenter.confirm(message) { completionHandler($0) }
    }

    public func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
                        defaultText: String?, initiatedByFrame frame: WKFrameInfo,
                        completionHandler: @escaping @MainActor @Sendable (String?) -> Void) {
        guard isTrusted(frame) else { return completionHandler(nil) }
        presenter.prompt(prompt, defaultText: defaultText) { completionHandler($0) }
    }

    // MARK: Downloads

    public func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    public func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    public func download(_ download: WKDownload, willPerformHTTPRedirection response: HTTPURLResponse,
                         newRequest request: URLRequest,
                         decisionHandler: @escaping @MainActor @Sendable (WKDownload.RedirectPolicy) -> Void) {
        let target = request.url.flatMap { WebOrigin($0) }
        decisionHandler(target != nil && target == policy?.origin ? .allow : .cancel)
    }

    public func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                         suggestedFilename: String,
                         completionHandler: @escaping @MainActor @Sendable (URL?) -> Void) {
        presenter.chooseDestination(suggestedName: DownloadNaming.sanitize(suggestedFilename)) { [weak self] url in
            guard let self, let url else { return completionHandler(nil) }
            do {
                let staged = try StagedDownload(destination: url)
                self.downloads[ObjectIdentifier(download)] = (download, staged)
                completionHandler(staged.staging)
            } catch {
                completionHandler(nil)
                self.presenter.reportError(error.localizedDescription)
            }
        }
    }

    public func downloadDidFinish(_ download: WKDownload) {
        guard let (_, staged) = downloads.removeValue(forKey: ObjectIdentifier(download)) else { return }
        do {
            try staged.commit()
        } catch {
            presenter.reportError("Не удалось сохранить файл. / Could not save the file.\n\(error.localizedDescription)")
        }
    }

    public func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        guard let (_, staged) = downloads.removeValue(forKey: ObjectIdentifier(download)) else { return }
        staged.discard()
        presenter.reportError("Загрузка не удалась. / Download failed.\n\(error.localizedDescription)")
    }
}
