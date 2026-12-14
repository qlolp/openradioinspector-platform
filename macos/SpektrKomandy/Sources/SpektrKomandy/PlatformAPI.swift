import Foundation
import struct ORIContracts.JSONObject
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

public enum PlatformError: Error, Equatable, Sendable {
    case invalidURL(String)
    case connection(String)
    case http(status: Int, code: String, message: String)
    case responseTooLarge
    case invalidResponse(String)
    case invalidCommand(String)
}

extension PlatformError: LocalizedError {
    public var errorDescription: String? {
        switch self {
        case .invalidURL(let message), .invalidResponse(let message),
             .invalidCommand(let message):
            return message
        case .connection(let message):
            return "Сервер недоступен: \(message)"
        case .http(_, _, let message):
            return message
        case .responseTooLarge:
            return "Ответ сервера превышает допустимый размер"
        }
    }
}

public struct PlatformBaseURL: Equatable, Sendable {
    public let root: URL
    public let runtimeInstanceID: String?
    public var isLoopback: Bool { root.host.map(platformLoopbackHost) ?? false }
    private let apiRootPath: String

    public init(_ text: String, runtimeInstanceID: String? = nil) throws {
        if let owner = runtimeInstanceID {
            guard !owner.isEmpty, owner.utf8.count <= 128, owner.utf8.allSatisfy({ (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 95 || $0 == 45 }) else { throw PlatformError.invalidURL("Invalid runtime owner") }
        }
        self.runtimeInstanceID = runtimeInstanceID
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard var components = URLComponents(string: value),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              components.host != nil else {
            throw PlatformError.invalidURL("Адрес сервера должен начинаться с http:// или https://")
        }
        guard components.user == nil, components.password == nil else {
            throw PlatformError.invalidURL("Учётные данные в адресе сервера не поддерживаются")
        }
        components.scheme = scheme
        if scheme == "http", !platformLoopbackHost(components.host!) {
            throw PlatformError.invalidURL("Для не-loopback сервера требуется https://")
        }
        guard components.query == nil, components.fragment == nil else {
            throw PlatformError.invalidURL("Адрес сервера не должен содержать query или fragment")
        }
        var path = components.percentEncodedPath
        while path.count > 1 && path.hasSuffix("/") { path.removeLast() }
        if path.hasSuffix("/api/v1") { path.removeLast("/api/v1".count) }
        if path == "/" { path = "" }
        components.percentEncodedPath = path
        guard let url = components.url else {
            throw PlatformError.invalidURL("Некорректный адрес сервера")
        }
        root = url
        apiRootPath = path
    }

    func endpoint(path: String, query: [URLQueryItem] = []) throws -> URL {
        var components = URLComponents(url: root, resolvingAgainstBaseURL: false)
        let scope = runtimeInstanceID.map { "/instances/" + $0 } ?? ""
        components?.percentEncodedPath = apiRootPath + "/api/v1" + scope + path
        if query.isEmpty {
            components?.percentEncodedQuery = nil
        } else {
            var allowed = CharacterSet.alphanumerics
            allowed.insert(charactersIn: "-._~")
            func escaped(_ value: String) -> String {
                value.addingPercentEncoding(withAllowedCharacters: allowed) ?? value
            }
            components?.percentEncodedQuery = query.map {
                "\(escaped($0.name))=\(escaped($0.value ?? ""))"
            }.joined(separator: "&")
        }
        guard let url = components?.url else {
            throw PlatformError.invalidURL("Не удалось сформировать адрес API")
        }
        return url
    }
}

private func platformLoopbackHost(_ host: String) -> Bool {
    var normalized = host.lowercased()
    if normalized.hasPrefix("["), normalized.hasSuffix("]") {
        normalized.removeFirst(); normalized.removeLast()
    }
    if normalized == "localhost" || normalized == "::1" { return true }
    let octets = normalized.split(separator: ".", omittingEmptySubsequences: false)
    guard octets.count == 4, octets[0] == "127" else { return false }
    return octets.allSatisfy { part in
        guard let value = Int(part), (0...255).contains(value) else { return false }
        return true
    }
}

private func platformSameOrigin(_ first: URL, _ second: URL) -> Bool {
    first.scheme?.lowercased() == second.scheme?.lowercased()
        && first.host?.lowercased() == second.host?.lowercased()
        && first.port == second.port
}

class PlatformRedirectGuard: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

protocol PlatformCompletingResponse: AnyObject, Sendable {
    var completion: ((Result<(Data, URLResponse), Error>) -> Void)? { get set }
    func cancel()
}

/// Both bounded HTTP readers share this continuation/transport lifetime. The
/// start callback is synchronous; cancellation can race registration or resume.
func platformAwaitResponse(_ delegate: any PlatformCompletingResponse,
    invalidate: @Sendable () -> Void, start: @Sendable () -> Void) async throws -> (Data, URLResponse) {
    let value: (Data, URLResponse) = try await withTaskCancellationHandler {
        try Task.checkCancellation()
        return try await withCheckedThrowingContinuation { continuation in
            delegate.completion = { continuation.resume(with: $0) }
            if Task.isCancelled { delegate.cancel() }
            else { start() }
        }
    } onCancel: {
        // URLSession need not emit a completion after an invalidation/resume
        // race. Finish the once-safe continuation independently of transport.
        delegate.cancel()
        invalidate()
    }
    // A response can win the once-only callback just before cancellation.
    // Do not publish that queued body from an operation cancelled before return.
    try Task.checkCancellation()
    return value
}

final class PlatformResponseDelegate: NSObject, URLSessionDataDelegate, PlatformCompletingResponse, @unchecked Sendable {
    private let maximumBytes: Int
    private let readerTrust: PlatformReaderTrust?
    private var response: URLResponse?
    private var body = Data()
    private let completionLock = NSLock()
    private var finished = false
    private var pendingResult: Result<(Data, URLResponse), Error>?
    private var callback: ((Result<(Data, URLResponse), Error>) -> Void)?
    var completion: ((Result<(Data, URLResponse), Error>) -> Void)? {
        get {
            completionLock.lock(); defer { completionLock.unlock() }
            return callback
        }
        set {
            completionLock.lock()
            if let pending = pendingResult, let installed = newValue {
                pendingResult = nil
                completionLock.unlock()
                installed(pending)
                return
            }
            if !finished { callback = newValue }
            completionLock.unlock()
        }
    }

    init(maximumBytes: Int, readerTrust: PlatformReaderTrust? = nil) {
        self.maximumBytes = maximumBytes
        self.readerTrust = readerTrust
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let result = readerTrust?.evaluate(challenge) ?? (.performDefaultHandling, nil)
        completionHandler(result.0, result.1)
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }

    private func finish(_ result: Result<(Data, URLResponse), Error>) {
        completionLock.lock()
        guard !finished else { completionLock.unlock(); return }
        finished = true
        let installed = callback
        callback = nil
        if installed == nil { pendingResult = result }
        completionLock.unlock()
        // A continuation or UI callback may re-enter; never call it under lock.
        installed?(result)
    }

    func cancel() {
        finish(.failure(CancellationError()))
    }

    func urlSession(
        _ session: URLSession,
        dataTask: URLSessionDataTask,
        didReceive response: URLResponse,
        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
    ) {
        self.response = response
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        body.append(data)
        if body.count > maximumBytes {
            finish(.failure(PlatformError.responseTooLarge))
            dataTask.cancel()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error {
            finish(.failure(PlatformError.connection(error.localizedDescription)))
            return
        }
        guard let response else {
            finish(.failure(PlatformError.connection("Ответ сервера не получен")))
            return
        }
        finish(.success((body, response)))
    }
}

/// Collects at most `limit` bytes of an endless delivery stream, then cancels.
final class PlatformPrefixDelegate: NSObject, URLSessionDataDelegate, PlatformCompletingResponse, @unchecked Sendable {
    private let limit: Int
    private var response: URLResponse?
    private var body = Data()
    private let completionLock = NSLock()
    private var finished = false
    private var pendingResult: Result<(Data, URLResponse), Error>?
    private var callback: ((Result<(Data, URLResponse), Error>) -> Void)?
    var completion: ((Result<(Data, URLResponse), Error>) -> Void)? {
        get {
            completionLock.lock(); defer { completionLock.unlock() }
            return callback
        }
        set {
            completionLock.lock()
            if let pending = pendingResult, let installed = newValue {
                pendingResult = nil
                completionLock.unlock()
                installed(pending)
                return
            }
            if !finished { callback = newValue }
            completionLock.unlock()
        }
    }


    init(limit: Int) {
        self.limit = limit
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }

    private func finish(_ result: Result<(Data, URLResponse), Error>) {
        completionLock.lock()
        guard !finished else { completionLock.unlock(); return }
        finished = true
        let installed = callback
        callback = nil
        if installed == nil { pendingResult = result }
        completionLock.unlock()
        // A continuation or UI callback may re-enter; never call it under lock.
        installed?(result)
    }

    func cancel() {
        finish(.failure(CancellationError()))
    }

    func urlSession(
        _ session: URLSession,
        dataTask: URLSessionDataTask,
        didReceive response: URLResponse,
        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
    ) {
        completionLock.lock()
        let accepting = !finished
        if accepting { self.response = response }
        completionLock.unlock()
        completionHandler(accepting ? .allow : .cancel)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        completionLock.lock()
        guard !finished else { completionLock.unlock(); return }
        body.append(data)
        let prefix = body.count >= limit ? Data(body.prefix(limit)) : nil
        let response = self.response
        completionLock.unlock()
        if let prefix, let response {
            finish(.success((prefix, response)))
            dataTask.cancel()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        completionLock.lock()
        let response = self.response, body = self.body
        completionLock.unlock()
        guard !finished else { return }
        if let error {
            finish(.failure(PlatformError.connection(error.localizedDescription)))
            return
        }
        guard let response else {
            finish(.failure(PlatformError.connection("Ответ сервера не получен")))
            return
        }
        finish(.success((body, response)))
    }
}

final class PlatformDownloadDelegate: NSObject, URLSessionDownloadDelegate, @unchecked Sendable {
    private let stagingURL: URL
    private var finished = false
    var completion: ((URLResponse?, URL?, Error?) -> Void)?

