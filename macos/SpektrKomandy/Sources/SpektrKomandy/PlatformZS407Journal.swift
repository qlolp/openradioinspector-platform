import Foundation

/// A versioned smart event is a separate interpretation of the same measurement.
/// Share the decoder between live sweep settings and the read-only event journal.
public struct PlatformZS407SmartChange: Decodable, Sendable, Identifiable {
    public enum Kind: String, Sendable {
        case new, `repeat`, confirmed, persistent, ended, gone, returned, masked, reception, rule, resolved, changed
    }
    public enum Priority: String, Sendable { case info, review, alarm }
    public let id: String
    public let kind: Kind
    public let priority: Priority
    public let sound: Bool
    public let priorityScan: Bool
    public let hz, startHz, stopHz: Int64
    public let levelDbm, referenceDbm, thresholdDbm: Double
    public let firstPass, hits, visits, mask: Int
    public let source, reason, rule: String
    public let detail: Detail?

    /// A separate follow-up measurement. An unknown or damaged extension must
    /// never mask the original transition or change its severity.
    public struct Detail: Sendable {
        public enum Status: String, Sendable { case peak, ambiguous, notSeen = "not_seen", unavailable }
        public enum Shape: String, Sendable { case compact, band, broad }
        public let status: Status
        public let stepHz: Int64
        public let peakHz, widthHz: Int64?
        public let peakDbm: Double?
        public let shape: Shape?
        public let endedAt: String?

        fileprivate init?(_ raw: PlatformComparisonSetting?, target: Int64) {
            guard case let .object(fields) = raw, fields["version"] == .number(1),
                  fields["step_hz"] == .number(30_000),
                  case let .string(value) = fields["status"], let status = Status(rawValue: value) else { return nil }
            self.status = status
            stepHz = 30_000
            if let stamp = fields["ended_at"] {
                guard case let .string(text) = stamp, (try? PlatformTimestamp(text)) != nil else { return nil }
                endedAt = text
            } else { endedAt = nil }

            if status == .peak {
                guard case let .number(f) = fields["peak_hz"], let hz = Int64(exactly: f),
                      (100_000...6_000_000_000).contains(hz), abs(hz - target) <= 299_995,
                      case let .number(dbm) = fields["peak_dbm"], (-400...200).contains(dbm) else { return nil }
                peakHz = hz
                peakDbm = dbm
            } else {
                guard fields["peak_hz"] == nil, fields["peak_dbm"] == nil else { return nil }
                peakHz = nil
                peakDbm = nil
            }
            if fields["width_hz"] != nil || fields["shape"] != nil {
                guard status == .peak, case let .number(span) = fields["width_hz"],
                      let width = Int64(exactly: span), (60_000..<4_800_000).contains(width),
                      width.isMultiple(of: stepHz), case let .string(label) = fields["shape"],
                      let shape = Shape(rawValue: label) else { return nil }
                widthHz = width
                self.shape = shape
            } else {
                widthHz = nil
                shape = nil
            }
        }
    }

    public init?(raw: PlatformComparisonSetting) {
        guard case let .object(f) = raw else { return nil }
        func number(_ key: String) -> Double? {
            guard case let .number(value) = f[key], value.isFinite else { return nil }
            return value
        }
        func integer(_ key: String) -> Int? { number(key).flatMap { Int(exactly: $0) } }
        guard case let .string(id) = f["id"], (1...256).contains(id.utf8.count),
              case let .string(k) = f["kind"], let kind = Kind(rawValue: k),
              case let .string(p) = f["priority"], let priority = Priority(rawValue: p),
              case let .boolean(sound) = f["sound"],
              let start = integer("start_hz"), let stop = integer("stop_hz"), let hz = integer("hz"),
              start > 0, start <= hz, hz <= stop, stop <= 6_000_000_000,
              let level = number("level_dbm"), let reference = number("reference_dbm"),
              let threshold = number("threshold_dbm"),
              let first = integer("first_pass"), first > 0,
              let visits = integer("visits"), (1...4).contains(visits),
              let mask = integer("mask"), (0..<(1 << visits)).contains(mask),
              let hits = integer("hits"), hits == mask.nonzeroBitCount,
              case let .string(source) = f["source"], case let .string(reason) = f["reason"],
              case let .string(rule) = f["rule"],
              (kind != .rule && kind != .resolved) || !rule.isEmpty else { return nil }
        if let extra = f["priority_scan"] {
            guard case let .boolean(isCheck) = extra else { return nil }
            priorityScan = isCheck
        } else { priorityScan = false }
        self.id = id
        self.kind = kind
        self.priority = priority
        self.sound = sound
        self.hz = Int64(hz)
        self.startHz = Int64(start)
        self.stopHz = Int64(stop)
        self.levelDbm = level
        self.referenceDbm = reference
        self.thresholdDbm = threshold
        self.firstPass = first
        self.visits = visits
        self.hits = hits
        self.mask = mask
        self.source = source
        self.reason = reason
        self.rule = rule
        detail = Detail(f["detail"], target: Int64(hz))
    }

