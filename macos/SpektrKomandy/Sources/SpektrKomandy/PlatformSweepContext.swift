import Foundation

public struct PlatformContextCounts: Decodable, Equatable, Sendable {
    public let before: Int
    public let after: Int
    public static func valid(_ value: Int) -> Bool { (0...16).contains(value) }
}

/// Every item preserves its full original spectrum and recorded provenance.
public struct PlatformContextItem: Decodable, Equatable, Sendable {
    public let offset: Int
    public let id: String
    public let interval: PlatformInterval
    public let levels: [Double]
    public let levelUnit: String
    public let settings: [String: PlatformComparisonSetting]
}

/// Read-only nearest archived neighbours, never a rolling capture or candidate association.
public struct PlatformSweepContext: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let anchorId: String
    public let order: String
    public let requested: PlatformContextCounts
    public let available: PlatformContextCounts
    public let missing: PlatformContextCounts
    public let complete: Bool
    public let frequenciesHz: [Int64]
    public let levelUnit: String
    public let points: Int
    public let items: [PlatformContextItem]

    private enum CodingKeys: String, CodingKey, Sendable {
        case sessionId, streamId, anchorId, order, requested, available, missing, complete, frequenciesHz, levelUnit, points, items
    }
    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        sessionId = try v.decode(String.self, forKey: .sessionId)
        streamId = try v.decode(String.self, forKey: .streamId)
        anchorId = try v.decode(String.self, forKey: .anchorId)
        order = try v.decode(String.self, forKey: .order)
        requested = try v.decode(PlatformContextCounts.self, forKey: .requested)
        available = try v.decode(PlatformContextCounts.self, forKey: .available)
        missing = try v.decode(PlatformContextCounts.self, forKey: .missing)
        complete = try v.decode(Bool.self, forKey: .complete)
        frequenciesHz = try v.decode([Int64].self, forKey: .frequenciesHz)
        levelUnit = try v.decode(String.self, forKey: .levelUnit)
        points = try v.decode(Int.self, forKey: .points)
        items = try v.decode([PlatformContextItem].self, forKey: .items)
        func invalid() -> DecodingError {
            .dataCorruptedError(forKey: .items, in: v, debugDescription: "Несогласованное окно архивных свипов")
        }
        guard contextScopeID(sessionId), contextScopeID(streamId), contextSweepID(anchorId),
              order == "started_at_then_id", levelUnit == "dBm",
              [requested.before, requested.after, available.before, available.after, missing.before, missing.after].allSatisfy(PlatformContextCounts.valid),
              available.before <= requested.before, available.after <= requested.after,
              missing.before == requested.before - available.before, missing.after == requested.after - available.after,
              complete == (missing.before == 0 && missing.after == 0),
              (1...16_384).contains(points), frequenciesHz.count == points,
              frequenciesHz.allSatisfy({ (0...9_007_199_254_740_991).contains($0) }),
              zip(frequenciesHz, frequenciesHz.dropFirst()).allSatisfy({ $0 <= $1 }),
              items.count == available.before + 1 + available.after,
              items.count * points <= 131_072,
              items.map(\.offset) == Array(-available.before...available.after),
              Set(items.map { Data($0.id.utf8) }).count == items.count,
              Self.sameID(items[available.before].id, anchorId),
              let known = averageKnown(items[available.before].settings) else { throw invalid() }
        for item in items {
            guard contextSweepID(item.id), item.levelUnit == "dBm", item.levels.count == points,
                  item.levels.allSatisfy(\.isFinite), averageInterval(item.interval) != nil,
                  let settings = averageKnown(item.settings), exactRecordedSettings(settings, known) else { throw invalid() }
        }
        for (a, b) in zip(items, items.dropFirst()) {
            let first = averageInterval(a.interval)!.0, second = averageInterval(b.interval)!.0
            guard first < second || (first == second && a.id.utf8.lexicographicallyPrecedes(b.id.utf8)) else { throw invalid() }
        }
    }
    public static func sameID(_ a: String?, _ b: String?) -> Bool { PlatformThreeSweepThresholds.sameID(a, b) }
    public static func validSource(_ source: PlatformSweep) -> Bool { PlatformThreeSweepThresholds.validSource(source) }
    public static func sourcePrecedes(_ a: PlatformSweep, _ b: PlatformSweep) -> Bool {
        guard let first = averageInterval(a.interval)?.0, let second = averageInterval(b.interval)?.0 else { return false }
        return first < second || (first == second && a.id.utf8.lexicographicallyPrecedes(b.id.utf8))
    }
    /// Full frozen anchor validation includes sequence, exact Unicode strings and typed settings.
    public func validate(anchor: PlatformSweep, before: Int, after: Int) throws {
        let item = items[available.before]
        guard Self.validSource(anchor), Self.sameID(sessionId, anchor.sessionId), Self.sameID(streamId, anchor.streamId),
              Self.sameID(anchorId, anchor.id), requested.before == before, requested.after == after,
              frequenciesHz == anchor.frequenciesHz, item.levels == anchor.levels, item.levelUnit == anchor.levelUnit,
              item.interval == anchor.interval, anchor.settings.map({ exactRecordedSettings(item.settings, $0) }) == true else {
            throw PlatformError.invalidResponse("Ответ не соответствует зафиксированному свипу и запрошенному окну N1/N2")
        }
    }
}

private func contextScopeID(_ id: String) -> Bool { !id.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
private func contextSweepID(_ id: String) -> Bool { contextScopeID(id) && id.unicodeScalars.count <= 128 }

extension PlatformClient {
    public func sweepContext(sessionID: String, sweepID: String, before: Int, after: Int) async throws -> PlatformSweepContext {
        struct Body: Encodable, Sendable { let sweepId: String; let before: Int; let after: Int }
        guard contextScopeID(sessionID), contextSweepID(sweepID), PlatformContextCounts.valid(before), PlatformContextCounts.valid(after) else {
            throw PlatformError.invalidCommand("Нужны ID архивного свипа до 128 символов и целые N1/N2 от 0 до 16")
        }
        let body = Body(sweepId: sweepID, before: before, after: after)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        let result: PlatformSweepContext = try await post("/sessions/\(Self.segment(sessionID))/sweep-context", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        })
        try Task.checkCancellation()
        guard PlatformSweepContext.sameID(result.sessionId, sessionID), PlatformSweepContext.sameID(result.anchorId, sweepID),
              result.requested.before == before, result.requested.after == after else {
            throw PlatformError.invalidResponse("Сервер вернул другое архивное окно")
        }
        return result
    }
}

/// Sample-count occupancy reported by the core; acquisition coverage is not RF airtime.
public struct PlatformOccupancySummary: Decodable, Equatable, Sendable {
    public let method: String
    public let comparison: String
    public let thresholdDbm: Double
    public let sampleCount: Int
    public let exceedanceCounts: [Int]
    public let sampleFractions: [Double]
    public let acquisitionSpanSeconds: Double
    public let acquisitionCoveredSeconds: Double
    public let acquisitionGapSeconds: Double
    public let acquisitionGapCount: Int

    private enum CodingKeys: String, CodingKey, Sendable {
        case method, comparison, thresholdDbm, sampleCount, exceedanceCounts, sampleFractions
        case acquisitionSpanSeconds, acquisitionCoveredSeconds, acquisitionGapSeconds, acquisitionGapCount, rfTimeOccupancy
    }
    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        method = try v.decode(String.self, forKey: .method)
        comparison = try v.decode(String.self, forKey: .comparison)
        thresholdDbm = try v.decode(Double.self, forKey: .thresholdDbm)
        sampleCount = try v.decode(Int.self, forKey: .sampleCount)
        exceedanceCounts = try v.decode([Int].self, forKey: .exceedanceCounts)
        sampleFractions = try v.decode([Double].self, forKey: .sampleFractions)
        acquisitionSpanSeconds = try v.decode(Double.self, forKey: .acquisitionSpanSeconds)
        acquisitionCoveredSeconds = try v.decode(Double.self, forKey: .acquisitionCoveredSeconds)
        acquisitionGapSeconds = try v.decode(Double.self, forKey: .acquisitionGapSeconds)
        acquisitionGapCount = try v.decode(Int.self, forKey: .acquisitionGapCount)
        guard try v.decodeNil(forKey: .rfTimeOccupancy),
              method == "sample_fraction", comparison == "strictly_greater", thresholdDbm.isFinite,
              (1...33).contains(sampleCount), (0..<sampleCount).contains(acquisitionGapCount),
              [acquisitionSpanSeconds, acquisitionCoveredSeconds, acquisitionGapSeconds].allSatisfy({ $0.isFinite && $0 >= 0 }),
              acquisitionCoveredSeconds <= acquisitionSpanSeconds,
              abs(acquisitionSpanSeconds - acquisitionCoveredSeconds - acquisitionGapSeconds) <= 0.000001,
              exceedanceCounts.count == sampleFractions.count,
              zip(exceedanceCounts, sampleFractions).allSatisfy({
                  (0...sampleCount).contains($0) && $1.isFinite && abs($1 - Double($0) / Double(sampleCount)) <= 1e-12
              }) else { throw PlatformError.invalidResponse("Некорректная сводка занятости") }
    }
}