    init(stagingURL: URL) { self.stagingURL = stagingURL }

    private func finish(_ response: URLResponse?, _ location: URL?, _ error: Error?) {
        guard !finished else { return }
        finished = true
        completion?(response, location, error)
        completion = nil
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didFinishDownloadingTo location: URL
    ) {
        do {
            // URLSession removes its temporary file when this callback returns.
            try FileManager.default.moveItem(at: location, to: stagingURL)
            finish(downloadTask.response, stagingURL, nil)
        } catch {
            finish(downloadTask.response, nil, error)
        }
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        didCompleteWithError error: Error?
    ) {
        finish(task.response, nil, error)
    }
}

public struct PlatformInterval: Codable, Equatable, Sendable {
    public let startedAt: String
    public let endedAt: String
    public init(startedAt: String, endedAt: String) {
        self.startedAt = startedAt; self.endedAt = endedAt
    }
}

public struct PlatformStream: Decodable, Identifiable, Equatable, Sendable {
    private struct Settings: Decodable, Equatable, Sendable {
        let adapter: String?
        let surveyStepHz: Int?
        let receiveProfile: String?
        struct FastScan: Decodable, Equatable, Sendable { let cyclic: Bool? }
        let fastScan: FastScan?
        private(set) var hasZS407Survey = false
        private(set) var zs407Period: Double?
        private(set) var zs407Survey: PlatformZS407Survey?
        private(set) var zs407Monitor: PlatformZS407Monitor?
        private(set) var hasZS407Monitor = false
        private enum Keys: CodingKey {
            case adapter, surveyStepHz, fastScan, receiveProfile, zs407Survey, zs407Monitor, periodS
            case startHz, stopHz, points, rbwHz
        }
        init(adapter: String) { self.adapter = adapter; surveyStepHz = nil; fastScan = nil; receiveProfile = nil }
        init(from decoder: Decoder) throws {
            // Other adapters can store their own JSON. Keep those sessions browsable.
            guard let fields = try? decoder.container(keyedBy: Keys.self) else {
                adapter = ""
                receiveProfile = nil
                surveyStepHz = nil
                fastScan = nil
                return
            }
            adapter = fields.contains(.adapter) ? (try? fields.decode(String.self, forKey: .adapter)) ?? "" : nil
            receiveProfile = fields.contains(.receiveProfile) ? (try? fields.decode(String.self, forKey: .receiveProfile)) ?? "" : nil
            surveyStepHz = try? fields.decode(Int.self, forKey: .surveyStepHz)
            fastScan = try? fields.decode(FastScan.self, forKey: .fastScan)
            hasZS407Survey = fields.contains(.zs407Survey)
            hasZS407Monitor = fields.contains(.zs407Monitor)
            if hasZS407Survey, !fields.contains(.startHz), !fields.contains(.stopHz),
               !fields.contains(.points), !fields.contains(.rbwHz) {
                // Existing sessions may use the core default or another valid period.
                let period = fields.contains(.periodS) ? (try? fields.decode(Double.self, forKey: .periodS)) : 0.25
                if let period, (0...3600).contains(period) {
                    zs407Period = period
                    zs407Survey = try? fields.decode(PlatformZS407Survey.self, forKey: .zs407Survey)
                    if let plan = zs407Survey, hasZS407Monitor {
                        if let monitor = try? fields.decode(PlatformZS407Monitor.self, forKey: .zs407Monitor),
                           (try? monitor.validate(for: plan)) != nil {
                            zs407Monitor = monitor
                        } else { zs407Survey = nil }
                    } else if (zs407Survey?.learn ?? 0) > 30 {
                        zs407Survey = nil
                    }
                }
            }
        }
    }
    private let settings: Settings?
    fileprivate var adapter: String? { settings?.adapter }
    public let id: String
    public let device: String
    public let role: String
    public let levelUnit: String
    public let state: String
    public let capabilities: [String]
    public let port: String?

    public init(id: String, device: String, role: String, levelUnit: String, state: String,
                capabilities: [String], port: String? = nil, adapter: String? = nil) {
        self.id = id
        self.device = device
        self.role = role
        self.levelUnit = levelUnit
        self.state = state
        self.capabilities = capabilities
        self.port = port
        self.settings = adapter.map { Settings(adapter: $0) }
    }

    public var isReceiver: Bool { role == "receiver" }
    public var isCyclicARDV1: Bool {
        isReceiver && levelUnit == "s_meter_count" && settings?.fastScan?.cyclic == true
    }
    public var isDbmAnalyzer: Bool {
        role == "spectrum_analyzer" && levelUnit == "dBm"
    }
    public var isRFExplorer3G: Bool {
        guard isDbmAnalyzer else { return false }
        if let adapter { return adapter == PlatformRFExplorerConfiguration.adapter }
        return device == PlatformRFExplorerConfiguration.device
    }
    public var rfExplorerSurveyStepHz: Int? { isRFExplorer3G ? settings?.surveyStepHz : nil }
    public var isTinySAAnalyzer: Bool {
        guard isDbmAnalyzer else { return false }
        if let adapter { return adapter == "tinysa-serial" || adapter == "tinysa-sim" }
        return ["tinysa", "tinysa ultra"].contains(device.lowercased())
    }
    public var isZS407: Bool {
        isDbmAnalyzer && adapter == "tinysa-serial" && settings?.receiveProfile == PlatformTinySAProfile.zs407.rawValue
    }
    public var zs407Survey: PlatformZS407Survey? { isZS407 ? settings?.zs407Survey : nil }
    public var zs407Monitor: PlatformZS407Monitor? { isZS407 ? settings?.zs407Monitor : nil }
    public var zs407Period: Double? { zs407Survey == nil ? nil : settings?.zs407Period }
    /// A malformed survey must not fall back to an ordinary single-window session.
    public func matchesZS407(survey: PlatformZS407Survey?) -> Bool {
        isZS407 && settings?.hasZS407Survey == (survey != nil) && zs407Survey == survey &&
            settings?.hasZS407Monitor == (zs407Monitor != nil)
    }
    /// The absence of a profile is the legacy ZS405 contract. Never infer manual
    /// control support from a label when the stream carries a different profile.
    public var allowsTinySAControls: Bool {
        isTinySAAnalyzer && settings?.hasZS407Survey != true &&
            (settings?.receiveProfile == nil || settings?.receiveProfile == PlatformTinySAProfile.zs405.rawValue)
    }
    public var tuneModes: [String] {
        capabilities.contains("hardware_decode") ? ["FM", "AM", "DMR", "TETRA"] : ["FM", "AM"]
    }
}

public struct PlatformSession: Decodable, Identifiable, Equatable, Sendable {
    public let id: String
    public private(set) var createdAt: String? = nil
    public let name: String
    public let state: String
    public let streams: [PlatformStream]
    public let metadata: [String: MonitoringValue]?

    public var dutyPlan: String? {
        let plan = metadata?["duty_plan"]?.text
        return metadata?["receive_only"]?.bool == true && (plan == "crosscheck" || plan == "coverage_split") ? plan : nil
    }

    public var isDutyReplay: Bool { dutyPlan != nil && metadata?["replay"]?.bool == true }
}

public enum PlatformStopMode: String, Encodable, Sendable {
    case graceful, force
}

public struct PlatformWorker: Decodable, Equatable, Sendable {
    /// Adapters can publish unrelated settings in current. Read only RF state evidence.
    public struct Readback: Decodable, Equatable, Sendable {
        public let closed, profileVerified, settingsReadback, restartRequired: Bool?
        private enum Keys: CodingKey { case closed, profileVerified, settingsReadback, restartRequired }

        public init(from decoder: Decoder) throws {
            let values = try? decoder.container(keyedBy: Keys.self)
            closed = try? values?.decode(Bool.self, forKey: .closed)
            profileVerified = try? values?.decode(Bool.self, forKey: .profileVerified)
            settingsReadback = try? values?.decode(Bool.self, forKey: .settingsReadback)
            restartRequired = try? values?.decode(Bool.self, forKey: .restartRequired)
        }
    }
    public let streamId: String
    public let state: String
    public let alive: Bool
    public let lastError: String?
    public let stopping: Bool?
    public let stopMode: String?
    public let measurements: Int?
    public let consecutiveErrors: Int?
    public let startedAt: String?
    public let firstMeasurementAt: String?
    public let lastMeasurementAt: String?
    public let current: Readback?

    /// A single committed measurement on an older core is also the first of this worker run.
    public var firstCommittedMeasurementAt: String? {
        firstMeasurementAt ?? (measurements == 1 ? lastMeasurementAt : nil)
    }
}

public struct PlatformSweep: Decodable, Identifiable, Equatable, Sendable {
    public let id: String
    public let sessionId: String
    public let streamId: String
    public let interval: PlatformInterval
    public let frequenciesHz: [Int64]
    public let levels: [Double]
    public let levelUnit: String
    public let settings: [String: PlatformComparisonSetting]?

    private enum CodingKeys: String, CodingKey, Sendable {
        case id, sessionId, streamId, interval, frequenciesHz, levels, levelUnit, settings
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        sessionId = try container.decode(String.self, forKey: .sessionId)
        streamId = try container.decode(String.self, forKey: .streamId)
        interval = try container.decode(PlatformInterval.self, forKey: .interval)
        frequenciesHz = try container.decode([Int64].self, forKey: .frequenciesHz)
        levels = try container.decode([Double].self, forKey: .levels)
        levelUnit = try container.decode(String.self, forKey: .levelUnit)
        settings = try container.decodeIfPresent([String: PlatformComparisonSetting].self, forKey: .settings)
        guard !frequenciesHz.isEmpty, frequenciesHz.count == levels.count,
              frequenciesHz.allSatisfy({ $0 >= 0 }),
              levels.allSatisfy({ $0.isFinite }),
              zip(frequenciesHz, frequenciesHz.dropFirst()).allSatisfy({ $0 <= $1 }) else {
            throw DecodingError.dataCorruptedError(
                forKey: .levels, in: container,
                debugDescription: "Некорректные массивы частот и уровней"
            )
        }
    }