    public init(from decoder: Decoder) throws {
        guard let event = Self(raw: try PlatformComparisonSetting(from: decoder)) else {
            throw DecodingError.dataCorrupted(.init(codingPath: decoder.codingPath,
                                                   debugDescription: "Некорректная запись наблюдения"))
        }
        self = event
    }
}

public struct PlatformZS407JournalPage: Sendable {
    public struct Entry: Identifiable, Sendable {
        public let id: Int64
        public let payload: Payload
        public let smartEvents: [PlatformZS407SmartChange]
        public let priorityEndedAt: String?
        public let priorityWindow: Int?
    }

    public struct Payload: Decodable, Sendable {
        public let streamId, sweepId, endedAt: String
        public let pass, window: Int
        public let events: [Change]
    }

    public struct Change: Decodable, Sendable {
        public enum Kind: String, Decodable, Sendable {
            case new, persistent, gone, ended, returned
        }
        public let kind: Kind
        public let hz, startHz, stopHz: Int64
        public let levelDbm, referenceDbm, thresholdDbm: Double
    }

    public let entries: [Entry]
    /// Inclusive upper sequence for the next, older page. Nil at the start of the archive.
    public let olderThrough: Int64?
}

// /events/history is global. Skip unrelated payloads (including complete spectra)
// and defer malformed guard errors until the selected session and stream are known.
private struct ZS407HistoryRow: Decodable {
    let sequence: Int64
    let sessionId, streamId: String?
    let payload: PlatformZS407JournalPage.Payload?
    let smart: Bool
    let smartEvents: [PlatformZS407SmartChange]?
    let priorityEndedAt: String?
    let priorityWindow: Int?

    private struct SmartPayload: Decodable {
        let streamId, sweepId, endedAt: String
        let pass, window: Int
        let priorityEndedAt: String?
        let priorityWindow: Int?
        let events: [PlatformZS407SmartChange]
    }

    private enum Keys: CodingKey { case sequence, eventType, sessionId, payload, streamId }

    init(from decoder: Decoder) throws {
        let row = try decoder.container(keyedBy: Keys.self)
        sequence = try row.decode(Int64.self, forKey: .sequence)
        let eventType = try row.decode(String.self, forKey: .eventType)
        smart = eventType == "zs407.smart"
        guard eventType == "zs407.guard" || smart else {
            sessionId = nil
            streamId = nil
            payload = nil
            smartEvents = nil
            priorityEndedAt = nil
            priorityWindow = nil
            return
        }
        sessionId = try row.decodeIfPresent(String.self, forKey: .sessionId)
        let fields = try? row.nestedContainer(keyedBy: Keys.self, forKey: .payload)
        streamId = try? fields?.decode(String.self, forKey: .streamId)
        if smart {
            let event = try? row.decode(SmartPayload.self, forKey: .payload)
            smartEvents = event?.events
            priorityEndedAt = event?.priorityEndedAt
            priorityWindow = event?.priorityWindow
            payload = event.map { .init(streamId: $0.streamId, sweepId: $0.sweepId, endedAt: $0.endedAt,
                                        pass: $0.pass, window: $0.window, events: []) }
        } else {
            smartEvents = nil
            priorityEndedAt = nil
            priorityWindow = nil
            payload = try? row.decode(PlatformZS407JournalPage.Payload.self, forKey: .payload)
        }
    }