public struct PlatformSweepOccupancy: Decodable, Equatable, Sendable {
    public let context: PlatformSweepContext
    public let occupancy: PlatformOccupancySummary
    private var exportPayload: Data?
    private enum CodingKeys: String, CodingKey, Sendable { case occupancy }

    public init(from decoder: Decoder) throws {
        context = try PlatformSweepContext(from: decoder)
        occupancy = try decoder.container(keyedBy: CodingKeys.self).decode(PlatformOccupancySummary.self, forKey: .occupancy)
        guard occupancy.sampleCount == context.items.count,
              occupancy.exceedanceCounts.count == context.points else {
            throw PlatformError.invalidResponse("Занятость не соответствует архивному окну")
        }
    }
    public static func == (a: Self, b: Self) -> Bool { a.context == b.context && a.occupancy == b.occupancy }

    public static func validatedResponse(_ bytes: Data) throws -> Self {
        var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        struct Response: Decodable, Sendable { let contract: String; let contractVersion: Int; let data: PlatformSweepOccupancy }
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Response.self, from: bytes)
        guard response.contract == "openradioinspector-platform", response.contractVersion == 1 else {
            throw PlatformError.invalidResponse("Неизвестный контракт занятости")
        }
        var result = response.data
        result.exportPayload = try platformRawPayload(bytes)
        return result
    }
    public func exportData() throws -> Data {
        guard let exportPayload else { throw PlatformError.invalidResponse("Отсутствует исходный ответ сервера для экспорта") }
        var bytes = Data("{\"format\":\"openradioinspector-sweep-occupancy\",\"format_version\":1,\"data\":".utf8)
        bytes.append(exportPayload); bytes.append(contentsOf: "}\n".utf8)
        return bytes
    }
}

extension PlatformClient {
    public func sweepOccupancy(sessionID: String, sweepID: String, before: Int, after: Int, thresholdDbm: Double) async throws -> PlatformSweepOccupancy {
        struct Body: Encodable, Sendable { let sweepId: String; let before: Int; let after: Int; let thresholdDbm: Double }
        guard contextScopeID(sessionID), contextSweepID(sweepID), PlatformContextCounts.valid(before),
              PlatformContextCounts.valid(after), thresholdDbm.isFinite else {
            throw PlatformError.invalidCommand("Нужны ID, N1/N2 от 0 до 16 и конечный порог dBm")
        }
        let body = Body(sweepId: sweepID, before: before, after: after, thresholdDbm: thresholdDbm)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        var wireResponse: Data?
        let _: PlatformSweepOccupancy = try await post("/sessions/\(Self.segment(sessionID))/sweep-occupancy", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            wireResponse = bytes
        })
        try Task.checkCancellation()
        guard let wireResponse else { throw PlatformError.invalidResponse("Отсутствует ответ сервера") }
        let result = try PlatformSweepOccupancy.validatedResponse(wireResponse)
        guard PlatformSweepContext.sameID(result.context.sessionId, sessionID),
              PlatformSweepContext.sameID(result.context.anchorId, sweepID),
              result.context.requested.before == before, result.context.requested.after == after,
              result.occupancy.thresholdDbm == thresholdDbm else {
            throw PlatformError.invalidResponse("Сервер вернул другое окно или порог")
        }
        return result
    }
}

public struct PlatformInterceptSpread: Decodable, Equatable, Sendable {
    public let min: Double?
    public let median: Double?
    public let max: Double?

    fileprivate func isValid(active: Bool) -> Bool {
        if !active { return min == nil && median == nil && max == nil }
        guard let min, let median, let max,
              min.isFinite, median.isFinite, max.isFinite,
              min >= 0, min <= median + 1e-12, median <= max + 1e-12 else { return false }
        return true
    }
}

public struct PlatformInterceptGuaranteed: Decodable, Equatable, Sendable {
    public let lower: Double?
    public let sequential: Double?
    public let upper: Double?

    fileprivate func isValid(resolved: Bool) -> Bool {
        if !resolved { return lower == nil && sequential == nil && upper == nil }
        guard let lower, let sequential, let upper,
              lower.isFinite, sequential.isFinite, upper.isFinite,
              upper >= 0, upper <= sequential + 1e-12, sequential <= lower + 1e-12 else { return false }
        return true
    }
}

public struct PlatformInterceptRow: Decodable, Equatable, Sendable {
    public let seconds: Double
    public let lower: Double?
    public let sequential: Double?
    public let upper: Double?
}

/// Timing-only intercept bounds reported by the core; detection probability is explicitly unknown (nil).
public struct PlatformInterceptSummary: Decodable, Equatable, Sendable {
    public let method: String
    public let durationsSeconds: [Double]
    public let cycleCount: Int
    public let cycleTimeSeconds: Double
    public let coveredTimeSeconds: Double
    public let coveredFraction: Double?
    public let revisitSeconds: PlatformInterceptSpread
    public let coveredCycleSeconds: PlatformInterceptSpread
    public let blindSeconds: PlatformInterceptSpread
    public let guaranteedSeconds: PlatformInterceptGuaranteed
    public let intercept: [PlatformInterceptRow]

    private enum CodingKeys: String, CodingKey, Sendable {
        case method, durationsSeconds, cycleCount, cycleTimeSeconds, coveredTimeSeconds, coveredFraction
        case revisitSeconds, coveredCycleSeconds, blindSeconds, guaranteedSeconds, intercept, detectionProbability
    }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        method = try v.decode(String.self, forKey: .method)
        durationsSeconds = try v.decode([Double].self, forKey: .durationsSeconds)
        cycleCount = try v.decode(Int.self, forKey: .cycleCount)
        cycleTimeSeconds = try v.decode(Double.self, forKey: .cycleTimeSeconds)
        coveredTimeSeconds = try v.decode(Double.self, forKey: .coveredTimeSeconds)
        coveredFraction = try v.decodeIfPresent(Double.self, forKey: .coveredFraction)
        revisitSeconds = try v.decode(PlatformInterceptSpread.self, forKey: .revisitSeconds)
        coveredCycleSeconds = try v.decode(PlatformInterceptSpread.self, forKey: .coveredCycleSeconds)
        blindSeconds = try v.decode(PlatformInterceptSpread.self, forKey: .blindSeconds)
        guaranteedSeconds = try v.decode(PlatformInterceptGuaranteed.self, forKey: .guaranteedSeconds)
        intercept = try v.decode([PlatformInterceptRow].self, forKey: .intercept)
        let resolved = cycleTimeSeconds > 0
        guard try v.decodeNil(forKey: .detectionProbability),
              method == "periodic_scan_bounds",
              (1...16).contains(durationsSeconds.count),
              durationsSeconds.allSatisfy({ $0.isFinite && $0 > 0 && $0 <= 86_400 }),
              zip(durationsSeconds, durationsSeconds.dropFirst()).allSatisfy({ $0 < $1 }),
              (0...32).contains(cycleCount),
              cycleTimeSeconds.isFinite, cycleTimeSeconds >= 0,
              coveredTimeSeconds.isFinite, coveredTimeSeconds >= 0, coveredTimeSeconds <= cycleTimeSeconds + 1e-12,
              revisitSeconds.isValid(active: cycleCount > 0),
              coveredCycleSeconds.isValid(active: cycleCount > 0),
              blindSeconds.isValid(active: cycleCount > 0),
              guaranteedSeconds.isValid(resolved: resolved),
              resolved ? (coveredFraction.map { $0.isFinite && $0 >= 0 && $0 <= 1 } == true) : (coveredFraction == nil),
              intercept.count == durationsSeconds.count else {
            throw PlatformError.invalidResponse("Некорректная сводка границ перехвата")
        }
        for (row, duration) in zip(intercept, durationsSeconds) {
            guard row.seconds == duration else {
                throw PlatformError.invalidResponse("Некорректная длительность в строке границ перехвата")
            }
            if resolved {
                guard let lo = row.lower, let seq = row.sequential, let up = row.upper,
                      [lo, seq, up].allSatisfy({ $0.isFinite && $0 >= 0 && $0 <= 1 }),
                      lo <= seq + 1e-12, seq <= up + 1e-12 else {
                    throw PlatformError.invalidResponse("Нарушен порядок оценок перехвата")
                }
            } else {
                guard row.lower == nil, row.sequential == nil, row.upper == nil else {
                    throw PlatformError.invalidResponse("Оценки без циклов должны отсутствовать")
                }
            }
        }
    }
}

public struct PlatformSweepIntercept: Decodable, Equatable, Sendable {
    public let context: PlatformSweepContext
    public let durationsSeconds: [Double]
    public let intercept: PlatformInterceptSummary
    private var exportPayload: Data?
    private enum CodingKeys: String, CodingKey, Sendable { case durationsSeconds, intercept }