    init(measurementMetadata metadata: JSONObject, frequencies: [Int64], levels: [Double], settings: [String: PlatformComparisonSetting]?) throws {
        id = try measurementString(metadata, "id"); sessionId = try measurementString(metadata, "session_id")
        streamId = try measurementString(metadata, "stream_id"); interval = try measurementInterval(metadata)
        levelUnit = try measurementString(metadata, "level_unit"); self.settings = settings
        guard levelUnit == "dBm", !frequencies.isEmpty, frequencies.count == levels.count,
              frequencies.allSatisfy({ $0 >= 0 }), levels.allSatisfy(\.isFinite),
              zip(frequencies, frequencies.dropFirst()).allSatisfy({ $0 <= $1 }) else {
            throw PlatformMeasurementDisplayIssue.unsupportedMeasurement
        }
        frequenciesHz = frequencies; self.levels = levels
    }
}

public struct PlatformObservation: Decodable, Identifiable, Equatable, Sendable {
    public let id: String
    public let sessionId: String
    public let streamId: String
    public let interval: PlatformInterval
    public let frequencyHz: Int64
    public let mode: String
    public let levelUnit: String
    public let level: Double?
    public let squelchOpen: Bool?
    public let decodedMode: String?

    init(measurementMetadata metadata: JSONObject) throws {
        id = try measurementString(metadata, "id"); sessionId = try measurementString(metadata, "session_id")
        streamId = try measurementString(metadata, "stream_id"); interval = try measurementInterval(metadata)
        guard let hz = metadata["frequency_hz"], case let .integer(text) = hz, let value = Int64(text), value >= 0 else {
            throw PlatformMeasurementDisplayIssue.unsupportedFrequency
        }
        frequencyHz = value; mode = try measurementString(metadata, "mode"); levelUnit = try measurementString(metadata, "level_unit")
        if let value = metadata["level"], value != .null { level = try measurementLevel(value) } else { level = nil }
        if let value = metadata["squelch_open"], value != .null { squelchOpen = try value.requireBool() } else { squelchOpen = nil }
        if let value = metadata["decoded_mode"], value != .null { decodedMode = try value.requireString() } else { decodedMode = nil }
    }
}

public struct PlatformTuned: Decodable, Equatable, Sendable {
    public let frequencyHz: Int64
    public let mode: String
}

public struct PlatformTuneResult: Decodable, Equatable, Sendable {
    public let tuned: PlatformTuned
    public let worker: PlatformWorker
}

public struct PlatformPeak: Decodable, Equatable, Sendable {
    public let sweepId: String
    public let frequencyHz: Int64
    public let level: Double
    public let levelUnit: String
}

public struct PlatformSweepSummary: Decodable, Equatable, Sendable {
    public let count: Int
    public let firstStartedAt: String?
    public let lastStartedAt: String?
    public let levelUnits: [String]
    public let latest: PlatformSweep?
    public let latestPeak: PlatformPeak?
}

public struct PlatformObservationSummary: Decodable, Equatable, Sendable {
    public let count: Int
    public let firstStartedAt: String?
    public let lastStartedAt: String?
    public let levelUnits: [String]
    public let latest: PlatformObservation?
    public let squelchKnown: Int
    public let squelchOpen: Int
    public let squelchOpenRatio: Double?
}

public struct PlatformAnalyticsSummary: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String?
    public let archiveWide: Bool
    public let sweeps: PlatformSweepSummary
    public let observations: PlatformObservationSummary
}

/// Global archive status. Byte counts describe the logical SQLite database, not disk free space.
public struct PlatformArchiveCapacity: Decodable, Equatable, Sendable {
    public enum StorageMode: String, Decodable, Sendable { case sqlite, memory }
    public enum State: String, Decodable, Sendable { case unlimited, ok, warning, full, unavailable }

    public let storageMode: StorageMode
    public let databaseBytes: Int64?
    public let maxDatabaseBytes: Int64?
    public let remainingBytes: Int64?
    public let state: State
    public let warningThreshold: Double
    public let measurementWritesBlocked: Bool
    public let automaticDeletion: Bool

    private enum CodingKeys: String, CodingKey, Sendable {
        case storageMode, databaseBytes, maxDatabaseBytes, remainingBytes, state
        case warningThreshold, measurementWritesBlocked, automaticDeletion
    }

    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        storageMode = try values.decode(StorageMode.self, forKey: .storageMode)
        databaseBytes = try values.decode(Int64?.self, forKey: .databaseBytes)
        maxDatabaseBytes = try values.decode(Int64?.self, forKey: .maxDatabaseBytes)
        remainingBytes = try values.decode(Int64?.self, forKey: .remainingBytes)
        state = try values.decode(State.self, forKey: .state)
        warningThreshold = try values.decode(Double.self, forKey: .warningThreshold)
        measurementWritesBlocked = try values.decode(Bool.self, forKey: .measurementWritesBlocked)
        automaticDeletion = try values.decode(Bool.self, forKey: .automaticDeletion)
        guard [databaseBytes, maxDatabaseBytes, remainingBytes].compactMap({ $0 }).allSatisfy({ $0 >= 0 }) else {
            throw DecodingError.dataCorruptedError(
                forKey: .databaseBytes, in: values, debugDescription: "Некорректная ёмкость архива"
            )
        }
        guard !automaticDeletion, warningThreshold == 0.9 else {
            throw DecodingError.dataCorruptedError(
                forKey: .automaticDeletion, in: values,
                debugDescription: "Неподдерживаемая политика ёмкости архива"
            )
        }
        if [.ok, .warning, .full].contains(state) {
            guard storageMode == .sqlite, databaseBytes != nil,
                  let limit = maxDatabaseBytes, limit > 0, remainingBytes != nil else {
                throw DecodingError.dataCorruptedError(
                    forKey: .databaseBytes, in: values,
                    debugDescription: "Неполные данные ёмкости SQLite"
                )
            }
        }
    }
}

public struct PlatformArchiveExport: Equatable, Sendable {
    public let sessionId: String
    public let fileURL: URL
    public let sweeps: Int
    public let observations: Int
}

public struct PlatformSnapshot: Equatable, Sendable {
    public var session: PlatformSession
    public var workers: [PlatformWorker]
    public var sweeps: [PlatformSweep]
    public var observations: [PlatformObservation]
    public var candidates: [PlatformCandidate] = []
    public var investigations: [PlatformInvestigation] = []
    public var nextInvestigation: PlatformInvestigation?
    public var automaticHandoff: PlatformAutomaticStatus?
    public var automaticDetection: PlatformAutomaticStatus?
    public var automaticCompletion: PlatformAutomaticStatus?
    public var taskScheduler: PlatformTaskSchedulerStatus?
    public var taskSchedulerError: String?
    public var taskSchedulerTasks: [PlatformControlTask] = []
    public var taskSchedulerTasksError: String?
    public var archiveCapacity: PlatformArchiveCapacity?
    public var archiveCapacityError: String?
    public var analytics: PlatformAnalyticsSummary?
    public var analyticsError: String?
    public var workflowErrors: [String] = []
}

struct PlatformEnvelope<Value: Decodable>: Decodable {
    let data: Value

    private enum CodingKeys: String, CodingKey, Sendable {
        case contract, contractVersion, data
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let contract = try container.decode(String.self, forKey: .contract)
        let version = try container.decode(Int.self, forKey: .contractVersion)
        guard contract == "openradioinspector-platform", version == 1 else {
            throw PlatformError.invalidResponse("Неподдерживаемый контракт ответа сервера")
        }
        data = try container.decode(Value.self, forKey: .data)
    }
}

private struct PlatformErrorEnvelope: Decodable, Sendable {
    struct Detail: Decodable, Sendable { let code: String; let message: String }
    let error: Detail
}

private struct EmptyBody: Encodable, Sendable {}

private struct SessionDraft: Encodable, Sendable {
    let name: String
    let streams: [StreamDraft]
}

public enum PlatformSettingValue: Encodable, Equatable, Sendable {
    case string(String)
    case integer(Int)
    case floating(Double)
    case boolean(Bool)
    case object([String: PlatformSettingValue])
    case array([PlatformSettingValue])

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let value): try container.encode(value)
        case .integer(let value): try container.encode(value)
        case .floating(let value): try container.encode(value)
        case .boolean(let value): try container.encode(value)
        case .object(let value): try container.encode(value)
        case .array(let value): try container.encode(value)
        }
    }
}

private struct StreamDraft: Encodable, Sendable {
    let device: String
    let role: String
    let levelUnit: String
    let port: String?
    let capabilities: [String]
    let settings: [String: PlatformSettingValue]?
}

/// Without endpoints a single window follows the analyzer; a survey scans the active input's full range.
public struct PlatformRFExplorerConfiguration: Equatable, Sendable {
    public static let device = "RF Explorer 3G Combo"
    public static let surveySpacingHz = 10_000
    static let adapter = "rf-explorer-3g-serial"
    static let spectrumFeature = "rf_explorer_3g_spectrum"
    public let port: String
    public let startHz, stopHz, surveyStepHz: Int?

