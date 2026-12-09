import Foundation

/// Rendering-only bounds. Never rewrites source measurements.
public struct PlatformSpectrumScale: Equatable, Sendable {
    public let lower: Double
    public let upper: Double
    public init?(lower: Double, upper: Double) {
        guard lower.isFinite, upper.isFinite, lower < upper else { return nil }
        self.lower = lower; self.upper = upper
    }
    public func fraction(_ value: Double) -> Double {
        if value <= lower { return 0 }; if value >= upper { return 1 }
        let magnitude = max(abs(lower), abs(upper), Double.leastNormalMagnitude)
        return min(1, max(0, (value / magnitude - lower / magnitude) / (upper / magnitude - lower / magnitude)))
    }
    public static func fit(_ levels: [Double]) -> Self? {
        var low = Double.infinity
        var high = -Double.infinity
        var hasAny = false
        for level in levels {
            guard level.isFinite else { return nil }
            if level < low { low = level }
            if level > high { high = level }
            hasAny = true
        }
        guard hasAny else { return nil }
        return fitBounds(low: low, high: high)
    }
    public static func fit(sweeps: [PlatformSweep]) -> Self? {
        var low = Double.infinity
        var high = -Double.infinity
        var hasAny = false
        for sweep in sweeps {
            for level in sweep.levels {
                guard level.isFinite else { return nil }
                if level < low { low = level }
                if level > high { high = level }
                hasAny = true
            }
        }
        guard hasAny else { return nil }
        return fitBounds(low: low, high: high)
    }
    private static func fitBounds(low: Double, high: Double) -> Self? {
        let magnitude = max(abs(low), abs(high), 1)
        var padding = max((high / magnitude - low / magnitude) * 0.08, 1 / magnitude)
        func endpoint(_ normalized: Double) -> Double { min(1, max(-1, normalized)) * Double.greatestFiniteMagnitude }
        func bounds() -> (Double, Double) {
            let ratio = magnitude / Double.greatestFiniteMagnitude
            return (endpoint((low / magnitude - padding) * ratio), endpoint((high / magnitude + padding) * ratio))
        }
        var (lower, upper) = bounds()
        if lower >= upper { padding = max(abs(low / magnitude) * 0.08, 1 / magnitude); (lower, upper) = bounds() }
        return Self(lower: lower, upper: upper)
    }
}