    public init(from decoder: Decoder) throws {
        context = try PlatformSweepContext(from: decoder)
        let v = try decoder.container(keyedBy: CodingKeys.self)
        durationsSeconds = try v.decode([Double].self, forKey: .durationsSeconds)
        intercept = try v.decode(PlatformInterceptSummary.self, forKey: .intercept)
        guard durationsSeconds == intercept.durationsSeconds,
              intercept.cycleCount == context.items.count - 1 else {
            throw PlatformError.invalidResponse("Границы перехвата не соответствуют архивному окну")
        }
    }
    public static func == (a: Self, b: Self) -> Bool {
        a.context == b.context && a.durationsSeconds == b.durationsSeconds && a.intercept == b.intercept
    }

    public static func validatedDurations(_ raw: [Double]) -> [Double]? {
        guard (1...16).contains(raw.count),
              raw.allSatisfy({ $0.isFinite && $0 > 0 && $0 <= 86_400 }) else { return nil }
        let normalized = raw.map { $0 == 0 ? 0.0 : $0 }.sorted()
        guard zip(normalized, normalized.dropFirst()).allSatisfy({ $0 < $1 }) else { return nil }
        return normalized
    }

    public static func validatedResponse(_ bytes: Data) throws -> Self {
        var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        struct Response: Decodable, Sendable { let contract: String; let contractVersion: Int; let data: PlatformSweepIntercept }
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Response.self, from: bytes)
        guard response.contract == "openradioinspector-platform", response.contractVersion == 1 else {
            throw PlatformError.invalidResponse("Неизвестный контракт границ перехвата")
        }
        var result = response.data
        result.exportPayload = try platformRawPayload(bytes)
        return result
    }

    public func exportData() throws -> Data {
        guard let exportPayload else { throw PlatformError.invalidResponse("Отсутствует исходный ответ сервера для экспорта") }
        var bytes = Data("{\"format\":\"openradioinspector-sweep-intercept\",\"format_version\":1,\"data\":".utf8)
        bytes.append(exportPayload); bytes.append(contentsOf: "}\n".utf8)
        return bytes
    }
}

extension PlatformClient {
    public func sweepIntercept(sessionID: String, sweepID: String, before: Int, after: Int, durationsSeconds: [Double]) async throws -> PlatformSweepIntercept {
        struct Body: Encodable, Sendable { let sweepId: String; let before: Int; let after: Int; let durationsSeconds: [Double] }
        guard contextScopeID(sessionID), contextSweepID(sweepID), PlatformContextCounts.valid(before),
              PlatformContextCounts.valid(after),
              let expectedDurations = PlatformSweepIntercept.validatedDurations(durationsSeconds) else {
            throw PlatformError.invalidCommand("Нужны ID, N1/N2 от 0 до 16 и 1…16 различных длительностей (0, 86400] с")
        }
        let body = Body(sweepId: sweepID, before: before, after: after, durationsSeconds: expectedDurations)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        var wireResponse: Data?
        let _: PlatformSweepIntercept = try await post("/sessions/\(Self.segment(sessionID))/sweep-intercept", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            wireResponse = bytes
        })
        try Task.checkCancellation()
        guard let wireResponse else { throw PlatformError.invalidResponse("Отсутствует ответ сервера") }
        let result = try PlatformSweepIntercept.validatedResponse(wireResponse)
        guard PlatformSweepContext.sameID(result.context.sessionId, sessionID),
              PlatformSweepContext.sameID(result.context.anchorId, sweepID),
              result.context.requested.before == before, result.context.requested.after == after,
              result.durationsSeconds == expectedDurations else {
            throw PlatformError.invalidResponse("Сервер вернул другое окно или длительности")
        }
        return result
    }
}

public struct PlatformConclusionConditions: Decodable, Equatable, Sendable {
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let minHz: Int64
    public let maxHz: Int64
    public let points: Int
    public let levelUnit: String
    public let sweeps: Int
    public let anchorId: String
    public let streamId: String
    public let sessionId: String
    public let requested: PlatformContextCounts
    public let missing: PlatformContextCounts
    public let complete: Bool
}

public struct PlatformConclusionPeak: Decodable, Equatable, Sendable {
    public let level: Double
    public let frequencyHz: Int64
    public let offset: Int
    public let sweepId: String
}

public struct PlatformConclusionTopBin: Decodable, Equatable, Sendable {
    public let offset: Int
    public let frequencyHz: Int64
    public let exceeding: Int
    public let samples: Int
}

public struct PlatformConclusionRegistered: Decodable, Equatable, Sendable {
    public let thresholdDbm: Double
    public let comparison: String
    public let exceedingSamples: Int
    public let sampleCount: Int
    public let binsWithExceedance: Int
    public let bins: Int
    public let exceedanceCounts: [Int]
    public let topBins: [PlatformConclusionTopBin]
}

public struct PlatformConclusionTimingBound: Decodable, Equatable, Sendable {
    public let seconds: Double
    public let atLeast: Double?
    public let sequential: Double?
    public let atMost: Double?
}

public struct PlatformConclusionTiming: Decodable, Equatable, Sendable {
    public let cycleCount: Int
    public let bounds: [PlatformConclusionTimingBound]
    public let shortestCoveringSeconds: Double?
    public let blindMedianSeconds: Double?
    public let blindMaxSeconds: Double?
}

public struct PlatformConclusionDisclaimer: Decodable, Equatable, Sendable {
    public let code: String
    public let text: String
}

public struct PlatformConclusionSummary: Decodable, Equatable, Sendable {
    public let method: String
    public let conditions: PlatformConclusionConditions
    public let peak: PlatformConclusionPeak
    public let registered: PlatformConclusionRegistered?
    public let timing: PlatformConclusionTiming
    public let notEstablished: [PlatformConclusionDisclaimer]

    private enum CodingKeys: String, CodingKey, Sendable {
        case method, conditions, peak, registered, timing, detectionProbability, notEstablished
    }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        method = try v.decode(String.self, forKey: .method)
        conditions = try v.decode(PlatformConclusionConditions.self, forKey: .conditions)
        peak = try v.decode(PlatformConclusionPeak.self, forKey: .peak)
        registered = try v.decodeIfPresent(PlatformConclusionRegistered.self, forKey: .registered)
        timing = try v.decode(PlatformConclusionTiming.self, forKey: .timing)
        notEstablished = try v.decode([PlatformConclusionDisclaimer].self, forKey: .notEstablished)
        guard method == "window_observation_conclusion",
              v.contains(.detectionProbability),
              try v.decodeNil(forKey: .detectionProbability),
              conditions.durationSeconds.isFinite, conditions.durationSeconds >= 0,
              peak.level.isFinite,
              notEstablished.count >= 4,
              notEstablished.allSatisfy({ !$0.code.isEmpty && !$0.text.isEmpty }),
              notEstablished.contains(where: { $0.code == "absence" }),
              notEstablished.contains(where: { $0.code == "probability" }) else {
            throw PlatformError.invalidResponse("Некорректная сводка заключения по окну наблюдения")
        }
    }
}