    public init(port: String, startHz: Int? = nil, stopHz: Int? = nil, surveyStepHz: Int? = nil) throws {
        let path = port.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !path.isEmpty, !path.contains("://"), !path.contains("\0") else {
            throw PlatformError.invalidCommand("Выберите физический последовательный порт RF Explorer.")
        }
        try Self.validateBounds(startHz: startHz, stopHz: stopHz, surveyStepHz: surveyStepHz)
        self.port = path
        self.startHz = startHz
        self.stopHz = stopHz
        self.surveyStepHz = surveyStepHz
    }

    public static func validateBounds(startHz: Int?, stopHz: Int?, surveyStepHz: Int?) throws {
        if let surveyStepHz, surveyStepHz != Self.surveySpacingHz {
            throw PlatformError.invalidCommand("Для автообзора RF Explorer доступен шаг 10 кГц.")
        }
        switch (startHz, stopHz) {
        case (nil, nil): break
        case let (start?, stop?) where start >= 15_000_000 && start < stop && stop <= 2_700_000_000
            && start.isMultiple(of: 1_000) && stop.isMultiple(of: 1_000):
            let span = stop - start
            if let surveyStepHz {
                guard span >= 1_110_000, span.isMultiple(of: surveyStepHz) else {
                    throw PlatformError.invalidCommand("Укажите не менее 1,110 МГц для обзора. Разность границ должна быть кратна 10 кГц.")
                }
            } else if !(112_000...600_000_000).contains(span) {
                throw PlatformError.invalidCommand("Одно окно RF Explorer должно охватывать от 0,112 до 600 МГц.")
            }
        default:
            throw PlatformError.invalidCommand("Введите обе границы в пределах 15…2700 МГц с точностью до 1 кГц. Конец должен быть выше начала.")
        }
    }

    public static func supportIssue(in features: Set<String>, survey: Bool) -> String? {
        guard features.contains(spectrumFeature) else { return "Подключённое ядро не поддерживает RF Explorer 3G Combo." }
        if survey && !features.contains("rf_explorer_10khz_survey") {
            return "Для автообзора 10 кГц обновите подключённое ядро. На этом ядре доступно измерение в одном окне."
        }
        return nil
    }
}

public enum PlatformTinySAProfile: String, Sendable {
    case zs405 = "tinysa-ultra-zs405-receive-v1"
    case zs407 = "tinysa-ultra-plus-zs407-receive-v1"

    public static func supportsZS407(_ features: Set<String>) -> Bool {
        features.contains("tinysa_zs407_receive") && features.contains("explicit_serial_adapters")
    }

    public static func supportsZS407Guard(_ features: Set<String>) -> Bool {
        supportsZS407(features) && features.contains("tinysa_zs407_guard")
    }
}

/// Versioned settings for a ZS407 site. The core alone owns reference samples.
public struct PlatformZS407Monitor: Decodable, Equatable, Sendable {
    public struct Rule: Decodable, Equatable, Sendable {
        public enum Kind: String, Decodable, CaseIterable, Sendable { case allowed, watch, limit, immediate }
        public let name: String
        public let kind: Kind
        public let startHz, stopHz: Int
        public let limitDbm: Double

        public init(name: String, kind: Kind, startHz: Int, stopHz: Int, limitDbm: Double) {
            self.name = name
            self.kind = kind
            self.startHz = startHz
            self.stopHz = stopHz
            self.limitDbm = limitDbm
        }

        fileprivate var setting: PlatformSettingValue {
            .object(["name": .string(name), "kind": .string(kind.rawValue), "start_hz": .integer(startHz),
                     "stop_hz": .integer(stopHz), "limit_dbm": .floating(limitDbm)])
        }
    }

    public let version: Int
    public let site, reference: String
    public let reuse: Bool
    public let rules: [Rule]
    public let priorityHz: Int?

    public init(site: String, reference: String, reuse: Bool, rules: [Rule], priorityHz: Int? = nil) {
        version = 1
        self.site = site
        self.reference = reference
        self.reuse = reuse
        self.rules = rules
        self.priorityHz = priorityHz
    }

    public func validate(for plan: PlatformZS407Survey) throws {
        func valid(_ title: String) -> Bool {
            (1...64).contains(title.unicodeScalars.count) && title == title.trimmingCharacters(in: .whitespacesAndNewlines)
                && title.rangeOfCharacter(from: .controlCharacters) == nil
        }
        guard version == 1, UUID(uuidString: reference) != nil else {
            throw PlatformError.invalidCommand("Выберите другую версию фона или начните новое обучение.")
        }
        guard plan.points <= 10_001 else {
            throw PlatformError.invalidCommand("Для охраны по месту выберите обзор до 10 001 точки.")
        }
        guard valid(site), rules.count <= 32 else {
            throw PlatformError.invalidCommand("Назовите место (1–64 символа). Можно задать до 32 правил.")
        }
        if let priorityHz {
            guard plan.stepHz == PlatformZS407Survey.fullRangeStepHz,
                  (plan.startHz...plan.stopHz).contains(priorityHz) else {
                throw PlatformError.invalidCommand("Приоритетная частота доступна в полном обзоре от 0,1 до 6000 МГц.")
            }
        }
        for (i, rule) in rules.enumerated() {
            guard valid(rule.name), rule.startHz >= plan.startHz, rule.stopHz <= plan.stopHz,
                  rule.startHz <= rule.stopHz, (-160...0).contains(rule.limitDbm) else {
                throw PlatformError.invalidCommand("Проверьте правило №\(i + 1). Нужны название (1–64 символа), частоты в пределах обзора и уровень от −160 до 0 дБм.")
            }
            let index = (rule.startHz - plan.startHz + plan.stepHz - 1) / plan.stepHz
            guard plan.startHz + index * plan.stepHz <= rule.stopHz else {
                throw PlatformError.invalidCommand("В полосе «\(rule.name)» нет ни одной точки обзора. Расширьте границы.")
            }
        }
    }

    fileprivate var setting: PlatformSettingValue {
        var raw: [String: PlatformSettingValue] = [
            "version": .integer(version), "site": .string(site), "reference": .string(reference),
            "reuse": .boolean(reuse), "rules": .array(rules.map(\.setting))
        ]
        raw["priority_hz"] = priorityHz.map(PlatformSettingValue.integer)
        return .object(raw)
    }
}

/// An explicitly selected, receive-only survey. Validate decoded plans just as strictly
/// as operator input, including the permission to change the instrument's Ultra mode.
public struct PlatformZS407Survey: Decodable, Equatable, Sendable {
    public static let fullRangeStepHz = (6_000_000_000 - 100_000) / 10_000
    public let startHz, stopHz, stepHz, rbwHz, learn, marginDb: Int
    public let ultra: Bool
    public var points: Int { (stopHz - startHz) / stepHz + 1 }
    public var windows: Int { (points + 289) / 290 }
    fileprivate static let period = 0.05

    public init(startHz: Int, stopHz: Int, stepHz: Int, rbwHz: Int = 30_000,
                ultra: Bool = false, learn: Int = 12, marginDb: Int = 15) throws {
        guard startHz >= 100_000, startHz < stopHz, stopHz <= 6_000_000_000 else {
            throw PlatformError.invalidCommand("Задайте возрастающие границы в пределах 0,1–6000 МГц.")
        }
        if stepHz == Self.fullRangeStepHz {
            guard startHz == 100_000, stopHz == 6_000_000_000, rbwHz == 850_000 else {
                throw PlatformError.invalidCommand("Шаг 599,99 кГц доступен только для 0,1–6000 МГц с RBW 850 кГц.")
            }
        } else {
            guard [30_000, 100_000, 1_000_000].contains(stepHz),
                  (stopHz - startHz).isMultiple(of: stepHz), (stopHz - startHz) / stepHz < 200_000 else {
                throw PlatformError.invalidCommand("Ширина диапазона должна делиться на шаг без остатка. Максимум 200 000 точек.")
            }
            guard rbwHz == 30_000 || (stepHz == 1_000_000 && rbwHz == 850_000) else {
                throw PlatformError.invalidCommand("Выберите RBW 30 кГц. При шаге 1 МГц также доступна полоса 850 кГц.")
            }
        }
        guard (4...30).contains(learn) || [90, 170].contains(learn), (3...30).contains(marginDb) else {
            throw PlatformError.invalidCommand("Выберите 4–30, 90 или 170 проходов фона и превышение от 3 до 30 дБ.")
        }
        guard ultra == (stopHz > 800_000_000) else {
            throw PlatformError.invalidCommand("Подтвердите включение Ultra для диапазона выше 800 МГц.")
        }
        self.startHz = startHz
        self.stopHz = stopHz
        self.stepHz = stepHz
        self.rbwHz = rbwHz
        self.ultra = ultra
        self.learn = learn
        self.marginDb = marginDb
    }

    private enum Keys: CodingKey { case startHz, stopHz, stepHz, rbwHz, ultra, learn, marginDb }

    public init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: Keys.self)
        try self.init(startHz: fields.decode(Int.self, forKey: .startHz),
                      stopHz: fields.decode(Int.self, forKey: .stopHz),
                      stepHz: fields.decode(Int.self, forKey: .stepHz),
                      rbwHz: fields.decode(Int.self, forKey: .rbwHz),
                      ultra: fields.decode(Bool.self, forKey: .ultra),
                      learn: fields.decode(Int.self, forKey: .learn),
                      marginDb: fields.decode(Int.self, forKey: .marginDb))
    }

    fileprivate var setting: PlatformSettingValue {
        .object(["start_hz": .integer(startHz), "stop_hz": .integer(stopHz),
                 "step_hz": .integer(stepHz), "rbw_hz": .integer(rbwHz),
                 "ultra": .boolean(ultra), "learn": .integer(learn), "margin_db": .integer(marginDb)])
    }
}

