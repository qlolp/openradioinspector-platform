import Foundation
import XCTest
import SpektrKomandy
@testable import DvoynoyObzorSession

final class NativeRFExplorerReceptionTests: XCTestCase {
    private let start = "2026-11-01T00:00:00.000001Z"
    private let first = "2026-11-01T00:00:02.010203Z"
    private let last = "2026-11-01T00:00:06.070809Z"

    private func receipt(state: String = "running", alive: Bool = true, count: Int = 0,
                         fields: [String: Any] = [:], current: Bool = true, stale: Bool = false,
                         age: Double = 2, opening: Bool = false, error: String? = nil) throws -> NativeRFExplorerReception {
        let values: [String: Any] = ["stream_id": "rf", "state": state, "alive": alive, "measurements": count, "started_at": start]
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let worker = try decoder.decode(PlatformWorker.self, from: JSONSerialization.data(withJSONObject: values.merging(fields) { _, new in new }))
        let instant = try PlatformTimestamp(last)
        let now = Date(timeIntervalSince1970: Double(instant.utcMicroseconds) / 1_000_000 + age)
        return NativeRFExplorerReception(worker: worker, current: current, opening: opening,
            startError: error, displayStale: stale, now: now, freshness: 90)
    }

    func testPortReadbackAndWaitingDoNotClaimRecording() throws {
        XCTAssertEqual(try receipt(state: "connecting", fields: ["current": ["closed": false]]).phase, .portOpen)
        let readback = ["closed": false, "profile_verified": true, "settings_readback": true]
        XCTAssertEqual(try receipt(state: "ready", fields: ["current": readback]).phase, .responded)
        let waiting = try receipt(fields: ["current": readback])
        XCTAssertEqual(waiting.phase, .waiting)
        XCTAssertTrue(waiting.receivedReply)
        XCTAssertNil(waiting.firstUTC)
        XCTAssertNil(waiting.lastUTC)
        XCTAssertNil(try receipt(count: 0, fields: ["first_measurement_at": first, "last_measurement_at": last]).firstUTC)
        XCTAssertEqual(try receipt(state: "disconnected", alive: false, opening: true).phase, .opening)
        let row: MonitoringValue = .object(["stream_id": .string("rf"), "state": .string("running"), "alive": .boolean(true),
            "measurements": .integer(0), "current": .object(["closed": .boolean(false),
            "profile_verified": .boolean(true), "settings_readback": .boolean(true)])])
        let worker = try XCTUnwrap(NativeRFExplorerReception.preflightWorker(row))
        XCTAssertEqual(worker.current?.settingsReadback, true)
        XCTAssertEqual(worker.measurements, 0)
    }

    func testPersistedFirstIsExactAndLegacyCountNeverInventsTheFirst() throws {
        let confirmed = try receipt(count: 5, fields: ["first_measurement_at": first, "last_measurement_at": last])
        XCTAssertEqual(confirmed.phase, .recording)
        XCTAssertEqual(confirmed.firstUTC, first)
        XCTAssertEqual(confirmed.lastUTC, last)
        XCTAssertEqual(try XCTUnwrap(confirmed.lastAge), 2, accuracy: 0.01)
        XCTAssertNil(try receipt(count: 5, fields: ["last_measurement_at": last]).firstUTC)
        XCTAssertEqual(try receipt(count: 1, fields: ["last_measurement_at": last]).firstUTC, last)
    }