public struct PlatformObservationConclusion: Decodable, Equatable, Sendable {
    public let window: PlatformSweepIntercept
    public let thresholdDbm: Double?
    public let conclusion: PlatformConclusionSummary
    private var exportPayload: Data?
    private enum CodingKeys: String, CodingKey, Sendable { case window, thresholdDbm, conclusion }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        window = try v.decode(PlatformSweepIntercept.self, forKey: .window)
        guard v.contains(.thresholdDbm) else {
            throw PlatformError.invalidResponse("Отсутствует поле threshold_dbm в заключении")
        }
        thresholdDbm = try v.decodeIfPresent(Double.self, forKey: .thresholdDbm)
        if let thr = thresholdDbm, !thr.isFinite {
            throw PlatformError.invalidResponse("Некорректный порог в заключении")
        }
        conclusion = try v.decode(PlatformConclusionSummary.self, forKey: .conclusion)
        let ctx = window.context
        guard conclusion.conditions.sessionId == ctx.sessionId,
              conclusion.conditions.streamId == ctx.streamId,
              conclusion.conditions.anchorId == ctx.anchorId,
              conclusion.conditions.sweeps == ctx.items.count,
              conclusion.conditions.points == ctx.points,
              conclusion.conditions.complete == ctx.complete,
              peakValid(conclusion.peak, context: ctx),
              conclusion.timing.cycleCount == window.intercept.cycleCount,
              conclusion.timing.bounds.count == window.durationsSeconds.count else {
            throw PlatformError.invalidResponse("Заключение не согласовано с архивным окном")
        }
        if let thr = thresholdDbm {
            guard let reg = conclusion.registered,
                  reg.thresholdDbm == thr,
                  reg.comparison == "strictly_greater",
                  reg.sampleCount == ctx.items.count,
                  reg.bins == ctx.points,
                  reg.exceedanceCounts.count == ctx.points,
                  reg.exceedingSamples >= 0,
                  reg.topBins.count <= 5 else {
                throw PlatformError.invalidResponse("Некорректная сводка превышений порога в заключении")
            }
        } else if conclusion.registered != nil {
            throw PlatformError.invalidResponse("Заключение без порога не должно содержать превышений")
        }
    }

    private func peakValid(_ peak: PlatformConclusionPeak, context: PlatformSweepContext) -> Bool {
        peak.offset >= 0 && peak.offset < context.points && peak.frequencyHz == context.frequenciesHz[peak.offset]
    }

    public static func == (a: Self, b: Self) -> Bool {
        a.window == b.window && a.thresholdDbm == b.thresholdDbm && a.conclusion == b.conclusion
    }

    public static func validatedResponse(_ bytes: Data) throws -> Self {
        var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        struct Response: Decodable, Sendable { let contract: String; let contractVersion: Int; let data: PlatformObservationConclusion }
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Response.self, from: bytes)
        guard response.contract == "openradioinspector-platform", response.contractVersion == 1 else {
            throw PlatformError.invalidResponse("Неизвестный контракт заключения по окну наблюдения")
        }
        var result = response.data
        result.exportPayload = try platformRawPayload(bytes)
        return result
    }

    public func exportData() throws -> Data {
        guard let exportPayload else { throw PlatformError.invalidResponse("Отсутствует исходный ответ сервера для экспорта") }
        var bytes = Data("{\"format\":\"openradioinspector-observation-conclusion\",\"format_version\":1,\"data\":".utf8)
        bytes.append(exportPayload); bytes.append(contentsOf: "}\n".utf8)
        return bytes
    }
}

extension PlatformClient {
    public func observationConclusion(
        sessionID: String,
        sweepID: String,
        before: Int,
        after: Int,
        durationsSeconds: [Double],
        thresholdDbm: Double? = nil
    ) async throws -> PlatformObservationConclusion {
        struct Body: Encodable, Sendable {
            let sweepId: String
            let before: Int
            let after: Int
            let durationsSeconds: [Double]
            let thresholdDbm: Double?
            enum CodingKeys: String, CodingKey { case sweepId, before, after, durationsSeconds, thresholdDbm }
            func encode(to encoder: Encoder) throws {
                var c = encoder.container(keyedBy: CodingKeys.self)
                try c.encode(sweepId, forKey: .sweepId)
                try c.encode(before, forKey: .before)
                try c.encode(after, forKey: .after)
                try c.encode(durationsSeconds, forKey: .durationsSeconds)
                if let thresholdDbm { try c.encode(thresholdDbm, forKey: .thresholdDbm) }
                else { try c.encodeNil(forKey: .thresholdDbm) }
            }
        }
        if let thr = thresholdDbm, !thr.isFinite {
            throw PlatformError.invalidCommand("Порог заключения должен быть конечным числом dBm или nil")
        }
        guard contextScopeID(sessionID), contextSweepID(sweepID), PlatformContextCounts.valid(before),
              PlatformContextCounts.valid(after),
              let expectedDurations = PlatformSweepIntercept.validatedDurations(durationsSeconds) else {
            throw PlatformError.invalidCommand("Нужны ID, N1/N2 от 0 до 16 и 1…16 различных длительностей (0, 86400] с")
        }
        let body = Body(sweepId: sweepID, before: before, after: after, durationsSeconds: expectedDurations, thresholdDbm: thresholdDbm)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        var wireResponse: Data?
        let _: PlatformObservationConclusion = try await post("/sessions/\(Self.segment(sessionID))/observation-conclusion", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            wireResponse = bytes
        })
        try Task.checkCancellation()
        guard let wireResponse else { throw PlatformError.invalidResponse("Отсутствует ответ сервера") }
        let result = try PlatformObservationConclusion.validatedResponse(wireResponse)
        guard PlatformSweepContext.sameID(result.window.context.sessionId, sessionID),
              PlatformSweepContext.sameID(result.window.context.anchorId, sweepID),
              result.window.context.requested.before == before, result.window.context.requested.after == after,
              result.window.durationsSeconds == expectedDurations,
              result.thresholdDbm == thresholdDbm else {
            throw PlatformError.invalidResponse("Сервер вернул другое окно, длительности или порог")
        }
        return result
    }
}

public struct PlatformJournalSource: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let boundary: Int
    public let sweepsBoundary: Int
    public let sweeps: Int
    public let events: Int
    public let recordSha256: String
    public let journalSha256: String
}

public struct PlatformJournalConditions: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let beforeSeconds: Double?
    public let afterSeconds: Double?
    public let sweeps: Int
    public let boundary: Int
    public let sweepsBoundary: Int
    public let medianCycleSeconds: Double?
    public let breakThresholdSeconds: Double?
    public let thresholdFrom: String
    public let events: Int
    public let listedEvents: Int
}

public struct PlatformJournalEvent: Decodable, Equatable, Sendable {
    public let sequence: Int
    public let eventType: String
    public let occurredAt: String
    public let streamId: String?
    public let state: String?
}

public struct PlatformJournalBreakEntry: Decodable, Equatable, Sendable {
    public let afterSweepId: String
    public let beforeSweepId: String
    public let from: String
    public let until: String
    public let seconds: Double
    public let events: [PlatformJournalEvent]
}

public struct PlatformJournalBreaks: Decodable, Equatable, Sendable {
    public let count: Int
    public let totalSeconds: Double
    public let largest: [PlatformJournalBreakEntry]
    public let share: Double
}

public struct PlatformJournalSummary: Decodable, Equatable, Sendable {
    public let method: String
    public let source: PlatformJournalSource
    public let conditions: PlatformJournalConditions
    public let events: [PlatformJournalEvent]
    public let counts: [String: Int]
    public let breaks: PlatformJournalBreaks
    public let notEstablished: [PlatformConclusionDisclaimer]
}

private func validHex64(_ value: String) -> Bool {
    value.utf8.count == 64 && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
}

public struct PlatformSessionJournal: Decodable, Equatable, Sendable {
    public let source: PlatformJournalSource
    public let maxGapSeconds: Double?
    public let journal: PlatformJournalSummary
    private var exportPayload: Data?
    private enum CodingKeys: String, CodingKey, Sendable { case source, maxGapSeconds, journal }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        source = try v.decode(PlatformJournalSource.self, forKey: .source)
        guard v.contains(.maxGapSeconds) else {
            throw PlatformError.invalidResponse("Отсутствует поле max_gap_seconds в журнале сеанса")
        }
        maxGapSeconds = try v.decodeIfPresent(Double.self, forKey: .maxGapSeconds)
        if let gap = maxGapSeconds, (!gap.isFinite || gap <= 0 || gap < 1e-6) {
            throw PlatformError.invalidResponse("Некорректный порог разрыва в журнале сеанса")
        }
        journal = try v.decode(PlatformJournalSummary.self, forKey: .journal)
        let cond = journal.conditions
        let totalCounted = journal.counts.values.reduce(0, +)
        guard journal.method == "archive_session_journal",
              journal.source == source,
              contextScopeID(source.sessionId),
              contextScopeID(source.streamId),
              source.boundary >= 0,
              source.sweepsBoundary >= 0,
              source.sweeps >= 1,
              source.events >= 0,
              validHex64(source.recordSha256),
              validHex64(source.journalSha256),
              cond.sessionId == source.sessionId,
              cond.streamId == source.streamId,
              cond.from == source.from,
              cond.until == source.until,
              cond.sweeps == source.sweeps,
              cond.events == source.events,
              cond.boundary == source.boundary,
              cond.sweepsBoundary == source.sweepsBoundary,
              cond.durationSeconds.isFinite, cond.durationSeconds >= 0,
              ["none", "option", "median_cycle"].contains(cond.thresholdFrom),
              cond.listedEvents == journal.events.count,
              journal.events.allSatisfy({ $0.sequence >= 1 && !$0.eventType.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !$0.occurredAt.isEmpty }),
              journal.counts.values.allSatisfy({ $0 >= 0 }),
              totalCounted == source.events,
              journal.breaks.count >= 0,
              journal.breaks.totalSeconds.isFinite, journal.breaks.totalSeconds >= 0,
              journal.breaks.share.isFinite, journal.breaks.share >= 0,
              journal.breaks.largest.count <= 5,
              journal.notEstablished.count >= 2,
              journal.notEstablished.allSatisfy({ !$0.code.isEmpty && !$0.text.isEmpty }),
              journal.notEstablished.contains(where: { $0.code == "selection" }),
              journal.notEstablished.contains(where: { $0.code == "ether" }) else {
            throw PlatformError.invalidResponse("Некорректная или несогласованная сводка журнала сеанса")
        }
    }

    public static func == (a: Self, b: Self) -> Bool {
        a.source == b.source && a.maxGapSeconds == b.maxGapSeconds && a.journal == b.journal
    }

    public static func validatedResponse(_ bytes: Data) throws -> Self {
        var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        struct Response: Decodable, Sendable { let contract: String; let contractVersion: Int; let data: PlatformSessionJournal }
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Response.self, from: bytes)
        guard response.contract == "openradioinspector-platform", response.contractVersion == 1 else {
            throw PlatformError.invalidResponse("Неизвестный контракт журнала сеанса")
        }
        var result = response.data
        result.exportPayload = try platformRawPayload(bytes)
        return result
    }

    public func exportData() throws -> Data {
        guard let exportPayload else { throw PlatformError.invalidResponse("Отсутствует исходный ответ сервера для экспорта") }
        var bytes = Data("{\"format\":\"openradioinspector-session-journal\",\"format_version\":1,\"data\":".utf8)
        bytes.append(exportPayload); bytes.append(contentsOf: "}\n".utf8)
        return bytes
    }
}