/// The conservative receive profile accepted by the shared core. These values
/// configure a new session; constructing it never opens a device.
public struct PlatformSerialReceiveConfiguration: Equatable, Sendable {
    public let startHz, stopHz, points, rbwHz: Int
    public init() {
        startHz = 88_000_000; stopHz = 108_000_000; points = 201; rbwHz = 10_000
    }
    public init(startHz: Int, stopHz: Int, points: Int, rbwHz: Int) throws {
        guard (100_000...800_000_000).contains(startHz), (100_000...800_000_000).contains(stopHz),
              stopHz > startHz, (2...290).contains(points), [10_000, 30_000].contains(rbwHz) else {
            throw PlatformError.invalidCommand("RX-профиль: 0,1–800 МГц, начало < конец, 2…290 точек, RBW 10 или 30 кГц.")
        }
        self.startHz = startHz; self.stopHz = stopHz; self.points = points; self.rbwHz = rbwHz
    }

    /// First physical window of a validated 10 kHz scan plan. Only the core
    /// can select the extended receive path after checking the instrument.
    public init(scanPlanStartHz start: Int, totalPoints: Int, rbwHz: Int) throws {
        guard (100_000...1_300_000_000).contains(start), totalPoints >= 2,
              totalPoints <= (1_300_000_000 - start) / 10_000 + 1,
              [10_000, 30_000].contains(rbwHz) else {
            throw PlatformError.invalidCommand("Сетка tinySA должна помещаться в 0,1–1300 МГц с шагом 10 кГц и RBW 10 или 30 кГц.")
        }
        let firstCount = totalPoints == 291 ? 289 : min(290, totalPoints)
        self.startHz = start
        self.stopHz = start + (firstCount - 1) * 10_000
        self.points = firstCount
        self.rbwHz = rbwHz
    }
}

private func platformArchiveCount(_ response: URLResponse, name: String) throws -> Int {
    guard let text = (response as? HTTPURLResponse)?.value(forHTTPHeaderField: name),
          let value = Int(text), value >= 0, String(value) == text else {
        throw PlatformError.invalidResponse("Ответ не содержит корректный \(name)")
    }
    return value
}

private struct PlatformArchiveHeader: Decodable, Sendable {
    let format: String
    let formatVersion: Int
    let sessionID: String

    private enum CodingKeys: String, CodingKey, Sendable {
        case format
        case formatVersion = "format_version"
        case sessionID = "session_id"
    }
}

private func platformValidateNDJSON(
    at fileURL: URL, sessionID: String, sweeps: Int, observations: Int
) throws {
    let handle = try FileHandle(forReadingFrom: fileURL)
    defer { try? handle.close() }
    // Keep only a chunk plus the current record in memory; the archive remains on disk.
    var hasHeader = false
    var tail = Data()
    var sweepCount = 0
    var observationCount = 0
    while true {
        let chunk = try handle.read(upToCount: 256 * 1024) ?? Data()
        if chunk.isEmpty { break }
        var lines = (tail + chunk).split(separator: 0x0A, omittingEmptySubsequences: false)
        tail = lines.removeLast()
        for line in lines {
            // Blank JSON whitespace lines are accepted by the archive-stream importer.
            if line.allSatisfy({ $0 == 0x20 || $0 == 0x09 || $0 == 0x0D }) { continue }
            let record: [String: Any]
            do {
                guard let object = try JSONSerialization.jsonObject(with: line) as? [String: Any] else {
                    throw PlatformError.invalidResponse("Строка NDJSON должна быть JSON-объектом")
                }
                record = object
            } catch {
                throw PlatformError.invalidResponse("Некорректная JSON-строка NDJSON")
            }
            if !hasHeader {
                // Typed decoding rejects JSON booleans that NSNumber can bridge to Int.
                guard Set(record.keys) == Set(["format", "format_version", "session_id"]),
                      let header = try? JSONDecoder().decode(PlatformArchiveHeader.self, from: Data(line)),
                      header.format == "openradioinspector-archive-ndjson",
                      header.formatVersion == 1, header.sessionID == sessionID else {
                    throw PlatformError.invalidResponse("Некорректный header NDJSON snapshot")
                }
                hasHeader = true
                continue
            }
            guard Set(record.keys) == Set(["kind", "measurement"]),
                  let measurement = record["measurement"] as? [String: Any],
                  let id = measurement["id"] as? String,
                  !id.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                throw PlatformError.invalidResponse("Некорректная запись NDJSON")
            }
            // The stream contract permits an omitted/null session_id, but not a foreign one.
            if let supplied = measurement["session_id"], !(supplied is NSNull),
               supplied as? String != sessionID {
                throw PlatformError.invalidResponse("Сеанс измерения NDJSON не совпадает с выбранным")
            }
            switch record["kind"] as? String {
            case "sweep": sweepCount += 1
            case "observation": observationCount += 1
            default: throw PlatformError.invalidResponse("Неизвестный kind записи NDJSON")
            }
        }
    }
    guard tail.isEmpty, hasHeader else {
        throw PlatformError.invalidResponse("Некорректный NDJSON snapshot")
    }
    guard sweepCount == sweeps, observationCount == observations else {
        throw PlatformError.invalidResponse("Число записей не совпадает с headers snapshot")
    }
}

/// One resource owner shared by all scoped views of the same transport.
/// Releasing a client must not invalidate a session another client still uses.
private final class PlatformClientTransport: @unchecked Sendable {
    let session: URLSession
    let usesInjectedSession: Bool
    // Scoped clients share this transport and its immutable bearer credential.
    private let scopeLock = NSLock()
    private var reader = false
    var readsMeasurementsOnly: Bool {
        get { scopeLock.withLock { reader } }
        set { scopeLock.withLock { reader = newValue } }
    }

    init(session: URLSession, usesInjectedSession: Bool) {
        self.session = session
        self.usesInjectedSession = usesInjectedSession
    }

    deinit { session.invalidateAndCancel() }
}

/// Immutable configuration; URLSession provides synchronized concurrent requests.
public final class PlatformClient: Sendable {
    public let baseURL: PlatformBaseURL
    private let transport: PlatformClientTransport
    private var session: URLSession { transport.session }
    private let credential: PlatformBearerCredential?
    private let readerTrust: PlatformReaderTrust?
    private var usesInjectedSession: Bool { transport.usesInjectedSession }
    var eventSessionConfiguration: URLSessionConfiguration { Self.cookieFreeConfiguration(session.configuration) }
    public var hasBearerCredential: Bool { credential != nil }
    public internal(set) var readsMeasurementsOnly: Bool {
        get { transport.readsMeasurementsOnly }
        set { transport.readsMeasurementsOnly = newValue }
    }
    private let maximumResponseBytes = 2_000_000

    public convenience init(baseURL: String, session: URLSession? = nil, credential: PlatformBearerCredential? = nil, runtimeInstanceID: String? = nil) throws {
        try self.init(baseURL: baseURL, session: session, credential: credential, runtimeInstanceID: runtimeInstanceID, readerTrust: nil)
    }

    init(baseURL: String, session: URLSession? = nil, credential: PlatformBearerCredential? = nil,
         runtimeInstanceID: String? = nil, readerTrust: PlatformReaderTrust?) throws {
        self.readerTrust = readerTrust
        self.baseURL = try PlatformBaseURL(baseURL, runtimeInstanceID: runtimeInstanceID)
        guard credential == nil || self.baseURL.root.scheme == "https" else {
            throw PlatformError.invalidURL("Сопряжённый клиент требует HTTPS")
        }
        self.credential = credential
        if let session {
            transport = PlatformClientTransport(session: session, usesInjectedSession: true)
        } else {
            transport = PlatformClientTransport(session: URLSession(
                configuration: Self.cookieFreeConfiguration(.ephemeral),
                delegate: PlatformRedirectGuard(),
                delegateQueue: nil
            ), usesInjectedSession: false)
        }
    }

    private init(cloning client: PlatformClient, runtimeInstanceID owner: String) throws {
        baseURL = try PlatformBaseURL(client.baseURL.root.absoluteString, runtimeInstanceID: owner)
        transport = client.transport; credential = client.credential; readerTrust = client.readerTrust
    }
    public func scoped(toRuntimeInstance owner: String) throws -> PlatformClient {
        try PlatformClient(cloning: self, runtimeInstanceID: owner)
    }
    public func verifyRuntimeOwner() async throws {
        guard let expected = baseURL.runtimeInstanceID else { throw PlatformError.invalidCommand("A private runtime owner is required") }
        struct Health: Decodable { let runtimeInstanceId: String? }
        let health: Health = try await get("/health")
        guard health.runtimeInstanceId == expected else { throw PlatformError.invalidResponse("HTTP peer does not match the privately verified runtime owner") }
    }

    private static func cookieFreeConfiguration(_ configuration: URLSessionConfiguration) -> URLSessionConfiguration {
        configuration.httpShouldSetCookies = false
        configuration.httpCookieStorage = nil
        configuration.httpAdditionalHeaders = configuration.httpAdditionalHeaders?.filter {
            let name = String(describing: $0.key).lowercased()
            return name != "cookie" && name != "authorization"
        }
        return configuration
    }

    /// Every native delivery path uses one explicit credential policy. WebKit's
    /// exchanged HttpOnly cookie belongs to its separate nonpersistent store.
    func authorize(_ request: inout URLRequest) throws {
        guard let url = request.url, platformSameOrigin(baseURL.root, url) else {
            throw PlatformError.invalidURL("Запрос к другому origin отклонён")
        }
        request.httpShouldHandleCookies = false
        request.setValue(nil, forHTTPHeaderField: "Cookie")
        request.setValue(nil, forHTTPHeaderField: "Authorization")
        credential?.authorize(&request)
    }

    public func listSessions() async throws -> [PlatformSession] {
        try await get("/sessions")
    }

    public func getSession(_ id: String) async throws -> PlatformSession {
        try await get("/sessions/\(Self.segment(id))")
    }

