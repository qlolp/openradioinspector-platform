import Foundation
import func ORIContracts.encodePathSegment

public struct PlatformDutyEvidence: Decodable, Sendable {
    public enum Classification: String, Decodable, Sendable {
        case insufficientEvidence = "insufficient_evidence"
        case observed, candidate
        case corroboratedCandidate = "corroborated_candidate"
    }

    public let schemaVersion: Int
    public let sessionId: String
    public let plan: String?
    public let asOf: String
    public let frequencyHz: Int64?
    public let classification: Classification
    public let alert: Bool
    public let sources: [PlatformDutyEvidenceSource]
    public let analysisState: String?
    public let evidenceSource: String?
    public let acquisitionTiming: AcquisitionTiming?

    public struct AcquisitionTiming: Decodable, Sendable {
        public let gapUs: Int64
        public let midpointSpreadUs: Int64
    }

    public enum AnalysisDeferral: String, Sendable {
        case acquisitionPressure = "deferred_acquisition_pressure"
        case analysisBusy = "deferred_analysis_busy"
    }

    public var analysisDeferral: AnalysisDeferral? { analysisState.flatMap(AnalysisDeferral.init(rawValue:)) }
    public var analysisDeferredForAcquisition: Bool { analysisDeferral == .acquisitionPressure }
}

public struct PlatformDutyEvidenceSource: Decodable, Identifiable, Sendable {
    public enum SourceKind: String, Decodable, Sendable { case sweep, observation }
    public enum Coverage: String, Decodable, Sendable { case measured, unmeasured, missing }
    public enum Quality: String, Decodable, Sendable {
        case measured, candidate, stale, unmeasured, missing, unqualified
        case insufficientBaseline = "insufficient_baseline"
        case unverifiedReadback = "unverified_readback"
    }

    public var id: PlatformExactID { PlatformExactID(streamId) }
    public let streamId: String
    public let device: String
    public let role: String
    public let levelUnit: String
    public let sourceKind: SourceKind
    public let sourceId: String?
    public let sourceHref: String?
    public let interval: PlatformInterval?
    public let frequencyHz: Int64?
    public let level: Double?
    public let stepHz: Int64?
    public let rbwHz: Int64?
    public let binIndex: Int?
    public let baselineP95Dbm: Double?
    public let madDb: Double?
    public let excessDb: Double?
    public let thresholdDb: Double?
    public let regionKind: String?
    public let detectorVersion: String?
    public let baselineSourceIds: [String]?
    public let windowSourceIds: [String]?
    public let settingsSource: String?
    public let settingsReadback: Bool?
    public let rbwAppliedState: String?
    public let ageSeconds: Double?
    public let coverage: Coverage
    public let quality: Quality
    public let candidate: Bool
    public let smallerIsStronger: Bool
    public let simulated: Bool?
    public let physicalProfile: PhysicalProfile?

    public struct PhysicalProfile: Decodable, Sendable {
        public let profile: String?
        public let firmware: String?
        public let input: String?
        public let detector: String?
        public let mode: String?
    }

    fileprivate func route(sessionID: String) -> String? {
        guard let sourceId, !sourceId.isEmpty, !streamId.isEmpty else { return nil }
        let session = encodePathSegment(sessionID)
        let stream = encodePathSegment(streamId)
        let source = encodePathSegment(sourceId)
        return "/sessions/\(session)/streams/\(stream)/duty-source/\(sourceKind.rawValue)/\(source)"
    }
}

extension PlatformClient {
    public func dutyEvidence(sessionID: String, at: String? = nil, frequencyHz: Int64? = nil) async throws -> PlatformDutyEvidence {
        guard !sessionID.isEmpty, frequencyHz.map({ (1...20_000_000_000).contains($0) }) ?? true else {
            throw PlatformError.invalidCommand("Укажите сеанс и целую частоту от 1 Гц до 20 ГГц")
        }
        let cursor = try at.map(PlatformTimestamp.init)
        var query: [URLQueryItem] = []
        if let cursor { query.append(URLQueryItem(name: "at", value: cursor.canonicalUTC)) }
        if let frequencyHz { query.append(URLQueryItem(name: "frequency_hz", value: String(frequencyHz))) }
        let reply: PlatformDutyEvidence = try await get("/sessions/\(encodePathSegment(sessionID))/duty-evidence", query: query)
        let asOf = try PlatformTimestamp(reply.asOf)
        guard reply.schemaVersion == 1, !reply.alert, PlatformExactID.same(reply.sessionId, sessionID),
              cursor == nil || cursor == asOf, frequencyHz == nil || reply.frequencyHz == frequencyHz,
              reply.sources.count <= 3, Set(reply.sources.map(\.id)).count == reply.sources.count else {
            throw PlatformError.invalidResponse("Доказательства относятся к другой выборке")
        }
        for source in reply.sources {
            if let route = source.route(sessionID: sessionID), let interval = source.interval {
                let start = try PlatformTimestamp(interval.startedAt)
                let end = try PlatformTimestamp(interval.endedAt)
                guard source.sourceHref == "/api/v1" + route, start <= end, end <= asOf else {
                    throw PlatformError.invalidResponse("Нарушена привязка исходника к сеансу и времени")
                }
            } else if source.sourceId != nil || source.sourceHref != nil || source.interval != nil {
                throw PlatformError.invalidResponse("Неполная ссылка на исходник измерения")
            }
        }
        return reply
    }

    public func dutyOriginal(sessionID: String, source: PlatformDutyEvidenceSource) async throws -> MonitoringValue {
        guard let id = source.sourceId, let route = source.route(sessionID: sessionID),
              let interval = source.interval, source.sourceHref == "/api/v1" + route else {
            throw PlatformError.invalidCommand("Исходник для выбранного источника недоступен")
        }
        let raw: MonitoringValue = try await get(route)
        guard PlatformExactID.same(raw["id"].text, id), PlatformExactID.same(raw["session_id"].text, sessionID),
              PlatformExactID.same(raw["stream_id"].text, source.streamId), raw["level_unit"].text == source.levelUnit,
              try PlatformTimestamp(raw["interval"]["started_at"].text) == PlatformTimestamp(interval.startedAt),
              try PlatformTimestamp(raw["interval"]["ended_at"].text) == PlatformTimestamp(interval.endedAt) else {
            throw PlatformError.invalidResponse("Узел вернул другой исходник или изменил исходные единицы")
        }
        return raw
    }
}