extension PlatformClient {
    public func sessionJournal(
        sessionID: String,
        streamID: String? = nil,
        from: String? = nil,
        until: String? = nil,
        maxGapSeconds: Double? = nil
    ) async throws -> PlatformSessionJournal {
        struct Body: Encodable, Sendable {
            let streamId: String?
            let from: String?
            let until: String?
            let maxGapSeconds: Double?
            enum CodingKeys: String, CodingKey { case streamId, from, until, maxGapSeconds }
            func encode(to encoder: Encoder) throws {
                var c = encoder.container(keyedBy: CodingKeys.self)
                if let streamId { try c.encode(streamId, forKey: .streamId) } else { try c.encodeNil(forKey: .streamId) }
                if let from { try c.encode(from, forKey: .from) } else { try c.encodeNil(forKey: .from) }
                if let until { try c.encode(until, forKey: .until) } else { try c.encodeNil(forKey: .until) }
                if let maxGapSeconds { try c.encode(maxGapSeconds, forKey: .maxGapSeconds) } else { try c.encodeNil(forKey: .maxGapSeconds) }
            }
        }
        guard contextScopeID(sessionID) else {
            throw PlatformError.invalidCommand("Нужен корректный ID сеанса")
        }
        if let streamID, (!contextScopeID(streamID) || streamID.unicodeScalars.count > 128) {
            throw PlatformError.invalidCommand("stream_id должен быть непустой строкой до 128 символов или nil")
        }
        if let gap = maxGapSeconds, (!gap.isFinite || gap <= 0 || gap < 1e-6) {
            throw PlatformError.invalidCommand("Порог разрыва должен быть конечным числом >= 0.000001 с")
        }
        let body = Body(streamId: streamID, from: from, until: until, maxGapSeconds: maxGapSeconds)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        var wireResponse: Data?
        let _: PlatformSessionJournal = try await post("/sessions/\(Self.segment(sessionID))/session-journal", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            wireResponse = bytes
        })
        try Task.checkCancellation()
        guard let wireResponse else { throw PlatformError.invalidResponse("Отсутствует ответ сервера") }
        let result = try PlatformSessionJournal.validatedResponse(wireResponse)
        guard PlatformSweepContext.sameID(result.source.sessionId, sessionID),
              streamID == nil || PlatformSweepContext.sameID(result.source.streamId, streamID),
              result.maxGapSeconds == maxGapSeconds else {
            throw PlatformError.invalidResponse("Сервер вернул другой сеанс, поток или порог разрыва")
        }
        return result
    }
}

public struct PlatformPeriodSource: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let boundary: Int
    public let sweeps: Int
    public let recordSha256: String
}

public struct PlatformPeriodConditions: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let beforeSeconds: Double?
    public let afterSeconds: Double?
    public let sweeps: Int
    public let runs: Int
    public let boundary: Int
}

public struct PlatformPeriodRun: Decodable, Equatable, Sendable {
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let firstSweepId: String
    public let lastSweepId: String
    public let minHz: Int64
    public let maxHz: Int64
    public let points: Int
    public let sweeps: Int
    public let settingsVariants: Int
    public let registered: PlatformConclusionRegistered
    public let peak: PlatformConclusionPeak
    public let timing: PlatformConclusionTiming
    public let periodShare: Double
}

public struct PlatformPeriodRegisteredTotal: Decodable, Equatable, Sendable {
    public let thresholdDbm: Double
    public let comparison: String
    public let exceedingSamples: Int
    public let samples: Int
    public let runsWithExceedance: Int
}

public struct PlatformPeriodPeak: Decodable, Equatable, Sendable {
    public let level: Double
    public let frequencyHz: Int64
    public let offset: Int
    public let sweepId: String
    public let run: Int
}

public struct PlatformPeriodGapEntry: Decodable, Equatable, Sendable {
    public let afterSweepId: String
    public let beforeSweepId: String
    public let from: String
    public let until: String
    public let seconds: Double
}

public struct PlatformPeriodBetweenSweeps: Decodable, Equatable, Sendable {
    public let count: Int
    public let totalSeconds: Double
    public let largest: [PlatformPeriodGapEntry]
}

public struct PlatformPeriodSummary: Decodable, Equatable, Sendable {
    public let method: String
    public let source: PlatformPeriodSource
    public let conditions: PlatformPeriodConditions
    public let runs: [PlatformPeriodRun]
    public let registered: PlatformPeriodRegisteredTotal
    public let peak: PlatformPeriodPeak
    public let betweenSweeps: PlatformPeriodBetweenSweeps
    public let durationsSeconds: [Double]
    public let notEstablished: [PlatformConclusionDisclaimer]

    private enum CodingKeys: String, CodingKey, Sendable {
        case method, source, conditions, runs, registered, peak, betweenSweeps, durationsSeconds, detectionProbability, notEstablished
    }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        method = try v.decode(String.self, forKey: .method)
        source = try v.decode(PlatformPeriodSource.self, forKey: .source)
        conditions = try v.decode(PlatformPeriodConditions.self, forKey: .conditions)
        runs = try v.decode([PlatformPeriodRun].self, forKey: .runs)
        registered = try v.decode(PlatformPeriodRegisteredTotal.self, forKey: .registered)
        peak = try v.decode(PlatformPeriodPeak.self, forKey: .peak)
        betweenSweeps = try v.decode(PlatformPeriodBetweenSweeps.self, forKey: .betweenSweeps)
        durationsSeconds = try v.decode([Double].self, forKey: .durationsSeconds)
        notEstablished = try v.decode([PlatformConclusionDisclaimer].self, forKey: .notEstablished)
        guard method == "archive_period_observation_conclusion",
              v.contains(.detectionProbability),
              try v.decodeNil(forKey: .detectionProbability) else {
            throw PlatformError.invalidResponse("Некорректный метод или вероятность в заключении за период")
        }
    }
}