    func testStaleDisconnectedClosedAndFailedWorkersCannotAdvertiseRecording() throws {
        let stamp: [String: Any] = ["last_measurement_at": last, "last_error": "USB read error"]
        XCTAssertEqual(try receipt(count: 1, fields: stamp, age: 91).phase, .stale)
        XCTAssertEqual(try receipt(count: 1, fields: stamp, age: -3).phase, .stale)
        XCTAssertEqual(try receipt(count: 1, fields: stamp, stale: true).phase, .stale)
        XCTAssertEqual(try receipt(count: 1, fields: stamp, current: false).phase, .unconfirmed)
        XCTAssertEqual(try receipt(state: "disconnected", alive: false, count: 1, fields: stamp).phase, .stopped)
        XCTAssertNil(try receipt(count: 1, fields: stamp).detail)
        let failure = try receipt(state: "error", alive: false, count: 1, fields: stamp)
        XCTAssertEqual(failure.phase, .failed)
        XCTAssertEqual(failure.detail, "USB read error")
        XCTAssertNotNil(failure.recovery)
        XCTAssertEqual(try receipt(count: 1, fields: ["last_measurement_at": last, "current": ["closed": true]]).phase, .failed)
        XCTAssertEqual(try receipt(count: 1, fields: ["last_measurement_at": last, "consecutive_errors": 1]).phase, .failed)
    }

    func testPreviewsUsePhysicalWindowsOrSequentialPointsAndMeasuredCadence() throws {
        let plan = try JSONDecoder().decode(MonitoringValue.self, from: Data(#"""
            {"primary_source_kind":"rf_explorer","profile":{"analyzer":{"port":"USB1","settings":{
            "adapter":"rf-explorer-3g-serial","survey_step_hz":10000,"start_hz":100000000,"stop_hz":400000000}},
            "receiver":{"settings":{"fast_scan":{"start_hz":100000000,"stop_hz":100200000,"step_hz":10000}}}}}
            """#.utf8))
        let rf = NativeDutyPassPreview(source: .rfExplorer, project: plan)
        let receiver = NativeDutyPassPreview(source: .ardv1, project: plan)
        var draft = NativeRFExplorerDraft()
        draft.port = "USB1"
        draft.applySurveyRange(100_000_000...400_000_000)
        XCTAssertTrue(draft.matchesSingleSourceProject(plan))
        draft.applySurveyRange(80_000_000...120_000_000)
        XCTAssertFalse(draft.matchesSingleSourceProject(plan))
        XCTAssertEqual(rf.count, 268)
        XCTAssertEqual(receiver.count, 21)
        XCTAssertNil(rf.seconds(performance: .null))
        let data: MonitoringValue = .object(["mean_observed_cycle_seconds": .number(0.5), "mean_sweep_seconds": .number(0.25),
                                             "mean_observation_seconds": .number(0.375)])
        XCTAssertEqual(rf.seconds(performance: data), 133.75)
        XCTAssertEqual(receiver.seconds(performance: data), 10.375)
    }

    func testLocalArchiveFolderRequiresMatchingSupervisorAndVolumeMarkers() throws {
        let base = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        defer { try? FileManager.default.removeItem(at: base) }
        let node = base.appendingPathComponent("node"), volume = base.appendingPathComponent("volume")
        for folder in [node, volume] {
            try FileManager.default.createDirectory(at: folder.appendingPathComponent(".ori-runtime"), withIntermediateDirectories: true)
        }
        let identity = String(repeating: "a", count: 64)
        let selected = node.appendingPathComponent(".ori-runtime/archive-location.json")
        let owner = volume.appendingPathComponent(".ori-runtime/archive-owner.json")
        let report: MonitoringValue = .object(["storage_id": .string("node-archive"), "relocation": .string("local-supervisor"),
            "database": .string("sessions.sqlite3"), "label": .string("Выбранная папка архива узла")])
        XCTAssertNil(NativeLocalArchiveSelection.directory(node: node, location: report))
        try JSONSerialization.data(withJSONObject: ["version": 1, "id": identity, "directory": volume.path]).write(to: selected)
        try JSONSerialization.data(withJSONObject: ["version": 1, "id": String(repeating: "b", count: 64)]).write(to: owner)
        XCTAssertNil(NativeLocalArchiveSelection.directory(node: node, location: report))
        try JSONSerialization.data(withJSONObject: ["version": 1, "id": identity]).write(to: owner)
        XCTAssertEqual(NativeLocalArchiveSelection.directory(node: node, location: report), volume.path)
    }
}
