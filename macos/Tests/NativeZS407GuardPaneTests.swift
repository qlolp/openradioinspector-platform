import Foundation
import XCTest
import SpektrKomandy
@testable import DvoynoyObzorSession

final class NativeZS407GuardPaneTests: XCTestCase {
    private func scope() throws -> NativeZS407GuardFrame.Scope {
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 88_200_000, stepHz: 100_000)
        return .init(sessionID: "session", streamID: "stream", plan: plan)
    }

    private func source(_ second: Int, kind: String? = nil, session: String = "session", stream: String = "stream",
                        profile: String = PlatformTinySAProfile.zs407.rawValue,
                        thresholds: [Double]? = [-78, -80, -77], eventHz: Int = 88_100_000,
                        grid: [Int] = [88_000_000, 88_100_000, 88_200_000],
                        index: Int = 0, total: Int = 1, start: Int = 88_000_000, stop: Int = 88_200_000,
                        step: Int = 100_000, rbw: Int = 30_000, trainingPass: Int = 1) throws -> PlatformSweep {
        var report: [String: Any] = ["version": 1, "learn": 12, "margin_db": 15,
                                     "completed": thresholds == nil ? (index + 1 == total ? trainingPass : trainingPass - 1) : 12, "armed": thresholds != nil,
                                     "count": kind == nil ? 0 : 1, "events": []]
        if let thresholds { report["thresholds_dbm"] = thresholds }
        if let kind {
            report["events"] = [["kind": kind, "hz": eventHz, "start_hz": 88_000_000, "stop_hz": 88_200_000,
                                  "level_dbm": -59.5, "threshold_dbm": -80, "reference_dbm": -95]] as [[String: Any]]
        }
        let settings: [String: Any] = ["scan_index": index, "scan_total": total, "scan_pass": thresholds == nil ? trainingPass : 13,
                                       "rbw_requested_hz": rbw, "scan_start_hz": start, "scan_stop_hz": stop, "scan_step_hz": step,
                                       "receive_profile": profile, "adapter": "tinysa-serial", "simulated": false, "field_guard": report]
        let stamp = String(format: "2026-12-13T12:00:%02dZ", second)
        let json: [String: Any] = ["id": "s\(second)", "session_id": session, "stream_id": stream,
                                   "interval": ["started_at": stamp, "ended_at": stamp],
                                   "level_unit": "dBm", "frequencies_hz": grid, "settings": settings,
                                   "levels": [Double](repeating: -59.5, count: grid.count)]
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(PlatformSweep.self, from: JSONSerialization.data(withJSONObject: json))
    }

    func testTrainingAndArmedUseOneCommittedWindow() throws {
        let context = try scope()
        let learning = try XCTUnwrap(NativeZS407GuardFrame(source(1, thresholds: nil), scope: context, since: nil))
        XCTAssertFalse(learning.armed)
        XCTAssertEqual(learning.completed, 1)
        XCTAssertTrue(learning.thresholds.isEmpty)
        let armed = try XCTUnwrap(NativeZS407GuardFrame(source(2, kind: "new"), scope: context, since: nil))
        XCTAssertTrue(armed.armed)
        XCTAssertEqual(armed.thresholds, [-78, -80, -77])
        XCTAssertEqual(armed.events.first?.hz, 88_100_000)
        XCTAssertEqual(armed.events.first?.level, -59.5)
        XCTAssertEqual(armed.events.first?.kind, .new)
    }

    func testAnotherSourceOrInvalidThresholdNeverSuppliesAChart() throws {
        let context = try scope()
        let invalid = try [
            source(1, session: "different"), source(2, stream: "other"),
            source(3, profile: PlatformTinySAProfile.zs405.rawValue),
            source(4, thresholds: [-90]), source(5, kind: "new", eventHz: 88_100_001),
            source(6, grid: [88_000_000, 88_099_999, 88_200_000]),
            source(7, index: 1), source(8, total: 2), source(9, kind: "unknown"),
            source(10, kind: "new", thresholds: nil), source(11, rbw: 850_000),
            source(12, step: 99_999), source(13, start: 88_000_001), source(14, stop: 88_200_001)
        ]
        for sweep in invalid {
            XCTAssertNil(NativeZS407GuardFrame(sweep, scope: context, since: nil), sweep.id)
        }
        XCTAssertNil(try NativeZS407GuardFrame(source(5), scope: context, since: .distantFuture))
    }

    func testBalancedWindowBoundaryHasNoDuplicatedPoint() throws {
        let survey = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 117_000_000, stepHz: 100_000)
        let context = NativeZS407GuardFrame.Scope(sessionID: "session", streamID: "stream", plan: survey)
        let grid = (146...290).map { 88_000_000 + $0 * 100_000 }
        let last = try source(5, thresholds: nil, grid: grid, index: 1, total: 2, stop: 117_000_000)
        let frame = try XCTUnwrap(NativeZS407GuardFrame(last, scope: context, since: nil))
        XCTAssertEqual(frame.index, 1)
        XCTAssertEqual(frame.sweep.frequenciesHz.first, 102_600_000)
        XCTAssertEqual(frame.sweep.frequenciesHz.last, 117_000_000)
    }

    func testNoReplayedOrRepeatedAlarmsAndNoSoundForStateChanges() throws {
        let context = try scope()
        var feed = NativeZS407GuardFeed()
        let now = try XCTUnwrap(NativeSpectrumTimeline.date("2026-12-13T12:00:32Z"))
        func accept(_ values: [PlatformSweep], live: Bool = true) -> NativeZS407Change.Kind? {
            feed.update(values, scope: context, since: nil, live: live, now: now)?.kind
        }
        let previous = try source(23, kind: "new")
        let next = try source(24, kind: "gone")
        XCTAssertNil(accept([previous]))
        XCTAssertEqual(accept([previous, next]), .gone)
        XCTAssertNil(accept([next]))
        XCTAssertNil(accept([previous, next]))
        XCTAssertEqual(feed.rows.count, 2)
        XCTAssertNil(try accept([source(25, kind: "persistent"), source(26, kind: "returned"),
                                 source(27, kind: "ended")]))
        XCTAssertNil(try accept([source(28, kind: "new")], live: false))
        XCTAssertEqual(try accept([source(29, kind: "new")]), .new)
        XCTAssertNil(try accept([source(31, kind: "new", stream: "other")]))
        XCTAssertEqual(feed.rows.count, 7)
        XCTAssertEqual(feed.frame?.sweep.id, "s29")
    }

    func testFullRangeGridAndRequestedBandwidth() throws {
        let step = PlatformZS407Survey.fullRangeStepHz
        let plan = try PlatformZS407Survey(startHz: 100_000, stopHz: 6_000_000_000,
                                           stepHz: step, rbwHz: 850_000, ultra: true)
        XCTAssertEqual(FrequencyText.formatKHzRussian(fromHertz: Int64(step)), "599,99")
        let context = NativeZS407GuardFrame.Scope(sessionID: "session", streamID: "stream", plan: plan)
        let grid = (0..<286).map { 100_000 + $0 * step }
        let sweep = try source(1, thresholds: nil, grid: grid, total: plan.windows,
                               start: plan.startHz, stop: plan.stopHz, step: step, rbw: plan.rbwHz)
        let frame = try XCTUnwrap(NativeZS407GuardFrame(sweep, scope: context, since: nil))
        XCTAssertEqual(frame.windows, 35)
        XCTAssertEqual(frame.completed, 0)
    }

    @MainActor
    func testSingleAlertObserverAcrossTabReadsAndConnectionChanges() async throws {
        let plan = try scope().plan
        let display = NativeZS407GuardDisplay()
        func run(_ connection: Int) -> NativeZS407GuardRun {
            .init(server: "core", session: "session", stream: "stream", connection: connection,
                  startedAt: "2026-12-13T12:00:00Z", plan: plan)
        }
        let start = try XCTUnwrap(NativeSpectrumTimeline.date("2026-12-13T12:00:25Z"))
        let next = start.addingTimeInterval(2)
        let history = try source(23, kind: "new")
        let current = try source(26, kind: "gone")
        let latest = [history, current]
        XCTAssertFalse(display.update(run: run(1), sweeps: [], live: true, now: start))
        XCTAssertFalse(display.update(run: run(1), sweeps: [history], live: true, now: start))
        XCTAssertNil(display.banner)
        XCTAssertTrue(display.update(run: run(1), sweeps: latest, live: true, now: next))
        XCTAssertEqual(display.banner?.kind, .gone)
        XCTAssertEqual(display.feed.rows.count, 2)
        XCTAssertFalse(display.update(run: run(1), sweeps: latest, live: true, now: next))
        XCTAssertFalse(display.update(run: run(2), sweeps: latest, live: true, now: next))
        XCTAssertNil(display.banner)
        XCTAssertFalse(display.update(run: run(2), sweeps: [try source(28, kind: "new")], live: false, now: next))
        XCTAssertFalse(display.update(run: nil, sweeps: latest, live: true, now: next))
        XCTAssertNil(display.feed.frame)
        XCTAssertTrue(display.feed.rows.isEmpty)
    }

    @MainActor
    func testGuidedLearningCoversAllWindowsOfAllPasses() async throws {
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 117_000_000, stepHz: 100_000)
        let context = NativeZS407GuardFrame.Scope(sessionID: "session", streamID: "stream", plan: plan)
        let worker = try guidedWorker()
        let now = try XCTUnwrap(NativeSpectrumTimeline.date("2026-12-13T12:00:32Z"))
        for (pass, index, expected) in [(1, 0, 1), (1, 1, 2), (2, 0, 3), (12, 0, 23)] {
            let grid = (index == 0 ? 0...145 : 146...290).map { 88_000_000 + $0 * 100_000 }
            let sweep = try source(30, thresholds: nil, grid: grid, index: index, total: 2,
                                   stop: 117_000_000, trainingPass: pass)
            let frame = try XCTUnwrap(NativeZS407GuardFrame(sweep, scope: context, since: nil))
            let phase = NativeZS407GuidedStatus(worker: worker, verified: true, frame: frame,
                                               latest: sweep.exactID, stale: false, learn: plan.learn, now: now)
            XCTAssertEqual(phase, .learning(pass: pass, progress: Double(expected) / 24))
        }
    }

    @MainActor
    func testGuidedMonitoringRequiresLiveFreshCurrentRun() async throws {
        let frame = try XCTUnwrap(NativeZS407GuardFrame(source(30), scope: scope(), since: nil))
        let now = frame.time.addingTimeInterval(2)
        let worker = try guidedWorker()
        func phase(_ selected: PlatformWorker?, verified: Bool = true, stale: Bool = false,
                   latest: Bool = true, elapsed: Double = 0) -> NativeZS407GuidedStatus {
            NativeZS407GuidedStatus(worker: selected, verified: verified, frame: frame,
                                    latest: latest ? frame.sweep.exactID : nil, stale: stale,
                                    learn: 12, now: now.addingTimeInterval(elapsed))
        }
        XCTAssertEqual(phase(worker), .armed)
        XCTAssertEqual(phase(nil), .unconfirmed)
        XCTAssertEqual(phase(worker, verified: false), .unconfirmed)
        XCTAssertEqual(phase(worker, stale: true), .delayed)
        XCTAssertEqual(phase(worker, latest: false), .delayed)
        XCTAssertEqual(phase(worker, elapsed: 100), .delayed)
        XCTAssertEqual(phase(try guidedWorker(start: 31)), .delayed)
        XCTAssertEqual(phase(try guidedWorker(stopping: true)), .stopping)
        XCTAssertEqual(phase(try guidedWorker(alive: false)), .stopped)
        XCTAssertEqual(phase(try guidedWorker(state: "error", alive: false)), .failed)
        XCTAssertEqual(NativeZS407GuidedStatus(worker: worker, verified: true, frame: nil, latest: nil,
                                               stale: true, learn: 12, now: now), .waiting)
    }

    private func guidedWorker(state: String = "running", alive: Bool = true, stopping: Bool = false,
                              start: Int = 10) throws -> PlatformWorker {
        let json: [String: Any] = ["stream_id": "stream", "state": state, "alive": alive, "stopping": stopping,
                                   "started_at": "2026-12-13T12:00:\(start)Z"]
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(PlatformWorker.self, from: JSONSerialization.data(withJSONObject: json))
    }

    func testHistoryAccessibleButStaleFramesDoNotAlert() throws {
        let context = try scope()
        var feed = NativeZS407GuardFeed()
        let now = try XCTUnwrap(NativeSpectrumTimeline.date("2026-12-13T12:00:32Z"))
        _ = feed.update([], scope: context, since: nil, live: false, now: now)
        let history = try (0...12).map { try source($0, kind: "new") }
        XCTAssertNil(feed.update(history, scope: context, since: nil, live: true, now: now))
        XCTAssertEqual(feed.rows.count, 13)
    }
}