public struct PlatformPeriodConclusion: Decodable, Equatable, Sendable {
    public let source: PlatformPeriodSource
    public let thresholdDbm: Double
    public let durationsSeconds: [Double]
    public let conclusion: PlatformPeriodSummary
    private var exportPayload: Data?
    private enum CodingKeys: String, CodingKey, Sendable { case source, thresholdDbm, durationsSeconds, conclusion }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        source = try v.decode(PlatformPeriodSource.self, forKey: .source)
        thresholdDbm = try v.decode(Double.self, forKey: .thresholdDbm)
        durationsSeconds = try v.decode([Double].self, forKey: .durationsSeconds)
        conclusion = try v.decode(PlatformPeriodSummary.self, forKey: .conclusion)
        guard thresholdDbm.isFinite,
              let expectedDurations = PlatformSweepIntercept.validatedDurations(durationsSeconds),
              expectedDurations == durationsSeconds,
              conclusion.source == source,
              conclusion.durationsSeconds == durationsSeconds,
              contextScopeID(source.sessionId),
              contextScopeID(source.streamId),
              source.boundary >= 0,
              source.sweeps >= 1,
              validHex64(source.recordSha256),
              conclusion.conditions.sessionId == source.sessionId,
              conclusion.conditions.streamId == source.streamId,
              conclusion.conditions.from == source.from,
              conclusion.conditions.until == source.until,
              conclusion.conditions.sweeps == source.sweeps,
              conclusion.conditions.boundary == source.boundary,
              conclusion.conditions.durationSeconds.isFinite,
              conclusion.conditions.durationSeconds >= 0,
              !conclusion.runs.isEmpty,
              conclusion.conditions.runs == conclusion.runs.count,
              conclusion.runs.allSatisfy({ $0.sweeps >= 1 && $0.points >= 1 && $0.settingsVariants >= 1 && $0.durationSeconds.isFinite && $0.durationSeconds >= 0 && $0.periodShare.isFinite && $0.periodShare >= 0 }),
              conclusion.runs.reduce(0, { $0 + $1.sweeps }) == source.sweeps,
              conclusion.registered.thresholdDbm == thresholdDbm,
              conclusion.registered.comparison == "strictly_greater",
              conclusion.registered.exceedingSamples >= 0,
              conclusion.registered.samples >= source.sweeps,
              (0...conclusion.runs.count).contains(conclusion.registered.runsWithExceedance),
              conclusion.peak.level.isFinite,
              (1...conclusion.runs.count).contains(conclusion.peak.run),
              conclusion.betweenSweeps.count == source.sweeps - 1,
              conclusion.betweenSweeps.totalSeconds.isFinite,
              conclusion.betweenSweeps.totalSeconds >= 0,
              conclusion.betweenSweeps.largest.count <= 5,
              conclusion.notEstablished.count >= 5,
              conclusion.notEstablished.allSatisfy({ !$0.code.isEmpty && !$0.text.isEmpty }),
              conclusion.notEstablished.contains(where: { $0.code == "selection" }),
              conclusion.notEstablished.contains(where: { $0.code == "absence" }),
              conclusion.notEstablished.contains(where: { $0.code == "probability" }) else {
            throw PlatformError.invalidResponse("Некорректная или несогласованная сводка заключения за период")
        }
    }

    public static func == (a: Self, b: Self) -> Bool {
        a.source == b.source && a.thresholdDbm == b.thresholdDbm && a.durationsSeconds == b.durationsSeconds && a.conclusion == b.conclusion
    }

    public static func validatedResponse(_ bytes: Data) throws -> Self {
        var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        struct Response: Decodable, Sendable { let contract: String; let contractVersion: Int; let data: PlatformPeriodConclusion }
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Response.self, from: bytes)
        guard response.contract == "openradioinspector-platform", response.contractVersion == 1 else {
            throw PlatformError.invalidResponse("Неизвестный контракт заключения за период")
        }
        var result = response.data
        result.exportPayload = try platformRawPayload(bytes)
        return result
    }

    public func exportData() throws -> Data {
        guard let exportPayload else { throw PlatformError.invalidResponse("Отсутствует исходный ответ сервера для экспорта") }
        var bytes = Data("{\"format\":\"openradioinspector-period-conclusion\",\"format_version\":1,\"data\":".utf8)
        bytes.append(exportPayload); bytes.append(contentsOf: "}\n".utf8)
        return bytes
    }
}

extension PlatformClient {
    public func periodConclusion(
        sessionID: String,
        thresholdDbm: Double,
        durationsSeconds: [Double],
        streamID: String? = nil,
        from: String? = nil,
        until: String? = nil
    ) async throws -> PlatformPeriodConclusion {
        struct Body: Encodable, Sendable {
            let streamId: String?
            let from: String?
            let until: String?
            let thresholdDbm: Double
            let durationsSeconds: [Double]
            enum CodingKeys: String, CodingKey { case streamId, from, until, thresholdDbm, durationsSeconds }
            func encode(to encoder: Encoder) throws {
                var c = encoder.container(keyedBy: CodingKeys.self)
                if let streamId { try c.encode(streamId, forKey: .streamId) } else { try c.encodeNil(forKey: .streamId) }
                if let from { try c.encode(from, forKey: .from) } else { try c.encodeNil(forKey: .from) }
                if let until { try c.encode(until, forKey: .until) } else { try c.encodeNil(forKey: .until) }
                try c.encode(thresholdDbm, forKey: .thresholdDbm)
                try c.encode(durationsSeconds, forKey: .durationsSeconds)
            }
        }
        guard contextScopeID(sessionID) else {
            throw PlatformError.invalidCommand("Нужен корректный ID сеанса")
        }
        if let streamID, (!contextScopeID(streamID) || streamID.unicodeScalars.count > 128) {
            throw PlatformError.invalidCommand("stream_id должен быть непустой строкой до 128 символов или nil")
        }
        guard thresholdDbm.isFinite else {
            throw PlatformError.invalidCommand("Порог должен быть конечным числом dBm")
        }
        guard let expectedDurations = PlatformSweepIntercept.validatedDurations(durationsSeconds) else {
            throw PlatformError.invalidCommand("Нужно от 1 до 16 различных длительностей в пределах (0, 86400] с")
        }
        let body = Body(streamId: streamID, from: from, until: until, thresholdDbm: thresholdDbm, durationsSeconds: expectedDurations)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        var wireResponse: Data?
        let _: PlatformPeriodConclusion = try await post("/sessions/\(Self.segment(sessionID))/period-conclusion", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            wireResponse = bytes
        })
        try Task.checkCancellation()
        guard let wireResponse else { throw PlatformError.invalidResponse("Отсутствует ответ сервера") }
        let result = try PlatformPeriodConclusion.validatedResponse(wireResponse)
        guard PlatformSweepContext.sameID(result.source.sessionId, sessionID),
              streamID == nil || PlatformSweepContext.sameID(result.source.streamId, streamID),
              result.thresholdDbm == thresholdDbm,
              result.durationsSeconds == expectedDurations else {
            throw PlatformError.invalidResponse("Сервер вернул другой сеанс, поток, порог или длительности")
        }
        return result
    }
}

public struct PlatformDossierSource: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let boundary: Int
    public let sweeps: Int
    public let frequencyHz: Int64
    public let recordSha256: String
}

public struct PlatformDossierConditions: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let beforeSeconds: Double?
    public let afterSeconds: Double?
    public let sweeps: Int
    public let boundary: Int
    public let frequencyHz: Int64
    public let thresholdDbm: Double
    public let comparison: String
    public let medianCycleSeconds: Double?
    public let breakThresholdSeconds: Double?
    public let thresholdFrom: String
    public let coveringSweeps: Int
    public let settingsVariants: Int
    public let breaks: Int
}

public struct PlatformDossierLevels: Decodable, Equatable, Sendable {
    public let exceedingSweeps: Int
    public let min: Double
    public let median: Double
    public let max: Double
    public let maxSweepId: String
}

public struct PlatformDossierEpisodeWidth: Decodable, Equatable, Sendable {
    public let bins: Int
    public let minHz: Int64
    public let maxHz: Int64
    public let sweepId: String
    public let reachesEdge: Bool
}

public struct PlatformDossierEpisodeEntry: Decodable, Equatable, Sendable {
    public let from: String
    public let until: String
    public let seconds: Double
    public let sweeps: Int
    public let firstSweepId: String
    public let lastSweepId: String
    public let minLevel: Double
    public let maxLevel: Double
    public let peakSweepId: String
    public let width: PlatformDossierEpisodeWidth
}

public struct PlatformDossierEpisodes: Decodable, Equatable, Sendable {
    public let count: Int
    public let totalSeconds: Double
    public let singleSweep: Int
    public let kept: Int
    public let list: [PlatformDossierEpisodeEntry]
    public let share: Double
}

public struct PlatformDossierSchedule: Decodable, Equatable, Sendable {
    public let intervals: Int
    public let minSeconds: Double
    public let medianSeconds: Double
    public let maxSeconds: Double
    public let irregular: Int
    public let tolerancePercent: Int
}

public struct PlatformDossierSummary: Decodable, Equatable, Sendable {
    public let method: String
    public let source: PlatformDossierSource
    public let conditions: PlatformDossierConditions
    public let levels: PlatformDossierLevels?
    public let episodes: PlatformDossierEpisodes
    public let schedule: PlatformDossierSchedule?
    public let notEstablished: [PlatformConclusionDisclaimer]
}

