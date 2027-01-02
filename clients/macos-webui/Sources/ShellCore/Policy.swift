import Foundation
#if canImport(Glibc)
import Glibc
#endif

/// The single web origin the shell is allowed to display.
public struct WebOrigin: Equatable, Sendable {
    public let scheme: String
    public let host: String
    public let port: Int

    public init?(scheme: String, host: String, port: Int?) {
        let scheme = scheme.lowercased()
        guard scheme == "http" || scheme == "https", !host.isEmpty else { return nil }
        self.scheme = scheme
        self.host = host.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        let fallback = scheme == "https" ? 443 : 80
        let resolved = (port ?? 0) == 0 ? fallback : port!
        guard (1...65535).contains(resolved) else { return nil }
        self.port = resolved
    }

    public init?(_ url: URL) {
        guard let scheme = url.scheme, let host = url.host,
              url.user == nil, url.password == nil else { return nil }
        self.init(scheme: scheme, host: host, port: url.port)
    }

    /// Origin of an http(s) URL or of a `blob:` URL minted by such a page.
    public static func ofResource(_ url: URL) -> WebOrigin? {
        if url.scheme?.lowercased() == "blob" {
            let inner = String(url.absoluteString.dropFirst("blob:".count))
            return URL(string: inner).flatMap { WebOrigin($0) }
        }
        return WebOrigin(url)
    }
}

public enum NavigationDecision: Equatable {
    case allow
    case download
    case openInPlace(URL)
    case openExternally(URL)
    case cancel
}

public enum NavigationFrame {
    case main, sub, newWindow
}

public struct NavigationPolicy {
    public let origin: WebOrigin

    public init(origin: WebOrigin) { self.origin = origin }

    public func decide(url: URL?, frame: NavigationFrame, isDownload: Bool, userActivated: Bool) -> NavigationDecision {
        guard let url, let scheme = url.scheme?.lowercased() else { return .cancel }
        let trusted = WebOrigin.ofResource(url) == origin

        if isDownload {
            return trusted || scheme == "data" ? .download : .cancel
        }
        if trusted {
            // A blob is export data; showing it would strand the user without a page.
            if scheme == "blob" { return frame == .sub ? .allow : .download }
            return frame == .newWindow ? .openInPlace(url) : .allow
        }
        if scheme == "about" {
            let value = url.absoluteString.lowercased()
            return frame == .sub && (value == "about:blank" || value == "about:srcdoc") ? .allow : .cancel
        }
        guard frame != .sub, userActivated else { return .cancel }
        if scheme == "mailto" { return .openExternally(url) }
        if WebOrigin(url) != nil { return .openExternally(url) }
        return .cancel
    }

    public func decideResponse(url: URL?, isMainFrame: Bool, canShow: Bool, contentDisposition: String?) -> NavigationDecision {
        guard let url else { return .cancel }
        if !isMainFrame && url.scheme?.lowercased() == "about" { return .allow }
        guard WebOrigin.ofResource(url) == origin else { return .cancel }
        let disposition = contentDisposition?
            .split(separator: ";").first?
            .trimmingCharacters(in: .whitespaces).lowercased()
        if disposition == "attachment" || !canShow {
            return isMainFrame ? .download : .cancel
        }
        return .allow
    }
}

public enum DownloadNaming {
    public static func sanitize(_ suggested: String) -> String {
        let last = suggested.split(whereSeparator: { $0 == "/" || $0 == "\\" }).last.map(String.init) ?? ""
        var scalars = String.UnicodeScalarView()
        for scalar in last.unicodeScalars where !CharacterSet.controlCharacters.contains(scalar) {
            scalars.append(scalar == ":" ? "_" : scalar)
        }
        var name = String(scalars).trimmingCharacters(in: .whitespacesAndNewlines)
        while name.hasPrefix(".") { name.removeFirst() }
        while name.utf8.count > 200 { name.removeLast() }
        return name.isEmpty ? "openradioinspector-export" : name
    }
}

/// Downloads land in a private staging directory and replace the chosen file only on success.
public struct StagedDownload {
    public let destination: URL
    public let staging: URL
    private let directory: URL

    public init(destination: URL) throws {
        self.destination = destination
        let fm = FileManager.default
        #if os(macOS)
        directory = try fm.url(for: .itemReplacementDirectory, in: .userDomainMask,
                               appropriateFor: destination, create: true)
        #else
        directory = destination.deletingLastPathComponent()
            .appendingPathComponent(".ori-download-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: directory, withIntermediateDirectories: false,
                               attributes: [.posixPermissions: 0o700])
        #endif
        staging = directory.appendingPathComponent("payload")
    }

    public func commit() throws {
        defer { discard() }
        #if os(macOS)
        let fm = FileManager.default
        if fm.fileExists(atPath: destination.path) {
            _ = try fm.replaceItemAt(destination, withItemAt: staging)
        } else {
            try fm.moveItem(at: staging, to: destination)
        }
        #else
        // replaceItemAt is unreliable in some swift-corelibs-foundation releases.
        guard rename(staging.path, destination.path) == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        #endif
    }

    public func discard() {
        try? FileManager.default.removeItem(at: directory)
    }
}

/// Bounds automatic reloads after repeated WebContent crashes.
public struct CrashBudget {
    private var crashes: [Date] = []
    public init() {}

    public mutating func allowReload(now: Date = Date()) -> Bool {
        crashes = crashes.filter { now.timeIntervalSince($0) < 60 }
        crashes.append(now)
        return crashes.count <= 3
    }
}