    func selected(sessionID: String, streamID: String, smartOnly: Bool) throws -> PlatformZS407JournalPage.Entry? {
        guard smart == smartOnly, PlatformExactID.same(sessionId, sessionID) else { return nil }
        if let streamId, !PlatformExactID.same(streamId, streamID) { return nil }
        guard let payload, PlatformExactID.same(payload.streamId, streamID),
              (1...128).contains(payload.sweepId.unicodeScalars.count),
              (try? PlatformTimestamp(payload.endedAt)) != nil, payload.pass > 0, payload.window > 0,
              (1...1024).contains(smartEvents?.count ?? payload.events.count),
              payload.events.count <= 580, smartEvents?.allSatisfy({ $0.firstPass <= payload.pass }) != false,
              payload.events.allSatisfy({
                  0 < $0.startHz && $0.startHz <= $0.hz && $0.hz <= $0.stopHz && $0.stopHz <= 6_000_000_000
              }) else {
            throw PlatformError.invalidResponse("Некорректная запись охраны ZS407 №\(sequence)")
        }
        if smartEvents?.contains(where: \.priorityScan) == true {
            guard let priorityEndedAt, let end = try? PlatformTimestamp(priorityEndedAt),
                  let main = try? PlatformTimestamp(payload.endedAt), end <= main,
                  let priorityWindow, priorityWindow != payload.window, (1...35).contains(priorityWindow) else {
                throw PlatformError.invalidResponse("Некорректная приоритетная проверка №\(sequence)")
            }
        }
        return .init(id: sequence, payload: payload, smartEvents: smartEvents ?? [],
                     priorityEndedAt: priorityEndedAt, priorityWindow: priorityWindow)
    }
}

extension PlatformClient {
    /// Read newest first. Each request runs forward through a fixed range of
    /// global sequences. Only advance the range after validating every subpage.
    public func zs407GuardHistory(sessionID: String, streamID: String,
                                  through: Int64? = nil, smartOnly: Bool = false) async throws -> PlatformZS407JournalPage {
        guard !sessionID.isEmpty, !streamID.isEmpty, (through ?? 0) >= 0 else {
            throw PlatformError.invalidCommand("Выберите сеанс и поток ZS407")
        }
        var upper: Int64
        if let through { upper = through } else { upper = try await eventWatermark() }
        var entries: [PlatformZS407JournalPage.Entry] = []
        var batch: Int64 = 32
        // Bound work even if the session is rare or the archive is very large.
        for _ in 0..<8 where upper > 0 && entries.isEmpty {
            let lower = max(0, upper - 32)
            var cursor = lower
            while cursor < upper {
                try Task.checkCancellation()
                let limit = min(batch, upper - cursor)
                let rows: [ZS407HistoryRow]
                do {
                    rows = try await get("/events/history", query: [
                        .init(name: "after", value: String(cursor)),
                        .init(name: "limit", value: String(limit))
                    ])
                } catch let error as PlatformError where limit > 1 {
                    switch error {
                    case .responseTooLarge, .http(status: 503, code: "archive_query_budget", message: _),
                         .http(status: 503, code: "response_budget", message: _):
                        batch = limit / 2
                        continue
                    default: throw error
                    }
                }
                guard !rows.isEmpty, rows.count <= limit else {
                    throw PlatformError.invalidResponse("Не удалось прочитать страницу журнала после №\(cursor)")
                }
                for row in rows {
                    guard row.sequence == cursor + 1 else {
                        throw PlatformError.invalidResponse("Нарушен порядок журнала после №\(cursor)")
                    }
                    if let entry = try row.selected(sessionID: sessionID, streamID: streamID, smartOnly: smartOnly) {
                        entries.append(entry)
                    }
                    cursor = row.sequence
                }
            }
            upper = lower
        }
        return .init(entries: entries.reversed(), olderThrough: upper > 0 ? upper : nil)
    }
}