public struct PlatformCandidateDossier: Decodable, Equatable, Sendable {
    public let source: PlatformDossierSource
    public let frequencyHz: Int64
    public let thresholdDbm: Double
    public let maxGapSeconds: Double?
    public let dossier: PlatformDossierSummary
    private var exportPayload: Data?
    private enum CodingKeys: String, CodingKey, Sendable { case source, frequencyHz, thresholdDbm, maxGapSeconds, dossier }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        source = try v.decode(PlatformDossierSource.self, forKey: .source)
        frequencyHz = try v.decode(Int64.self, forKey: .frequencyHz)
        thresholdDbm = try v.decode(Double.self, forKey: .thresholdDbm)
        guard v.contains(.maxGapSeconds) else {
            throw PlatformError.invalidResponse("Отсутствует поле max_gap_seconds в карточке кандидата")
        }
        maxGapSeconds = try v.decodeIfPresent(Double.self, forKey: .maxGapSeconds)
        if let gap = maxGapSeconds, (!gap.isFinite || gap < 1e-6) {
            throw PlatformError.invalidResponse("Некорректный порог разрыва в карточке кандидата")
        }
        dossier = try v.decode(PlatformDossierSummary.self, forKey: .dossier)
        guard (0...9_007_199_254_740_991).contains(frequencyHz),
              thresholdDbm.isFinite,
              source.frequencyHz == frequencyHz,
              dossier.method == "archive_candidate_dossier",
              dossier.source == source,
              contextScopeID(source.sessionId),
              contextScopeID(source.streamId),
              source.boundary >= 0,
              source.sweeps >= 1,
              validHex64(source.recordSha256),
              dossier.conditions.sessionId == source.sessionId,
              dossier.conditions.streamId == source.streamId,
              dossier.conditions.from == source.from,
              dossier.conditions.until == source.until,
              dossier.conditions.frequencyHz == frequencyHz,
              dossier.conditions.thresholdDbm == thresholdDbm,
              dossier.conditions.comparison == "strictly_greater",
              dossier.conditions.sweeps == source.sweeps,
              dossier.conditions.boundary == source.boundary,
              (1...source.sweeps).contains(dossier.conditions.coveringSweeps),
              dossier.conditions.settingsVariants >= 1,
              dossier.conditions.breaks >= 0,
              ["none", "option", "median_cycle"].contains(dossier.conditions.thresholdFrom),
              dossier.conditions.durationSeconds.isFinite,
              dossier.conditions.durationSeconds >= 0,
              dossier.episodes.count >= 0,
              (0...dossier.episodes.count).contains(dossier.episodes.singleSweep),
              dossier.episodes.kept == dossier.episodes.list.count,
              dossier.episodes.list.count <= 1_000,
              dossier.episodes.totalSeconds.isFinite,
              dossier.episodes.totalSeconds >= 0,
              dossier.episodes.share.isFinite,
              dossier.episodes.share >= 0,
              (dossier.episodes.count == 0
                  ? (dossier.levels == nil)
                  : (dossier.levels.map { $0.exceedingSweeps >= 1 && $0.exceedingSweeps <= dossier.conditions.coveringSweeps && $0.min.isFinite && $0.median.isFinite && $0.max.isFinite && !$0.maxSweepId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty } == true)),
              (dossier.episodes.count < 2
                  ? (dossier.schedule == nil)
                  : (dossier.schedule.map { $0.intervals == dossier.episodes.count - 1 && $0.minSeconds.isFinite && $0.medianSeconds.isFinite && $0.maxSeconds.isFinite && (0...$0.intervals).contains($0.irregular) && $0.tolerancePercent == 10 } == true)),
              dossier.notEstablished.count >= 5,
              dossier.notEstablished.allSatisfy({ !$0.code.isEmpty && !$0.text.isEmpty }),
              dossier.notEstablished.contains(where: { $0.code == "selection" }),
              dossier.notEstablished.contains(where: { $0.code == "absence" }),
              dossier.notEstablished.contains(where: { $0.code == "probability" }) else {
            throw PlatformError.invalidResponse("Некорректная или несогласованная сводка карточки кандидата")
        }
    }

    public static func == (a: Self, b: Self) -> Bool {
        a.source == b.source && a.frequencyHz == b.frequencyHz && a.thresholdDbm == b.thresholdDbm && a.maxGapSeconds == b.maxGapSeconds && a.dossier == b.dossier
    }

    public static func validatedResponse(_ bytes: Data) throws -> Self {
        var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        struct Response: Decodable, Sendable { let contract: String; let contractVersion: Int; let data: PlatformCandidateDossier }
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Response.self, from: bytes)
        guard response.contract == "openradioinspector-platform", response.contractVersion == 1 else {
            throw PlatformError.invalidResponse("Неизвестный контракт карточки кандидата")
        }
        var result = response.data
        result.exportPayload = try platformRawPayload(bytes)
        return result
    }

    public func exportData() throws -> Data {
        guard let exportPayload else { throw PlatformError.invalidResponse("Отсутствует исходный ответ сервера для экспорта") }
        var bytes = Data("{\"format\":\"openradioinspector-candidate-dossier\",\"format_version\":1,\"data\":".utf8)
        bytes.append(exportPayload); bytes.append(contentsOf: "}\n".utf8)
        return bytes
    }
}

extension PlatformClient {
    public func candidateDossier(
        sessionID: String,
        frequencyHz: Int64,
        thresholdDbm: Double,
        streamID: String? = nil,
        from: String? = nil,
        until: String? = nil,
        maxGapSeconds: Double? = nil
    ) async throws -> PlatformCandidateDossier {
        struct Body: Encodable, Sendable {
            let streamId: String?
            let from: String?
            let until: String?
            let frequencyHz: Int64
            let thresholdDbm: Double
            let maxGapSeconds: Double?
            enum CodingKeys: String, CodingKey { case streamId, from, until, frequencyHz, thresholdDbm, maxGapSeconds }
            func encode(to encoder: Encoder) throws {
                var c = encoder.container(keyedBy: CodingKeys.self)
                if let streamId { try c.encode(streamId, forKey: .streamId) } else { try c.encodeNil(forKey: .streamId) }
                if let from { try c.encode(from, forKey: .from) } else { try c.encodeNil(forKey: .from) }
                if let until { try c.encode(until, forKey: .until) } else { try c.encodeNil(forKey: .until) }
                try c.encode(frequencyHz, forKey: .frequencyHz)
                try c.encode(thresholdDbm, forKey: .thresholdDbm)
                if let maxGapSeconds { try c.encode(maxGapSeconds, forKey: .maxGapSeconds) } else { try c.encodeNil(forKey: .maxGapSeconds) }
            }
        }
        guard contextScopeID(sessionID) else {
            throw PlatformError.invalidCommand("Нужен корректный ID сеанса")
        }
        if let streamID, (!contextScopeID(streamID) || streamID.unicodeScalars.count > 128) {
            throw PlatformError.invalidCommand("stream_id должен быть непустой строкой до 128 символов или nil")
        }
        guard (0...9_007_199_254_740_991).contains(frequencyHz) else {
            throw PlatformError.invalidCommand("Частота кандидата должна быть целым числом герц от 0 до 9 007 199 254 740 991")
        }
        guard thresholdDbm.isFinite else {
            throw PlatformError.invalidCommand("Порог должен быть конечным числом dBm")
        }
        if let gap = maxGapSeconds, (!gap.isFinite || gap < 1e-6) {
            throw PlatformError.invalidCommand("Порог разрыва должен быть положительным числом >= 0.000001 с или nil")
        }
        let body = Body(streamId: streamID, from: from, until: until, frequencyHz: frequencyHz, thresholdDbm: thresholdDbm, maxGapSeconds: maxGapSeconds)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        var wireResponse: Data?
        let _: PlatformCandidateDossier = try await post("/sessions/\(Self.segment(sessionID))/candidate-dossier", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            wireResponse = bytes
        })
        try Task.checkCancellation()
        guard let wireResponse else { throw PlatformError.invalidResponse("Отсутствует ответ сервера") }
        let result = try PlatformCandidateDossier.validatedResponse(wireResponse)
        guard PlatformSweepContext.sameID(result.source.sessionId, sessionID),
              streamID == nil || PlatformSweepContext.sameID(result.source.streamId, streamID),
              result.frequencyHz == frequencyHz,
              result.thresholdDbm == thresholdDbm,
              result.maxGapSeconds == maxGapSeconds else {
            throw PlatformError.invalidResponse("Сервер вернул другой сеанс, поток, частоту, порог или порог разрыва")
        }
        return result
    }
}

public struct PlatformBaselineSource: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let baselineFrom: String?
    public let baselineUntil: String
    public let boundary: Int
    public let sweeps: Int
    public let baselineSweeps: Int
    public let recordSha256: String
    public let baselineSha256: String
}

public struct PlatformBaselinePeriodInfo: Decodable, Equatable, Sendable {
    public let from: String?
    public let until: String?
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let beforeSeconds: Double?
    public let afterSeconds: Double?
    public let sweeps: Int
}

public struct PlatformBaselineConditions: Decodable, Equatable, Sendable {
    public let sessionId: String
    public let streamId: String
    public let from: String?
    public let until: String?
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let beforeSeconds: Double?
    public let afterSeconds: Double?
    public let sweeps: Int
    public let boundary: Int
    public let increaseDb: Double
    public let comparison: String
    public let baseline: PlatformBaselinePeriodInfo
    public let betweenSeconds: Double
}

public struct PlatformBaselineRunRegistered: Decodable, Equatable, Sendable {
    public let increaseDb: Double
    public let comparison: String
    public let exceedingSamples: Int
    public let samples: Int
    public let binsWithExceedance: Int
}

public struct PlatformBaselineBinEntry: Decodable, Equatable, Sendable {
    public let offset: Int
    public let frequencyHz: Int64
    public let baselineDbm: Double
    public let exceeding: Int
    public let samples: Int
    public let increaseDb: Double
    public let levelDbm: Double
    public let sweepId: String
    public let firstAt: String
    public let lastAt: String
}

public struct PlatformBaselinePeakEntry: Decodable, Equatable, Sendable {
    public let offset: Int
    public let frequencyHz: Int64
    public let baselineDbm: Double
    public let exceeding: Int
    public let samples: Int
    public let increaseDb: Double
    public let levelDbm: Double
    public let sweepId: String
    public let firstAt: String
    public let lastAt: String
    public let run: Int
}

