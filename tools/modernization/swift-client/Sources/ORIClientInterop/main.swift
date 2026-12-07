import Foundation
import SpektrKomandy

enum Completion: Error { case sentinel }
enum ProofError: Error { case invalid(String) }
struct Proof: Codable, Sendable {
    let sequences: [String]
    let exact_utf8_ids: [[UInt8]]
    let preceding_acks_proven_by_sentinel: Bool
}
actor Recorder {
    var ids: [[UInt8]] = []
    var sequences: [String] = []
    let expectedIDs: [[UInt8]], bits: [String], sentinel: UInt64
    let startedAt: String, endedAt: String, unit: String
    init(ids: [[UInt8]], bits: [String], sentinel: UInt64, interval: [String: String], unit: String) {
        expectedIDs = ids; self.bits = bits; self.sentinel = sentinel
        startedAt = interval["started_at"]!; endedAt = interval["ended_at"]!; self.unit = unit
    }
    func accept(_ event: PlatformMeasurementEvent) throws {
        if event.sequence == sentinel { throw Completion.sentinel }
        guard ids.count < expectedIDs.count, let source = event.committedEvent?.payload.sweep,
              source.id.utf8.map({ $0 }) == expectedIDs[ids.count],
              source.levels.map({ String(format: "%016llx", $0.bitPattern) }) == bits,
              source.frequenciesHz == [100000000, 100000001, 100000002],
              source.interval.startedAt == startedAt, source.interval.endedAt == endedAt,
              source.levelUnit == unit,
              event.displayIssue == nil else { throw ProofError.invalid("Exact source mismatch") }
        ids.append(Array(source.id.utf8)); sequences.append(String(event.sequence))
    }
    func report() -> Proof { Proof(sequences: sequences, exact_utf8_ids: ids, preceding_acks_proven_by_sentinel: true) }
}

struct ContextSourceProof: Codable, Sendable {
    let sequence: String
    let session_id_utf8: [UInt8]
    let stream_id_utf8: [UInt8]
    let source_id_utf8: [UInt8]
    let frequencies: [Int64]
    let bits: [String]
    let interval: [String: String]
    let unit: String
}
struct ContextSwitchProof: Codable, Sendable {
    let applied_sequences: [String]
    let active_selected: ContextSourceProof
    let archive_selected: ContextSourceProof
    let archive_opened_id_utf8: [UInt8]
    let active_session_state: String
    let preceding_acks_proven_by_sentinel: Bool
}
actor ContextRecorder {
    var sequences: [String] = []
    var activeSelected: ContextSourceProof?
    var archiveSelected: ContextSourceProof?
    let activeSessionID: String, activeStreamID: String
    let archiveSessionID: String, archiveStreamID: String
    let sentinel: UInt64
    init(activeSessionID: String, activeStreamID: String, archiveSessionID: String, archiveStreamID: String, sentinel: UInt64) {
        self.activeSessionID = activeSessionID
        self.activeStreamID = activeStreamID
        self.archiveSessionID = archiveSessionID
        self.archiveStreamID = archiveStreamID
        self.sentinel = sentinel
    }
    func accept(_ event: PlatformMeasurementEvent) throws {
        if event.sequence == sentinel { throw Completion.sentinel }
        guard let source = event.committedEvent?.payload.sweep, event.displayIssue == nil else {
            throw ProofError.invalid("Unexpected non-sweep frame during context switch")
        }
        let proof = ContextSourceProof(
            sequence: String(event.sequence),
            session_id_utf8: Array(source.sessionId.utf8),
            stream_id_utf8: Array(source.streamId.utf8),
            source_id_utf8: Array(source.id.utf8),
            frequencies: source.frequenciesHz,
            bits: source.levels.map { String(format: "%016llx", $0.bitPattern) },
            interval: ["started_at": source.interval.startedAt, "ended_at": source.interval.endedAt],
            unit: source.levelUnit
        )
        sequences.append(String(event.sequence))
        if PlatformExactID.same(source.sessionId, activeSessionID) && PlatformExactID.same(source.streamId, activeStreamID) {
            activeSelected = proof
        } else if PlatformExactID.same(source.sessionId, archiveSessionID) && PlatformExactID.same(source.streamId, archiveStreamID) {
            archiveSelected = proof
        }
    }
    func snapshot() throws -> ([String], ContextSourceProof, ContextSourceProof) {
        guard let active = activeSelected, let archived = archiveSelected else {
            throw ProofError.invalid("Context switch did not observe both session sources")
        }
        return (sequences, active, archived)
    }
}