    public func createSession(name: String, simulated: Bool) async throws -> PlatformSession {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw PlatformError.invalidCommand("Название сеанса не должно быть пустым")
        }
        let analyzer = StreamDraft(
            device: "tinySA Ultra", role: "spectrum_analyzer", levelUnit: "dBm",
            port: simulated ? "sim://tinysa" : nil,
            capabilities: ["sweep", "waterfall"],
            settings: simulated ? ["adapter": .string("tinysa-sim")] : nil
        )
        let receiver = StreamDraft(
            device: "AR-DV1", role: "receiver", levelUnit: "s_meter_count",
            port: simulated ? "sim://ardv1" : nil,
            capabilities: ["tune", "audio", "hardware_decode"],
            settings: simulated ? ["adapter": .string("ardv1-sim")] : nil
        )
        return try await post("/sessions", body: SessionDraft(name: trimmed, streams: [analyzer, receiver]))
    }

    public func createSession(
        name: String, tinySAPort: String, receiverPort: String
    ) async throws -> PlatformSession {
        try await createSerialSession(name: name, tinySAPort: tinySAPort, ardv1Port: receiverPort)
    }

    public func requireZS407Support(guardMode: Bool = false, monitor: Bool = false) async throws {
        let features = try await workbenchFeatures()
        guard PlatformTinySAProfile.supportsZS407(features) else {
            throw PlatformError.invalidCommand("Для ZS407 нужен узел с поддержкой приёма tinySA Ultra+ через USB.")
        }
        if (guardMode || monitor) && !PlatformTinySAProfile.supportsZS407Guard(features) {
            throw PlatformError.invalidCommand("Узел не поддерживает обучение и охрану для ZS407.")
        }
        if monitor && !features.contains("tinysa_zs407_monitor") {
            throw PlatformError.invalidCommand("Обновите локальное ядро для работы с местами и правилами охраны.")
        }
        try Task.checkCancellation()
    }

    public func createSerialSession(
        name: String, tinySAPort: String, ardv1Port: String = "",
        receive: PlatformSerialReceiveConfiguration = .init(), monitorReceiverProfile: Bool = false,
        tinySAProfile: PlatformTinySAProfile = .zs405, zs407Survey: PlatformZS407Survey? = nil,
        zs407Monitor: PlatformZS407Monitor? = nil,
        beforePosting: (@Sendable () async throws -> Void)? = nil
    ) async throws -> PlatformSession {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let spectrumPort = tinySAPort.trimmingCharacters(in: .whitespacesAndNewlines)
        let targetPort = ardv1Port.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw PlatformError.invalidCommand("Название сеанса не должно быть пустым")
        }
        guard !spectrumPort.isEmpty else {
            throw PlatformError.invalidCommand("Последовательный порт tinySA не должен быть пустым")
        }
        guard !spectrumPort.hasPrefix("sim://") else {
            throw PlatformError.invalidCommand("Serial-профиль не должен использовать sim://")
        }
        if monitorReceiverProfile && targetPort.isEmpty {
            throw PlatformError.invalidCommand("Для двухприборного RC выберите AR-DV1.")
        }
        if !targetPort.isEmpty {
            guard spectrumPort != targetPort else {
                throw PlatformError.invalidCommand("Порты tinySA и AR-DV1 должны различаться")
            }
            guard !targetPort.hasPrefix("sim://") else {
                throw PlatformError.invalidCommand("Serial-профиль не должен использовать sim://")
            }
        }
        if zs407Survey != nil && tinySAProfile != .zs407 {
            throw PlatformError.invalidCommand("Для охраны выберите модель Ultra+ ZS407.")
        }
        if let zs407Monitor {
            guard let zs407Survey else {
                throw PlatformError.invalidCommand("Выберите обзор для правил охраны ZS407.")
            }
            try zs407Monitor.validate(for: zs407Survey)
        } else if (zs407Survey?.learn ?? 0) > 30 {
            throw PlatformError.invalidCommand("Используйте мастер охраны для длительного обучения.")
        }
        if tinySAProfile == .zs407 {
            guard targetPort.isEmpty, !monitorReceiverProfile else {
                throw PlatformError.invalidCommand("Для ZS407 создайте отдельный сеанс с одним анализатором.")
            }
            if zs407Survey == nil {
                // A configuration built from a scan plan may exceed the single-window bounds.
                _ = try PlatformSerialReceiveConfiguration(startHz: receive.startHz, stopHz: receive.stopHz,
                                                           points: receive.points, rbwHz: receive.rbwHz)
            }
            try await requireZS407Support(guardMode: zs407Survey != nil, monitor: zs407Monitor != nil)
        }
        var settings: [String: PlatformSettingValue] = [
            "adapter": .string("tinysa-serial"), "receive_profile": .string(tinySAProfile.rawValue)
        ]
        if let zs407Survey {
            settings["zs407_survey"] = zs407Survey.setting
            settings["zs407_monitor"] = zs407Monitor?.setting
            // The native ZS407 acceptance run uses this USB serial profile.
            if zs407Monitor != nil { settings["baud"] = .integer(115_200) }
            settings["period_s"] = .floating(PlatformZS407Survey.period)
        } else {
            settings["start_hz"] = .integer(receive.startHz)
            settings["stop_hz"] = .integer(receive.stopHz)
            settings["points"] = .integer(receive.points)
            settings["rbw_hz"] = .integer(receive.rbwHz)
            settings["period_s"] = .floating(0.25)
        }
        let analyzer = StreamDraft(
            device: tinySAProfile == .zs407 ? "tinySA Ultra+ ZS407" : "tinySA Ultra",
            role: "spectrum_analyzer", levelUnit: "dBm",
            port: spectrumPort, capabilities: ["sweep", "waterfall"], settings: settings
        )
        var streams = [analyzer]
        if !targetPort.isEmpty {
            streams.append(Self.secondaryReceiver(port: targetPort, monitorProfile: monitorReceiverProfile))
        }
        try await beforePosting?()
        let created: PlatformSession = try await post("/sessions", body: SessionDraft(name: trimmed, streams: streams))
        if tinySAProfile == .zs407 {
            guard !created.id.isEmpty, created.streams.count == 1, let stream = created.streams.first,
                  !stream.id.isEmpty, stream.matchesZS407(survey: zs407Survey),
                  stream.zs407Monitor == zs407Monitor,
                  zs407Survey == nil || stream.zs407Period == PlatformZS407Survey.period,
                  PlatformExactID.same(stream.port, spectrumPort) else {
                throw PlatformError.invalidResponse("Узел не подтвердил профиль, план или порт ZS407. Проверьте сеансы перед повтором.")
            }
        }
        return created
    }

    private static func secondaryReceiver(port: String, monitorProfile: Bool) -> StreamDraft {
        var settings: [String: PlatformSettingValue] = [
            "adapter": .string("ardv1-serial"), "frequency_hz": .integer(145_500_000),
            "mode": .string("FM"), "squelch": .integer(10), "period_s": .floating(0.25)
        ]
        if monitorProfile { settings["receiver_profile"] = .string("ardv1-monitor-v1") }
        return StreamDraft(device: "AR-DV1", role: "receiver", levelUnit: "s_meter_count",
            port: port, capabilities: ["tune", "audio"], settings: settings)
    }

    public func supportsRFExplorer3G() async throws -> Bool {
        try await workbenchFeatures().contains(PlatformRFExplorerConfiguration.spectrumFeature)
    }

    public func createRFExplorerSession(_ configuration: PlatformRFExplorerConfiguration,
                                        name: String = PlatformRFExplorerConfiguration.device,
                                        receiverPort: String? = nil,
                                        beforePosting: (@Sendable () async throws -> Void)? = nil) async throws -> PlatformSession {
        if let receiverPort {
            guard !receiverPort.isEmpty, !receiverPort.contains("://"), !receiverPort.contains("\0"),
                  !PlatformExactID.same(receiverPort, configuration.port) else {
                throw PlatformError.invalidCommand("Для дополнительного AR-DV1 нужен отдельный порт узла.")
            }
        }
        if let issue = PlatformRFExplorerConfiguration.supportIssue(in: try await workbenchFeatures(),
                                                                   survey: configuration.surveyStepHz != nil) {
            throw PlatformError.invalidCommand(issue)
        }
        try Task.checkCancellation()
        var settings: [String: PlatformSettingValue] = [
            "adapter": .string(PlatformRFExplorerConfiguration.adapter), "baud": .integer(500_000)
        ]
        if let start = configuration.startHz, let stop = configuration.stopHz {
            settings["start_hz"] = .integer(start)
            settings["stop_hz"] = .integer(stop)
        }
        if let step = configuration.surveyStepHz { settings["survey_step_hz"] = .integer(step) }
        let device = PlatformRFExplorerConfiguration.device
        let analyzer = StreamDraft(device: device, role: "spectrum_analyzer", levelUnit: "dBm",
            port: configuration.port, capabilities: ["sweep", "waterfall"], settings: settings)
        let streams = [analyzer] + (receiverPort.map { [Self.secondaryReceiver(port: $0, monitorProfile: true)] } ?? [])
        try await beforePosting?()
        let created: PlatformSession = try await post("/sessions", body: SessionDraft(name: name, streams: streams))
        guard !created.id.isEmpty, created.streams.count == streams.count,
              receiverPort == nil || created.streams.contains(where: { $0.isReceiver && PlatformExactID.same($0.port, receiverPort) }),
              let stream = created.streams.first(where: { $0.isDbmAnalyzer }),
              !stream.id.isEmpty, stream.isDbmAnalyzer, stream.adapter == PlatformRFExplorerConfiguration.adapter,
              stream.rfExplorerSurveyStepHz == configuration.surveyStepHz,
              PlatformExactID.same(stream.port, configuration.port) else {
            throw PlatformError.invalidResponse("Ядро вернуло неожиданный поток для RF Explorer.")
        }
        return created
    }

    public func startSession(_ id: String) async throws -> PlatformSession {
        try await post("/sessions/\(Self.segment(id))/start", body: EmptyBody())
    }

    public func createARDV1Scope(
        port: String, configuration: PlatformARDV1ScopeConfiguration, name: String = "Обзор диапазона AR-DV1",
        beforePosting: (@Sendable () async throws -> Void)? = nil
    ) async throws -> PlatformSession {
        let selectedPort = port.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !selectedPort.isEmpty, !selectedPort.lowercased().hasPrefix("sim://") else {
            throw PlatformError.invalidCommand("Выберите физический порт AR-DV1.")
        }
        let capability = configuration.cyclic ? "ardv1_cyclic_panorama" : "ardv1_sampled_scope"
        if configuration.cyclic {
            guard try await workbenchFeatures().contains(capability) else {
                throw PlatformError.invalidResponse("Подключённое ядро не поддерживает циклический обзор AR-DV1.")
            }
        } else if try await !supportsARDV1Scope() {
            throw PlatformError.invalidResponse("Подключённое ядро не поддерживает обзор диапазона AR-DV1.")
        }
        var scan: [String: PlatformSettingValue] = [
            "start_hz": .integer(configuration.startHz), "stop_hz": .integer(configuration.stopHz),
            "step_hz": .integer(configuration.stepHz), "settle_s": .floating(0.015)
        ]
        if configuration.cyclic {
            scan["cyclic"] = .boolean(true)
            scan["strategy"] = .string("auto")
        }
        let receiver = StreamDraft(device: "AR-DV1", role: "receiver", levelUnit: "s_meter_count",
            port: selectedPort, capabilities: ["receiver", capability], settings: [
                "adapter": .string("ardv1-serial"), "receiver_profile": .string("ardv1-monitor-v1"),
                "mode": .string("FM"), "period_s": .integer(0), "fast_scan": .object(scan)
            ])
        try await beforePosting?()
        let session: PlatformSession = try await post("/sessions", body: SessionDraft(name: name, streams: [receiver]))
        guard !session.id.isEmpty, session.streams.count == 1,
              let stream = session.streams.first, !stream.id.isEmpty, stream.isReceiver,
              stream.capabilities.contains(capability), stream.isCyclicARDV1 == configuration.cyclic,
              stream.levelUnit == "s_meter_count", PlatformExactID.same(stream.port, selectedPort) else {
            throw PlatformError.invalidResponse("Ядро вернуло неожиданный поток для обзора диапазона.")
        }
        return session
    }

    public func stopSession(_ id: String) async throws -> PlatformSession {
        try await post("/sessions/\(Self.segment(id))/stop", body: EmptyBody())
    }

    public func startWorkers(_ id: String) async throws -> [PlatformWorker] {
        try await post("/sessions/\(Self.segment(id))/workers/start", body: EmptyBody())
    }

    public func stopWorkers(_ id: String) async throws -> [PlatformWorker] {
        try await post("/sessions/\(Self.segment(id))/workers/stop", body: EmptyBody())
    }

    public func startStream(sessionID: String, streamID: String) async throws -> PlatformWorker {
        try await post(Self.streamPath(sessionID: sessionID, streamID: streamID, action: "start"), body: EmptyBody())
    }

    public func stopStream(sessionID: String, streamID: String) async throws -> PlatformWorker {
        try await post(Self.streamPath(sessionID: sessionID, streamID: streamID, action: "stop"), body: EmptyBody())
    }

    /// Graceful stop completes the active measurement; force interrupts it.
    public func stopStream(sessionID: String, streamID: String, mode: PlatformStopMode) async throws -> PlatformWorker {
        try await requireStopMode(mode)
        struct StopBody: Encodable { let mode: PlatformStopMode }
        return try await post(Self.streamPath(sessionID: sessionID, streamID: streamID, action: "stop"), body: StopBody(mode: mode))
    }

    public func stopWorkers(_ id: String, mode: PlatformStopMode) async throws -> [PlatformWorker] {
        try await requireStopMode(mode)
        struct StopBody: Encodable { let mode: PlatformStopMode }
        return try await post("/sessions/\(Self.segment(id))/workers/stop", body: StopBody(mode: mode))
    }

    private func requireStopMode(_ mode: PlatformStopMode) async throws {
        guard mode == .graceful else { return }
        struct StopCapabilities: Decodable {
            struct Features: Decodable { let gracefulDeviceStop: Bool? }
            let features: Features
        }
        let capabilities: StopCapabilities = try await get("/capabilities")
        guard capabilities.features.gracefulDeviceStop == true else {
            throw PlatformError.invalidResponse("Ядро не поддерживает завершение текущего измерения. Обновите ядро или явно выберите «Прервать измерение».")
        }
    }

    public func tune(
        sessionID: String, streamID: String, frequencyHz: Int64, mode: String
    ) async throws -> PlatformTuneResult {
        guard frequencyHz > 0 else {
            throw PlatformError.invalidCommand("Частота должна быть положительным целым числом Гц")
        }
        let selectedMode = mode.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !selectedMode.isEmpty else {
            throw PlatformError.invalidCommand("Режим не должен быть пустым")
        }
        struct Body: Encodable, Sendable { let frequencyHz: Int64; let mode: String }
        return try await post(
            Self.streamPath(sessionID: sessionID, streamID: streamID, action: "tune"),
            body: Body(frequencyHz: frequencyHz, mode: selectedMode)
        )
    }

    public func listSweeps(sessionID: String, streamID: String) async throws -> [PlatformSweep] {
        try await measurements(kind: "sweeps", sessionID: sessionID, streamID: streamID)
    }

    public func latestZS407Sweep(sessionID: String, streamID: String) async throws -> PlatformSweep? {
        let frames: [PlatformSweep] = try await measurements(kind: "sweeps", sessionID: sessionID,
                                                            streamID: streamID, limit: 1)
        return frames.first
    }

    public func listObservations(sessionID: String, streamID: String) async throws -> [PlatformObservation] {
        try await measurements(kind: "observations", sessionID: sessionID, streamID: streamID)
    }

    public func archiveCapacity() async throws -> PlatformArchiveCapacity {
        try await get("/archive/capacity")
    }

    public func analyticsSummary(sessionID: String) async throws -> PlatformAnalyticsSummary {
        try await get("/sessions/\(Self.segment(sessionID))/analytics/summary")
    }

    public func exportArchive(sessionID: String, destination: URL) async throws -> PlatformArchiveExport {
        let endpoint = try baseURL.endpoint(
            path: "/sessions/\(Self.segment(sessionID))/archive/export.ndjson"
        )
        var request = URLRequest(url: endpoint)
        request.httpMethod = "GET"
        request.timeoutInterval = 30
        request.setValue("application/x-ndjson", forHTTPHeaderField: "Accept")
        try authorize(&request)
        let temporary = FileManager.default.temporaryDirectory
            .appendingPathComponent("ori-export-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: temporary, withIntermediateDirectories: true
        )
        defer { try? FileManager.default.removeItem(at: temporary) }
        let delegate = PlatformDownloadDelegate(stagingURL: temporary.appendingPathComponent("archive.ndjson"))
        let downloadConfiguration: URLSessionConfiguration
        if usesInjectedSession {
            downloadConfiguration = session.configuration
        } else {
            downloadConfiguration = .ephemeral
        }
        let downloadSession = URLSession(
            configuration: Self.cookieFreeConfiguration(downloadConfiguration), delegate: delegate, delegateQueue: nil
        )
        defer { downloadSession.finishTasksAndInvalidate() }
        let response: URLResponse?
        let location: URL?
        let failure: Error?
        do {
            (response, location, failure) = try await withCheckedThrowingContinuation { continuation in
                delegate.completion = { response, location, error in
                    continuation.resume(returning: (response, location, error))
                }
                downloadSession.downloadTask(with: request).resume()
            }
        } catch {
            throw PlatformError.connection(error.localizedDescription)
        }
        if let failure { throw PlatformError.connection(failure.localizedDescription) }
        guard let response, let location else {
            throw PlatformError.connection("Ответ сервера не получен")
        }
        if let original = request.url, let final = (response as? HTTPURLResponse)?.url,
           !platformSameOrigin(original, final) {
            throw PlatformError.connection("Перенаправление на другой origin отклонено")
        }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard (200...299).contains(status) else {
            throw PlatformError.http(status: status, code: "http_error", message: "HTTP \(status)")
        }
        let contentType = (response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Type") ?? ""
        guard contentType.hasPrefix("application/x-ndjson") else {
            throw PlatformError.invalidResponse("Сервер вернул не NDJSON")
        }
        let sweeps = try platformArchiveCount(response, name: "X-Archive-Sweeps")
        let observations = try platformArchiveCount(response, name: "X-Archive-Observations")
        let fileManager = FileManager.default
        do {
            try platformValidateNDJSON(
                at: location, sessionID: sessionID,
                sweeps: sweeps, observations: observations
            )
            if fileManager.fileExists(atPath: destination.path) {
                _ = try fileManager.replaceItemAt(destination, withItemAt: location)
            } else {
                try fileManager.moveItem(at: location, to: destination)
            }
        } catch {
            throw error
        }
        return PlatformArchiveExport(
            sessionId: sessionID, fileURL: destination,
            sweeps: sweeps, observations: observations
        )
    }

    // UI clients that poll global capacity independently can avoid a duplicate request.
    public func snapshot(
        sessionID: String, includeArchiveCapacity: Bool = true, includeMeasurements: Bool = true
    ) async throws -> PlatformSnapshot {
        let session = try await getSession(sessionID)
        async let sweepsRequest: [PlatformSweep] = includeMeasurements ? measurementsWithResponseFallback(
            kind: "sweeps", sessionID: sessionID,
            streamID: session.streams.first(where: { $0.isDbmAnalyzer })?.id
        ) : []
        async let observationsRequest: [PlatformObservation] = includeMeasurements ? measurements(
            kind: "observations", sessionID: sessionID,
            streamID: session.streams.first(where: { $0.isReceiver })?.id
        ) : []
        if readsMeasurementsOnly {
            return try await PlatformSnapshot(session: session, workers: [], sweeps: sweepsRequest,
                                              observations: observationsRequest)
        }
        async let workersRequest: [PlatformWorker] = get(
            "/sessions/\(Self.segment(sessionID))/workers"
        )
        var workflowErrors: [String] = []
        let candidates: [PlatformCandidate]
        do {
            candidates = try await listCandidates(sessionID: sessionID)
        } catch {
            candidates = []
            workflowErrors.append("candidates: \(error.localizedDescription)")
        }
        let investigations: [PlatformInvestigation]
        do {
            investigations = try await listInvestigations(sessionID: sessionID)
        } catch {
            investigations = []
            workflowErrors.append("investigations: \(error.localizedDescription)")
        }
        let next: PlatformInvestigation?
        do {
            next = try await nextInvestigation(sessionID: sessionID)
        } catch {
            next = nil
            workflowErrors.append("next investigation: \(error.localizedDescription)")
        }
        let handoff: PlatformAutomaticStatus?
        do {
            handoff = try await automaticHandoff(sessionID: sessionID)
        } catch {
            handoff = nil
            workflowErrors.append("automatic handoff: \(error.localizedDescription)")
        }
        let detection: PlatformAutomaticStatus?
        do {
            detection = try await automaticDetection(sessionID: sessionID)
        } catch {
            detection = nil
            workflowErrors.append("automatic detection: \(error.localizedDescription)")
        }
        let completion: PlatformAutomaticStatus?
        do {
            completion = try await automaticCompletion(sessionID: sessionID)
        } catch {
            completion = nil
            workflowErrors.append("automatic completion: \(error.localizedDescription)")
        }
        let scheduler: PlatformTaskSchedulerStatus?
        let schedulerError: String?
        do {
            scheduler = try await taskScheduler()
            schedulerError = nil
        } catch {
            scheduler = nil
            schedulerError = error.localizedDescription
        }
        let schedulerTasks: [PlatformControlTask]
        let schedulerTasksError: String?
        do {
            schedulerTasks = try await taskSchedulerTasks()
            schedulerTasksError = nil
        } catch {
            schedulerTasks = []
            schedulerTasksError = error.localizedDescription
        }
        var capacity: PlatformArchiveCapacity?
        var capacityError: String?
        if includeArchiveCapacity {
            do {
                capacity = try await archiveCapacity()
            } catch {
                capacityError = error.localizedDescription
            }
        }
        return try await PlatformSnapshot(
            session: session, workers: workersRequest,
            sweeps: sweepsRequest, observations: observationsRequest,
            candidates: candidates, investigations: investigations,
            nextInvestigation: next,
            automaticHandoff: handoff, automaticDetection: detection,
            automaticCompletion: completion,
            taskScheduler: scheduler, taskSchedulerError: schedulerError,
            taskSchedulerTasks: schedulerTasks, taskSchedulerTasksError: schedulerTasksError,
            archiveCapacity: capacity, archiveCapacityError: capacityError,
            workflowErrors: workflowErrors
        )
    }

    private func measurementsWithResponseFallback<Value: Decodable>(
        kind: String, sessionID: String, streamID: String?
    ) async throws -> [Value] {
        var limit = 40
        while true {
            do {
                return try await measurements(
                    kind: kind, sessionID: sessionID, streamID: streamID, limit: limit
                )
            } catch PlatformError.responseTooLarge {
                guard limit > 1 else { throw PlatformError.responseTooLarge }
                limit = max(1, limit / 2)
            }
        }
    }

    private func measurements<Value: Decodable>(
        kind: String, sessionID: String, streamID: String?, limit: Int = 40
    ) async throws -> [Value] {
        guard let streamID else { return [] }
        return try await get(
            "/sessions/\(Self.segment(sessionID))/\(kind)",
            query: [URLQueryItem(name: "stream_id", value: streamID), URLQueryItem(name: "limit", value: String(limit))],
            validateResponse: kind == "sweeps" ? { bytes in
                var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            } : nil
        )
    }

    func get<Value: Decodable>(
        _ path: String, query: [URLQueryItem] = [], expectedStatuses: [Int]? = nil,
        validateResponse: ((Data) throws -> Void)? = nil
    ) async throws -> Value {
        try await request(method: "GET", path: path, query: query, body: nil as EmptyBody?, expectedStatuses: expectedStatuses, validateResponse: validateResponse)
    }

    func post<Value: Decodable, Body: Encodable>(
        _ path: String, body: Body, expectedStatuses: [Int]? = nil, timeoutInterval: TimeInterval = 5, validateResponse: ((Data) throws -> Void)? = nil
    ) async throws -> Value {
        try await request(method: "POST", path: path, query: [], body: body, expectedStatuses: expectedStatuses, timeoutInterval: timeoutInterval, validateResponse: validateResponse)
    }

    private func request<Value: Decodable, Body: Encodable>(
        method: String, path: String, query: [URLQueryItem], body: Body?, expectedStatuses: [Int]?,
        timeoutInterval: TimeInterval = 5, validateResponse: ((Data) throws -> Void)? = nil
    ) async throws -> Value {
        let sourceResponse = path.hasSuffix("/sweeps") || path.contains("/sweeps/")
            || path.contains("/duty-source/sweep/") || path == "/events/history"
        let responseLimit = path.hasPrefix("/security/") ? 4096
            : (method == "GET" && sourceResponse ? 16 * 1024 * 1024 : maximumResponseBytes)
        var request = URLRequest(url: try baseURL.endpoint(path: path, query: query))
        request.httpMethod = method
        request.timeoutInterval = timeoutInterval
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if method == "GET", path == "/health" {
            request.cachePolicy = .reloadIgnoringLocalCacheData
            request.setValue("no-cache", forHTTPHeaderField: "Cache-Control")
        }
        if let body {
            let encoder = JSONEncoder()
            encoder.keyEncodingStrategy = .convertToSnakeCase
            request.httpBody = try encoder.encode(body)
            request.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        }
        try authorize(&request)
        let data: Data
        let response: URLResponse
        do {
            if usesInjectedSession {
                (data, response) = try await session.data(for: request)
            } else {
                (data, response) = try await receiveWithDelegate(request, maximumBytes: responseLimit)
            }
            if let original = request.url, let final = (response as? HTTPURLResponse)?.url,
               !platformSameOrigin(original, final) {
                throw PlatformError.connection("Перенаправление на другой origin отклонено")
            }
        } catch let error as PlatformError {
            if Task.isCancelled { throw CancellationError() }
            throw error
        } catch {
            if Task.isCancelled || (error as? URLError)?.code == .cancelled {
                throw CancellationError()
            }
            throw PlatformError.connection(error.localizedDescription)
        }
        try Task.checkCancellation()
        guard data.count <= responseLimit else { throw PlatformError.responseTooLarge }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard (200...299).contains(status) else {
            if let envelope = try? decoder.decode(PlatformErrorEnvelope.self, from: data) {
                throw PlatformError.http(
                    status: status, code: envelope.error.code, message: envelope.error.message
                )
            }
            throw PlatformError.http(status: status, code: "http_error", message: "HTTP \(status)")
        }
        if let expectedStatuses, !expectedStatuses.contains(status) {
            throw PlatformError.invalidResponse("Неожиданный статус API: HTTP \(status)")
        }
        do {
            try validateResponse?(data)
            return try decoder.decode(PlatformEnvelope<Value>.self, from: data).data
        } catch let error as PlatformError {
            throw error
        } catch {
            throw PlatformError.invalidResponse("Некорректный ответ API: \(error.localizedDescription)")
        }
    }

    private func receiveWithDelegate(_ request: URLRequest, maximumBytes: Int) async throws -> (Data, URLResponse) {
        if Task.isCancelled { throw CancellationError() }
        let delegate = PlatformResponseDelegate(maximumBytes: maximumBytes, readerTrust: readerTrust)
        let configuration = Self.cookieFreeConfiguration(.ephemeral)
        if readerTrust != nil {
            configuration.allowsCellularAccess = false
            configuration.urlCredentialStorage = nil
            configuration.urlCache = nil
        }
        let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let task = session.dataTask(with: request)
        return try await platformAwaitResponse(delegate,
            invalidate: { session.invalidateAndCancel() }, start: { task.resume() })
    }

    /// Bounded raw GET for endless delivery streams: collects at most `maxBytes`, then drops the connection.
    func receivePrefix(_ request: URLRequest, maxBytes: Int) async throws -> (Data, URLResponse) {
        if Task.isCancelled { throw CancellationError() }
        var request = request
        try authorize(&request)
        let data: Data
        let response: URLResponse
        if usesInjectedSession {
            (data, response) = try await session.data(for: request)
        } else {
            let delegate = PlatformPrefixDelegate(limit: maxBytes)
            let session = URLSession(
                configuration: Self.cookieFreeConfiguration(.ephemeral), delegate: delegate, delegateQueue: nil
            )
            defer { session.invalidateAndCancel() }
            let task = session.dataTask(with: request)
            (data, response) = try await platformAwaitResponse(delegate,
                invalidate: { session.invalidateAndCancel() }, start: { task.resume() })
        }
        if let original = request.url, let final = (response as? HTTPURLResponse)?.url,
           !platformSameOrigin(original, final) {
            throw PlatformError.connection("Перенаправление на другой origin отклонено")
        }
        return (data, response)
    }

    private static func streamPath(sessionID: String, streamID: String, action: String) -> String {
        "/sessions/\(segment(sessionID))/streams/\(segment(streamID))/\(action)"
    }

    static func segment(_ value: String) -> String {
        var allowed = CharacterSet.alphanumerics
        allowed.insert(charactersIn: "-._~")
        return value.addingPercentEncoding(withAllowedCharacters: allowed) ?? value
    }
}