public struct PlatformBaselineRun: Decodable, Equatable, Sendable {
    public let startedAt: String
    public let endedAt: String
    public let durationSeconds: Double
    public let firstSweepId: String
    public let lastSweepId: String
    public let minHz: Int64
    public let maxHz: Int64
    public let points: Int
    public let sweeps: Int
    public let compared: Bool
    public let baselineSweeps: Int?
    public let settingsVariants: Int?
    public let registered: PlatformBaselineRunRegistered?
    public let baselineLevels: [Double]?
    public let bins: [PlatformBaselineBinEntry]?
}

public struct PlatformBaselineRegisteredTotal: Decodable, Equatable, Sendable {
    public let increaseDb: Double
    public let comparison: String
    public let exceedingSamples: Int
    public let samples: Int
    public let runsCompared: Int
    public let runsWithoutBaseline: Int
}

public struct PlatformBaselineSummary: Decodable, Equatable, Sendable {
    public let method: String
    public let source: PlatformBaselineSource
    public let conditions: PlatformBaselineConditions
    public let runs: [PlatformBaselineRun]
    public let registered: PlatformBaselineRegisteredTotal
    public let peak: PlatformBaselinePeakEntry?
    public let notEstablished: [PlatformConclusionDisclaimer]
}

public struct PlatformArchiveBaseline: Decodable, Equatable, Sendable {
    public let source: PlatformBaselineSource
    public let increaseDb: Double
    public let difference: PlatformBaselineSummary
    private var exportPayload: Data?
    private enum CodingKeys: String, CodingKey, Sendable { case source, increaseDb, difference }

    public init(from decoder: Decoder) throws {
        let v = try decoder.container(keyedBy: CodingKeys.self)
        source = try v.decode(PlatformBaselineSource.self, forKey: .source)
        increaseDb = try v.decode(Double.self, forKey: .increaseDb)
        difference = try v.decode(PlatformBaselineSummary.self, forKey: .difference)
        let sumSweeps = difference.runs.reduce(0) { $0 + $1.sweeps }
        guard increaseDb.isFinite, (0.0...120.0).contains(increaseDb),
              difference.method == "archive_baseline_difference",
              difference.source == source,
              contextScopeID(source.sessionId),
              contextScopeID(source.streamId),
              !source.baselineUntil.isEmpty,
              source.from != nil,
              source.boundary >= 0,
              source.sweeps >= 1,
              source.baselineSweeps >= 1,
              validHex64(source.recordSha256),
              validHex64(source.baselineSha256),
              difference.conditions.sessionId == source.sessionId,
              difference.conditions.streamId == source.streamId,
              difference.conditions.from == source.from,
              difference.conditions.until == source.until,
              difference.conditions.increaseDb == increaseDb,
              difference.conditions.comparison == "at_least",
              difference.conditions.sweeps == source.sweeps,
              difference.conditions.boundary == source.boundary,
              difference.conditions.durationSeconds.isFinite,
              difference.conditions.durationSeconds >= 0,
              difference.conditions.betweenSeconds.isFinite,
              difference.conditions.baseline.sweeps == source.baselineSweeps,
              !difference.runs.isEmpty,
              difference.runs.allSatisfy({ $0.sweeps >= 1 && $0.points >= 1 && $0.durationSeconds.isFinite && $0.durationSeconds >= 0 }),
              sumSweeps == source.sweeps,
              difference.registered.increaseDb == increaseDb,
              difference.registered.comparison == "at_least",
              difference.registered.exceedingSamples >= 0,
              difference.registered.samples >= 0,
              difference.registered.runsCompared + difference.registered.runsWithoutBaseline == difference.runs.count,
              (difference.registered.exceedingSamples == 0 ? (difference.peak == nil) : (difference.peak.map { $0.increaseDb.isFinite } == true)),
              difference.notEstablished.count >= 6,
              difference.notEstablished.allSatisfy({ !$0.code.isEmpty && !$0.text.isEmpty }),
              difference.notEstablished.contains(where: { $0.code == "selection" }),
              difference.notEstablished.contains(where: { $0.code == "absence" }),
              difference.notEstablished.contains(where: { $0.code == "probability" }),
              difference.notEstablished.contains(where: { $0.code == "polluted" }),
              difference.notEstablished.contains(where: { $0.code == "stale" }) else {
            throw PlatformError.invalidResponse("Некорректная или несогласованная сводка отличий от эталона")
        }
    }

    public static func == (a: Self, b: Self) -> Bool {
        a.source == b.source && a.increaseDb == b.increaseDb && a.difference == b.difference
    }

    public static func validatedResponse(_ bytes: Data) throws -> Self {
        var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
        struct Response: Decodable, Sendable { let contract: String; let contractVersion: Int; let data: PlatformArchiveBaseline }
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let response = try decoder.decode(Response.self, from: bytes)
        guard response.contract == "openradioinspector-platform", response.contractVersion == 1 else {
            throw PlatformError.invalidResponse("Неизвестный контракт отличий от эталона")
        }
        var result = response.data
        result.exportPayload = try platformRawPayload(bytes)
        return result
    }

    public func exportData() throws -> Data {
        guard let exportPayload else { throw PlatformError.invalidResponse("Отсутствует исходный ответ сервера для экспорта") }
        var bytes = Data("{\"format\":\"openradioinspector-baseline-difference\",\"format_version\":1,\"data\":".utf8)
        bytes.append(exportPayload); bytes.append(contentsOf: "}\n".utf8)
        return bytes
    }
}

extension PlatformClient {
    public func archiveBaseline(
        sessionID: String,
        increaseDb: Double,
        streamID: String? = nil,
        baselineFrom: String? = nil,
        baselineUntil: String? = nil,
        from: String? = nil,
        until: String? = nil
    ) async throws -> PlatformArchiveBaseline {
        struct Body: Encodable, Sendable {
            let streamId: String?
            let baselineFrom: String?
            let baselineUntil: String?
            let from: String?
            let until: String?
            let increaseDb: Double
            enum CodingKeys: String, CodingKey { case streamId, baselineFrom, baselineUntil, from, until, increaseDb }
            func encode(to encoder: Encoder) throws {
                var c = encoder.container(keyedBy: CodingKeys.self)
                if let streamId { try c.encode(streamId, forKey: .streamId) } else { try c.encodeNil(forKey: .streamId) }
                if let baselineFrom { try c.encode(baselineFrom, forKey: .baselineFrom) } else { try c.encodeNil(forKey: .baselineFrom) }
                if let baselineUntil { try c.encode(baselineUntil, forKey: .baselineUntil) } else { try c.encodeNil(forKey: .baselineUntil) }
                if let from { try c.encode(from, forKey: .from) } else { try c.encodeNil(forKey: .from) }
                if let until { try c.encode(until, forKey: .until) } else { try c.encodeNil(forKey: .until) }
                try c.encode(increaseDb, forKey: .increaseDb)
            }
        }
        guard contextScopeID(sessionID) else {
            throw PlatformError.invalidCommand("Нужен корректный ID сеанса")
        }
        if let streamID, (!contextScopeID(streamID) || streamID.unicodeScalars.count > 128) {
            throw PlatformError.invalidCommand("stream_id должен быть непустой строкой до 128 символов или nil")
        }
        guard increaseDb.isFinite, (0.0...120.0).contains(increaseDb) else {
            throw PlatformError.invalidCommand("Прирост должен быть конечным числом от 0 до 120 dB")
        }
        guard baselineUntil != nil || from != nil else {
            throw PlatformError.invalidCommand("Задайте конец эталона или начало наблюдения")
        }
        let normInc = increaseDb == 0.0 ? 0.0 : increaseDb
        let body = Body(streamId: streamID, baselineFrom: baselineFrom, baselineUntil: baselineUntil, from: from, until: until, increaseDb: normInc)
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
        guard try encoder.encode(body).count <= 8192 else { throw PlatformError.invalidCommand("Запрос превышает 8192 байта") }
        try Task.checkCancellation()
        var wireResponse: Data?
        let _: PlatformArchiveBaseline = try await post("/sessions/\(Self.segment(sessionID))/archive-baseline", body: body, expectedStatuses: [200], validateResponse: { bytes in
            var scanner = MaskJSONScanner(bytes: Array(bytes)); try scanner.check()
            wireResponse = bytes
        })
        try Task.checkCancellation()
        guard let wireResponse else { throw PlatformError.invalidResponse("Отсутствует ответ сервера") }
        let result = try PlatformArchiveBaseline.validatedResponse(wireResponse)
        guard PlatformSweepContext.sameID(result.source.sessionId, sessionID),
              streamID == nil || PlatformSweepContext.sameID(result.source.streamId, streamID),
              result.increaseDb == normInc else {
            throw PlatformError.invalidResponse("Сервер вернул другой сеанс, поток или прирост отличий от эталона")
        }
        return result
    }
}