@main struct Interop {
    static func main() async throws {
        if CommandLine.arguments.count >= 3 && CommandLine.arguments[1] == "--context-switch" {
            let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[2]))
            let raw = try JSONSerialization.jsonObject(with: data) as! [String: Any]
            let url = raw["url"] as! String
            let after = UInt64(raw["after"] as! String)!
            let activeSessionID = raw["active_session_id"] as! String
            let activeStreamID = raw["active_stream_id"] as! String
            let archiveSessionID = raw["archive_session_id"] as! String
            let archiveStreamID = raw["archive_stream_id"] as! String
            let sentinel = UInt64(raw["sentinel_sequence"] as! String)!
            let recorder = ContextRecorder(
                activeSessionID: activeSessionID, activeStreamID: activeStreamID,
                archiveSessionID: archiveSessionID, archiveStreamID: archiveStreamID,
                sentinel: sentinel
            )
            let client = try PlatformClient(baseURL: url)
            guard try await client.measurementTransport() == .binaryV1 else {
                throw ProofError.invalid("Production binary negotiation missing")
            }
            do {
                try await client.consumeMeasurements(after: after, using: .binaryV1) {
                    try await recorder.accept($0)
                }
            } catch Completion.sentinel {}
            let (sequences, activeSelected, archiveSelected) = try await recorder.snapshot()
            let archivedSweeps = try await client.listSweeps(sessionID: archiveSessionID, streamID: archiveStreamID)
            let targetArchiveID = String(decoding: archiveSelected.source_id_utf8, as: UTF8.self)
            guard let opened = archivedSweeps.first(where: { PlatformExactID.same($0.id, targetArchiveID) }) else {
                throw ProofError.invalid("Archived original sweep could not be opened by exact UTF-8 ID")
            }
            let activeSession = try await client.getSession(activeSessionID)
            let report = ContextSwitchProof(
                applied_sequences: sequences,
                active_selected: activeSelected,
                archive_selected: archiveSelected,
                archive_opened_id_utf8: Array(opened.id.utf8),
                active_session_state: activeSession.state,
                preceding_acks_proven_by_sentinel: true
            )
            let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
            let output = try encoder.encode(report)
            print(String(decoding: output, as: UTF8.self))
            return
        }
        let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
        let raw = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        let url = raw["url"] as! String
        let after = UInt64(raw["after"] as! String)!
        let sweeps = raw["expected_sweeps"] as! [[String: Any]]
        let recorder = Recorder(ids: sweeps.map { Array(($0["id"] as! String).utf8) },
                                bits: raw["level_bits"] as! [String], sentinel: after + UInt64(sweeps.count) + 1,
                                interval: sweeps[0]["interval"] as! [String: String], unit: sweeps[0]["level_unit"] as! String)
        let client = try PlatformClient(baseURL: url)
        guard try await client.measurementTransport() == .binaryV1 else { throw ProofError.invalid("Production binary negotiation missing") }
        do { try await client.consumeMeasurements(after: after, using: .binaryV1) { try await recorder.accept($0) } }
        catch Completion.sentinel {}
        let report = await recorder.report()
        guard report.sequences.count == sweeps.count else { throw ProofError.invalid("Incomplete committed replay") }
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
        let output = try encoder.encode(report)
        print(String(decoding: output, as: UTF8.self))
    }
}
