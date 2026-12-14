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
                        step: Int = 100_000, rbw: Int = 30_000, trainingPass: Int = 1,
                        smart: [String: Any]? = nil, learn: Int = 12,
                        priorityScan: [String: Any]? = nil) throws -> PlatformSweep {
        let required = smart?["required"] as? Int ?? learn
        var report: [String: Any] = ["version": 1, "learn": learn, "margin_db": 15,
                                     "completed": thresholds == nil ? (index + 1 == total ? trainingPass : trainingPass - 1) : required, "armed": thresholds != nil,
                                     "count": kind == nil ? 0 : 1, "events": []]
        if let thresholds { report["thresholds_dbm"] = thresholds }
        if let kind {
            report["events"] = [["kind": kind, "hz": eventHz, "start_hz": 88_000_000, "stop_hz": 88_200_000,
                                  "level_dbm": -59.5, "threshold_dbm": -80, "reference_dbm": -95]] as [[String: Any]]
        }
        var settings: [String: Any] = ["scan_index": index, "scan_total": total, "scan_pass": thresholds == nil ? trainingPass : required + 1,
                                       "rbw_requested_hz": rbw, "scan_start_hz": start, "scan_stop_hz": stop, "scan_step_hz": step,
                                       "receive_profile": profile, "adapter": "tinysa-serial", "simulated": false, "field_guard": report]
        settings["smart_guard"] = smart
        settings["priority_scan"] = priorityScan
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

    private func smartEvent(_ kind: String = "new", id: String = "peak", level: Double = -59.5,
                            mask: Int = 1) -> [String: Any] {
        let alarm = kind == "rule"
        return ["id": id, "kind": kind, "hz": 88_100_000, "start_hz": 88_100_000,
                "stop_hz": 88_100_000, "reference_dbm": -95, "threshold_dbm": -80,
                "level_dbm": level, "mask": mask, "visits": 4, "hits": mask.nonzeroBitCount,
                "priority": alarm ? "alarm" : (kind == "new" || kind == "ended" ? "info" : "review"),
                "sound": alarm || kind == "confirmed" || kind == "persistent", "first_pass": 1,
                "source": "Возможно FM", "reason": "Совпала полоса", "rule": alarm ? "Тишина" : ""]
    }

    private func smartReport(_ events: [[String: Any]], reuse: Bool = false, phase: String = "armed",
                             completed: Int = 12, required: Int = 12) -> [String: Any] {
        ["version": 1, "site": "Студия", "phase": phase, "completed": completed, "required": required,
         "reuse": reuse, "reference_dbm": [-90, -95, -92], "events": events,
         "unstable": phase == "partial" ? 1 : 0, "window_unstable": phase == "partial"]
    }

    func testFrozenPeakSummaryDoesNotDuplicateOrConfirmAnUnstableRegion() throws {
        var feed = NativeZS407GuardFeed()
        let context = try scope()
        let now = try XCTUnwrap(NativeSpectrumTimeline.date("2026-12-13T12:00:32Z"))
        func update(_ second: Int, hits: Int, phase: String = "armed") throws {
            var report = smartReport([], phase: phase)
            report["reference_peaks"] = [["index": 1, "hits": hits]]
            let sweep = try source(second, smart: report)
            _ = feed.update([sweep], scope: context, since: nil, live: true, now: now)
        }
        try update(10, hits: 11)
        try update(11, hits: 11)
        XCTAssertEqual(feed.referenceWindows.count, 1)
        XCTAssertEqual(feed.referenceWindows[0]?.peaks.first?.id, 88_100_000)
        XCTAssertEqual(feed.referenceWindows[0]?.peaks.first?.level, -95)
        try update(12, hits: 11, phase: "partial")
        XCTAssertEqual(feed.referenceWindows[0]?.peaks.count, 0)
        try update(13, hits: 7)
        XCTAssertNil(feed.referenceWindows[0])
        XCTAssertEqual(feed.frame?.pass, 13)
    }

    @MainActor
    func testSmartEscalationAndReviewAreScopedAndDoNotUnmuteRawHits() async throws {
        let plan = try scope().plan
        let monitor = PlatformZS407Monitor(site: "Студия", reference: UUID().uuidString, reuse: false, rules: [])
        let run = NativeZS407GuardRun(server: "node", session: "session", stream: "stream", connection: 1,
            startedAt: "2026-12-13T12:00:00Z", plan: plan, monitor: monitor)
        let display = NativeZS407GuardDisplay()
        let now = try XCTUnwrap(NativeSpectrumTimeline.date("2026-12-13T12:00:15Z"))
        XCTAssertFalse(display.update(run: run, sweeps: [], live: true, now: now))
        func incoming(_ second: Int, _ events: [[String: Any]]) throws -> Bool {
            let sweep = try source(second, kind: "new", smart: smartReport(events))
            return display.update(run: run, sweeps: [sweep], live: true, now: now.addingTimeInterval(Double(second - 15)))
        }
        XCTAssertFalse(try incoming(16, [smartEvent()]))
        XCTAssertFalse(try incoming(17, [smartEvent("repeat", mask: 5)]))
        let first = try XCTUnwrap(display.feed.episodes.first?.alert)
        display.acknowledge(first)
        XCTAssertNil(display.feed.episodes.first)
        XCTAssertTrue(try incoming(18, [smartEvent("confirmed", mask: 11), smartEvent("rule", id: "rule-A")]))
        XCTAssertEqual(display.feed.episodes.rows.count, 2)
        XCTAssertEqual(display.feed.episodes.pending, 2)
        XCTAssertEqual(display.feed.audible?.event.kind, .rule)
        display.acknowledge(first)
        XCTAssertEqual(display.feed.episodes.pending, 2)
        XCTAssertFalse(try incoming(19, [smartEvent("persistent", mask: 7)]))
        XCTAssertEqual(display.feed.episodes.first?.alert.event.kind, .rule)
        display.acknowledge(try XCTUnwrap(display.feed.episodes.first?.alert))
        XCTAssertFalse(try incoming(20, [smartEvent("ended", mask: 8)]))
        XCTAssertEqual(display.feed.episodes.first?.alert.event.kind, .ended)
        XCTAssertEqual(display.feed.episodes.first?.peak.event.kind, .confirmed)
        let row = try XCTUnwrap(display.feed.episodes.first)
        XCTAssertEqual(row.presented.event.kind, .confirmed)
        display.acknowledge(row.alert)
        XCTAssertEqual(display.feed.episodes.rows.first(where: { $0.id == row.id })?.presented.event.kind, .ended)
        XCTAssertNil(display.banner)
        XCTAssertEqual(display.feed.rows.count, 5)
        XCTAssertFalse(display.update(run: nil, sweeps: [], live: false, now: now))
        XCTAssertTrue(display.feed.episodes.rows.isEmpty)
    }

    @MainActor
    func testSmartReadinessUsesThreeVisitCheckAndNeverArmsAnUnstableWindow() async throws {
        let context = try scope()
        let status = smartReport([], reuse: true, phase: "checking", completed: 2, required: 3)
        let checking = try XCTUnwrap(NativeZS407GuardFrame(source(18, thresholds: nil, trainingPass: 2, smart: status),
                                                          scope: context, since: nil))
        let worker = try guidedWorker()
        func phase(_ frame: NativeZS407GuardFrame) -> NativeZS407GuidedStatus {
            .init(worker: worker, verified: true, frame: frame, latest: frame.sweep.exactID,
                  stale: false, learn: 12, now: frame.time)
        }
        XCTAssertEqual(phase(checking), .learning(pass: 2, progress: 2.0 / 3))
        let partial = smartReport([], reuse: true, phase: "partial", completed: 3, required: 3)
        let frame = try XCTUnwrap(NativeZS407GuardFrame(source(19, smart: partial), scope: context, since: nil))
        XCTAssertEqual(phase(frame), .partial(1))
        XCTAssertEqual(frame.smart?.windowUnstable, true)
        XCTAssertEqual(frame.smart?.reference, [-90, -95, -92])
    }

    func testSmartExtendedLearningAndRuleBeforeTrainingCompletes() throws {
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 88_200_000, stepHz: 100_000, learn: 170)
        let context = NativeZS407GuardFrame.Scope(sessionID: "session", streamID: "stream", plan: plan)
        var report = smartReport([smartEvent("rule")], phase: "learning", completed: 1, required: 170)
        report["reference_dbm"] = [Double]()
        let raw = try source(17, thresholds: nil, smart: report, learn: 170)
        let frame = try XCTUnwrap(NativeZS407GuardFrame(raw, scope: context, since: nil))
        XCTAssertFalse(frame.armed)
        XCTAssertEqual(frame.required, 170)
        XCTAssertEqual(frame.smart?.events.first?.rule, "Тишина")
    }

    func testMalformedSmartEventCannotFallBackToLegacyAlarm() throws {
        let context = try scope()
        let malformed = [smartReport([smartEvent(level: -21)]), smartReport([smartEvent(mask: 55)]),
                         smartReport([], phase: "checking"), smartReport([], completed: 11)]
        for report in malformed {
            let raw = try source(22, kind: "new", smart: report)
            XCTAssertNil(NativeZS407GuardFrame(raw, scope: context, since: nil))
        }
    }

    @MainActor
    func testOnlyExplicitWizardStartCanPlayFirstSmartSnapshot() async throws {
        let plan = try scope().plan
        let start = "2026-12-13T12:00:20Z"
        let now = try XCTUnwrap(NativeSpectrumTimeline.date(start)).addingTimeInterval(2)
        let monitor = PlatformZS407Monitor(site: "Студия", reference: UUID().uuidString, reuse: false, rules: [])
        func run(_ connection: Int) -> NativeZS407GuardRun {
            .init(server: "node", session: "session", stream: "stream", connection: connection,
                  startedAt: start, plan: plan, monitor: monitor)
        }
        let report = smartReport([smartEvent("rule")], phase: "learning", completed: 1)
        let sweep = try source(21, thresholds: nil, smart: report)
        let display = NativeZS407GuardDisplay()
        XCTAssertTrue(display.update(run: run(1), sweeps: [sweep], live: true, now: now, wizardStartedAt: start))
        XCTAssertEqual(display.smartBanner?.event.kind, .rule)
        XCTAssertFalse(display.update(run: run(2), sweeps: [sweep], live: true, now: now, wizardStartedAt: start))
        XCTAssertNil(display.smartBanner)
        let other = NativeZS407GuardDisplay()
        XCTAssertFalse(other.update(run: run(3), sweeps: [sweep], live: true, now: now))
        XCTAssertNil(other.smartBanner)
        let late = NativeZS407GuardDisplay()
        XCTAssertFalse(late.update(run: run(4), sweeps: [sweep], live: true,
                                   now: now.addingTimeInterval(15), wizardStartedAt: start))
    }

    func testDetailLabelsAndIndependentMeasurement() throws {
        func read(_ detail: [String: Any]) throws -> PlatformZS407SmartChange {
            var fields = smartEvent()
            fields["detail"] = detail
            let raw = try JSONDecoder().decode(PlatformComparisonSetting.self,
                                              from: JSONSerialization.data(withJSONObject: fields))
            return try XCTUnwrap(PlatformZS407SmartChange(raw: raw))
        }
        var raw: [String: Any] = ["version": 1, "step_hz": 30_000, "status": "not_seen"]
        let notSeen = try XCTUnwrap(read(raw).detail)
        XCTAssertEqual(notSeen.status, .notSeen)
        XCTAssertTrue(notSeen.summary.contains("не виден"))
        XCTAssertNil(notSeen.spanDescription)
        raw["status"] = "ambiguous"
        XCTAssertEqual(try read(raw).detail?.status, .ambiguous)
        raw["status"] = "unavailable"
        XCTAssertEqual(try read(raw).detail?.status, .unavailable)
        raw["status"] = "peak"
        raw["peak_hz"] = 88_040_000
        raw["peak_dbm"] = -52.25
        let unresolved = try XCTUnwrap(read(raw).detail)
        XCTAssertEqual(unresolved.peakHz, 88_040_000)
        XCTAssertNil(unresolved.widthHz)
        XCTAssertNil(unresolved.shape)
        XCTAssertTrue(unresolved.summary.contains(guardMHz(88_040_000)))
        for (width, label) in [(90_000, "compact"), (390_000, "band"), (1_230_000, "broad")] {
            raw["shape"] = label
            raw["width_hz"] = width
            let detail = try XCTUnwrap(read(raw).detail)
            XCTAssertEqual(detail.shape?.rawValue, label)
            XCTAssertTrue(detail.spanDescription?.contains("≈ \(width / 1_000) кГц") == true)
        }
        let broken: [[String: Any]] = [
            ["version": 2], ["step_hz": 0], ["status": "not_seen"], ["status": "future"],
            ["shape": "future"], ["width_hz": 12.5], ["width_hz": 4_830_000], ["width_hz": 0],
            ["peak_hz": 88_400_000], ["peak_hz": 88_040_000.5], ["peak_dbm": true],
            ["ended_at": "2026-12-14"], ["ended_at": 0]
        ]
        for change in broken {
            let original = try read(raw.merging(change) { _, other in other })
            XCTAssertNil(original.detail, "\(change)")
            XCTAssertEqual(original.hz, 88_100_000)
            XCTAssertEqual(original.levelDbm, -59.5)
            XCTAssertEqual(original.source, "Возможно FM")
            XCTAssertEqual(original.priority, .info)
            XCTAssertFalse(original.sound)
        }
    }

    func testPriorityVisitUsesOwnSpectrumAndTimestampEvenInMixedBatch() throws {
        let step = PlatformZS407Survey.fullRangeStepHz
        let plan = try PlatformZS407Survey(startHz: 100_000, stopHz: 6_000_000_000, stepHz: step, rbwHz: 850_000, ultra: true)
        let context = NativeZS407GuardFrame.Scope(sessionID: "session", streamID: "stream", plan: plan)
        let grid = (0..<286).map { 100_000 + (9 * 286 + $0) * step }
        let extraGrid = (0..<286).map { 100_000 + $0 * step }
        let stamp = "2026-12-13T12:00:22Z"
        let levels = Array(repeating: -41.5, count: extraGrid.count)
        let scan: [String: Any] = ["index": 0, "target_hz": extraGrid[1], "after_pass": 12, "level_unit": "dBm",
                                  "frequencies_hz": extraGrid, "levels": levels,
                                  "interval": ["started_at": stamp, "ended_at": stamp]]
        var extra = smartEvent("confirmed", id: "extra", level: -41.5, mask: 7)
        var normal = smartEvent(id: "normal")
        for key in ["hz", "start_hz", "stop_hz"] {
            normal[key] = grid[2]
            extra[key] = extraGrid[1]
        }
        extra["priority_scan"] = true
        let fineStamp = "2026-12-13T12:00:24.326152Z"
        normal["detail"] = ["version": 1, "status": "peak", "step_hz": 30_000, "peak_hz": grid[2] + 30_000,
                            "peak_dbm": -51.25, "width_hz": 90_000, "shape": "compact",
                            "ended_at": fineStamp] as [String: Any]
        var report = smartReport([extra, normal])
        report["reference_dbm"] = Array(repeating: -90, count: grid.count)
        var summary: [String: Any] = ["hz": extraGrid[1], "level_dbm": -41.5, "threshold_dbm": -80,
                                      "exceeded": true, "ended_at": stamp,
                                      "reference_dbm": Array(repeating: -95, count: extraGrid.count)]
        report["priority"] = summary
        func frame(_ raw: [String: Any]?) throws -> NativeZS407GuardFrame? {
            let sweep = try source(24, thresholds: Array(repeating: -70, count: grid.count), grid: grid,
                index: 9, total: 35, start: 100_000, stop: 6_000_000_000, step: step, rbw: 850_000,
                smart: report, priorityScan: raw)
            return NativeZS407GuardFrame(sweep, scope: context, since: nil)
        }
        let mixed = try XCTUnwrap(frame(scan))
        var episodes = NativeSmartEpisodes()
        let alarms = episodes.accept(try XCTUnwrap(mixed.smart?.events), frame: mixed)
        let check = try XCTUnwrap(alarms.first?.evidence)
        XCTAssertEqual(check.grid, extraGrid.map { Int64($0) })
        XCTAssertEqual(check.levels, levels)
        XCTAssertEqual(check.endedAt, stamp)
        XCTAssertEqual(check.reference.first, -95)
        let original = try XCTUnwrap(episodes.rows.last?.alert)
        XCTAssertEqual(alarms.count, 1)
        XCTAssertNil(alarms.first?.event.detail)
        XCTAssertEqual(original.evidence.grid.first, Int64(grid[0]))
        XCTAssertEqual(original.evidence.reference.first, -90)
        XCTAssertEqual(original.evidence.endedAt, "2026-12-13T12:00:24Z")
        XCTAssertEqual(original.event.hz, Int64(grid[2]))
        XCTAssertEqual(original.event.levelDbm, -59.5)
        let fine = try XCTUnwrap(original.event.detail)
        XCTAssertEqual(fine.peakHz, Int64(grid[2] + 30_000))
        XCTAssertEqual(fine.peakDbm, -51.25)
        XCTAssertEqual(fine.endedAt, fineStamp)
        XCTAssertEqual(fine.shape, .compact)
        XCTAssertNil(try frame(nil))
        var broken = scan
        broken["levels"] = Array(repeating: -59.5, count: extraGrid.count)
        XCTAssertNil(try frame(broken))
        broken = scan
        broken["frequencies_hz"] = grid
        XCTAssertNil(try frame(broken))
        summary["reference_dbm"] = nil
        report["priority"] = summary
        XCTAssertTrue(try XCTUnwrap(frame(scan)).smart?.secondary?.reference.isEmpty == true)
        report["events"] = [normal]
        XCTAssertNil(try frame(broken))
        XCTAssertNotNil(try frame(nil)) // Older summary-only records.
    }
}
