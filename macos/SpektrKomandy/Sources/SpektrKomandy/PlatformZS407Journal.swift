import Foundation

public struct PlatformZS407JournalPage: Sendable {
    public struct Entry: Identifiable, Sendable {
        public let id: Int64
        public let payload: Payload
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

    private enum Keys: CodingKey { case sequence, eventType, sessionId, payload, streamId }

    init(from decoder: Decoder) throws {
        let row = try decoder.container(keyedBy: Keys.self)
        sequence = try row.decode(Int64.self, forKey: .sequence)
        guard try row.decode(String.self, forKey: .eventType) == "zs407.guard" else {
            sessionId = nil
            streamId = nil
            payload = nil
            return
        }
        sessionId = try row.decodeIfPresent(String.self, forKey: .sessionId)
        let fields = try? row.nestedContainer(keyedBy: Keys.self, forKey: .payload)
        streamId = try? fields?.decode(String.self, forKey: .streamId)
        payload = try? row.decode(PlatformZS407JournalPage.Payload.self, forKey: .payload)
    }

    func selected(sessionID: String, streamID: String) throws -> PlatformZS407JournalPage.Entry? {
        guard PlatformExactID.same(sessionId, sessionID) else { return nil }
        if let streamId, !PlatformExactID.same(streamId, streamID) { return nil }
        guard let payload, PlatformExactID.same(payload.streamId, streamID),
              (1...128).contains(payload.sweepId.unicodeScalars.count),
              (try? PlatformTimestamp(payload.endedAt)) != nil, payload.pass > 0, payload.window > 0,
              (1...580).contains(payload.events.count), payload.events.allSatisfy({
                  0 < $0.startHz && $0.startHz <= $0.hz && $0.hz <= $0.stopHz && $0.stopHz <= 6_000_000_000
              }) else {
            throw PlatformError.invalidResponse("Некорректная запись охраны ZS407 №\(sequence)")
        }
        return .init(id: sequence, payload: payload)
    }
}

extension PlatformClient {
    /// Read newest first. Each request runs forward through a fixed range of
    /// global sequences. Only advance the range after validating every subpage.
    public func zs407GuardHistory(sessionID: String, streamID: String,
                                  through: Int64? = nil) async throws -> PlatformZS407JournalPage {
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
                    if let entry = try row.selected(sessionID: sessionID, streamID: streamID) {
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