/// A bounded, local display snapshot, independent of acquisition and transport.
public struct PlatformSpectrumPresentation: Sendable {
    public struct Scope: Equatable, Hashable, Sendable {
        public let server: String
        public let session: String
        public let stream: String
        public init(server: String, session: String, stream: String) { self.server = server; self.session = session; self.stream = stream }
        public func hash(into hasher: inout Hasher) {
            hasher.combine(Data(server.utf8)); hasher.combine(Data(session.utf8)); hasher.combine(Data(stream.utf8))
        }
        public static func == (a: Self, b: Self) -> Bool {
            PlatformSpectrumPresentation.same(a.server, b.server) && PlatformSpectrumPresentation.same(a.session, b.session) && PlatformSpectrumPresentation.same(a.stream, b.stream)
        }
    }
    public static let capacity = 40
    public private(set) var sweeps: [PlatformSweep] = []
    public private(set) var scale: PlatformSpectrumScale?
    public private(set) var paused = false
    public private(set) var error: String?
    private var scope: Scope?
    private var newest: [PlatformSweep] = []
    public init() {}
    fileprivate static func same(_ a: String, _ b: String) -> Bool { a.utf8.elementsEqual(b.utf8) }
    // Validate Gregorian UTC without Date rounding or calendar normalization.
    private static func validInterval(_ interval: PlatformInterval) -> Bool {
        guard let start = PlatformUTCInstant.microseconds(interval.startedAt),
              let end = PlatformUTCInstant.microseconds(interval.endedAt) else { return false }
        return start <= end
    }
    private static func sameFrequencies(_ a: [Int64], _ b: [Int64]) -> Bool {
        guard a.count == b.count else { return false }
        let shared = a.withUnsafeBufferPointer { ap in
            b.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        return shared || a == b
    }
    private static func sameValidatedStorage(_ a: PlatformSweep, _ b: PlatformSweep) -> Bool {
        guard a.frequenciesHz.count == b.frequenciesHz.count,
              a.levels.count == b.levels.count,
              same(a.id, b.id),
              same(a.sessionId, b.sessionId),
              same(a.streamId, b.streamId),
              same(a.levelUnit, b.levelUnit),
              a.interval == b.interval else { return false }
        let sameFreq = a.frequenciesHz.withUnsafeBufferPointer { ap in
            b.frequenciesHz.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        guard sameFreq else { return false }
        return a.levels.withUnsafeBufferPointer { ap in
            b.levels.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
    }
    private static func validBins(_ sweep: PlatformSweep) -> Bool {
        sweep.frequenciesHz.withUnsafeBufferPointer { freqPtr in
            sweep.levels.withUnsafeBufferPointer { levelPtr in
                let count = freqPtr.count
                guard count > 0, count == levelPtr.count else { return false }
                var prev = freqPtr[0]
                guard prev >= 0, prev <= 9_007_199_254_740_991, levelPtr[0].isFinite else { return false }
                for i in 1..<count {
                    let f = freqPtr[i]
                    guard f >= prev, f <= 9_007_199_254_740_991, levelPtr[i].isFinite else { return false }
                    prev = f
                }
                return true
            }
        }
    }
    public var clippedCount: Int {
        guard let scale else { return 0 }
        let low = scale.lower, high = scale.upper
        var count = 0
        for sweep in sweeps {
            for level in sweep.levels where level < low || level > high { count += 1 }
        }
        return count
    }
    public mutating func reset() { self = Self() }
    public mutating func update(scope: Scope, sweeps incoming: [PlatformSweep]) {
        let canReusePrevious = self.scope == scope && !newest.isEmpty
        let previousValidated = newest
        guard !scope.server.isEmpty, !scope.session.isEmpty, !scope.stream.isEmpty,
              !incoming.isEmpty, incoming.allSatisfy({ sweep in
            if canReusePrevious, previousValidated.contains(where: { Self.sameValidatedStorage(sweep, $0) }) {
                return true
            }
            return !sweep.id.isEmpty
                && Self.same(sweep.sessionId, scope.session)
                && Self.same(sweep.streamId, scope.stream)
                && Self.same(sweep.levelUnit, "dBm")
                && Self.validInterval(sweep.interval)
                && Self.validBins(sweep)
        }), let last = incoming.last else { reset(); return }
        let suffix = Array(incoming.reversed().prefix { Self.sameFrequencies($0.frequenciesHz, last.frequenciesHz) }.prefix(Self.capacity).reversed())
        if paused, self.scope == scope, let frozen = sweeps.last,
           Self.isExplorerSurvey(frozen), Self.isExplorerSurvey(last) {
            newest = suffix
            return
        }
        if self.scope != scope || !(sweeps.last.map { Self.sameFrequencies($0.frequenciesHz, last.frequenciesHz) } ?? false) { reset() }
        self.scope = scope; newest = suffix
        if !paused { sweeps = suffix }
        if scale == nil { fit() }
    }
    private static func isExplorerSurvey(_ sweep: PlatformSweep) -> Bool {
        guard sweep.settings?["adapter"] == .string(PlatformRFExplorerConfiguration.adapter),
              case .object = sweep.settings?["survey"] else { return false }
        return true
    }
    public mutating func togglePause() {
        guard !sweeps.isEmpty else { return }
        paused.toggle()
        if !paused {
            let changedGrid = !((sweeps.last != nil && newest.last != nil) && Self.sameFrequencies(sweeps.last!.frequenciesHz, newest.last!.frequenciesHz))
            sweeps = newest
            if changedGrid { fit() }
        }
    }
    public mutating func fit() { scale = PlatformSpectrumScale.fit(sweeps: sweeps); error = nil }
    public mutating func setBounds(lower: String, upper: String) {
        guard lower.utf8.allSatisfy({ $0 < 128 }), upper.utf8.allSatisfy({ $0 < 128 }) else {
            error = "Нужны конечные границы: минимум < максимум"; return
        }
        func trimASCII(_ text: String) -> String {
            var bytes = ArraySlice(text.utf8)
            func whitespace(_ byte: UInt8) -> Bool { byte == 32 || (9...13).contains(byte) }
            while let first = bytes.first, whitespace(first) { bytes.removeFirst() }
            while let last = bytes.last, whitespace(last) { bytes.removeLast() }
            return String(decoding: bytes, as: UTF8.self)
        }
        let lower = trimASCII(lower), upper = trimASCII(upper)
        let pattern = #"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\z"#
        guard lower.utf8.allSatisfy({ $0 < 128 }), upper.utf8.allSatisfy({ $0 < 128 }), lower.range(of: pattern, options: .regularExpression) != nil, upper.range(of: pattern, options: .regularExpression) != nil, !sweeps.isEmpty, let low = Double(lower), let high = Double(upper), let value = PlatformSpectrumScale(lower: low, upper: high) else {
            error = "Нужны конечные границы: минимум < максимум"; return
        }
        scale = value; error = nil
    }
}
