import Foundation
import SpektrKomandy
import XCTest
@testable import DvoynoyObzorSession

/// Physical opt-in. Only an explicit port on an empty local test node is accepted.
/// The same model as the operator pane creates, starts and drains the stream.
final class NativeZS407DeviceTests: XCTestCase {
    /// Exercise the same local wizard, presentation model and archive used on
    /// the Mac. The low limit tests delivery, not sensitivity or RF identity.
    @MainActor
    func testPhysicalWizardTrainingAndRevisit() async throws {
        let env = ProcessInfo.processInfo.environment
        guard env["ORI_RUN_PHYSICAL_ZS407_WIZARD"] == "1",
              let url = env["ORI_ZS407_LIVE_URL"], let port = env["ORI_ZS407_LIVE_PORT"] else {
            throw XCTSkip("Requires an isolated local live node and an explicitly selected physical wizard test.")
        }
        let base = try PlatformBaseURL(url)
        guard base.isLoopback, port.hasPrefix("/dev/cu.usbmodem"), !port.dropFirst(5).contains("/") else {
            return XCTFail("Expected a local test node and a Mac USB modem port.")
        }
        let client = try PlatformClient(baseURL: url)
        guard try await client.listSessions().isEmpty else {
            return XCTFail("Use an empty archive for the physical wizard test.")
        }
        try await client.requireZS407Support(guardMode: true, monitor: true)
        let model = RemoteDualModel()
        model.serverURL = url
        model.connect(using: client)
        defer { model.disconnect() }
        for _ in 0..<100 where !model.coreReachable || model.busy { try await Task.sleep(for: .milliseconds(100)) }
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 108_000_000, stepHz: 100_000, learn: 4)
        let rule = PlatformZS407Monitor.Rule(name: "Тест FM", kind: .immediate, startHz: plan.startHz,
                                            stopHz: plan.stopHz, limitDbm: -160)
        let training = PlatformZS407Monitor(site: "Тест мастера", reference: UUID().uuidString.lowercased(),
                                           reuse: false, rules: [rule])
        let display = NativeZS407GuardDisplay()
        var monitor = training
        var firstSession: String?
        var frozen: [Double] = []
        for reuse in [false, true] {
            let required = reuse ? 3 : plan.learn
            try await model.startWizardSurvey(port: port, plan: plan, monitor: monitor)
            let sessionID = model.selectedSessionID
            guard let stream = model.analyzer, stream.matchesZS407(survey: plan), stream.zs407Monitor == monitor,
                  model.receiver == nil, stream.port == port else {
                return XCTFail("Expected the explicitly requested single wizard stream.")
            }
            do {
                XCTAssertNotEqual(firstSession, sessionID)
                let worker = try XCTUnwrap(model.worker(for: stream.id))
                let start = try XCTUnwrap(worker.startedAt)
                XCTAssertEqual(model.wizardStartedAt, start)
                let run = NativeZS407GuardRun(server: PlatformExactID(model.serverURL), session: PlatformExactID(sessionID),
                    stream: stream.exactID, connection: model.connectionGeneration, startedAt: start, plan: plan, monitor: monitor)
                var phases = [Int: NativeSmartReport.Phase]()
                var firstSweep: String?
                var observedArmed = false
                for _ in 0..<300 {
                    try await Task.sleep(for: .milliseconds(200))
                    let now = Date()
                    guard let current = model.worker(for: stream.id), current.alive, current.lastError == nil else { break }
                    let verified = model.workerStatusCurrent(at: now)
                    let sweeps = model.comparisonSweeps
                    let sounded = display.update(run: run, sweeps: sweeps, live: verified && current.stopping != true,
                                                 now: now, wizardStartedAt: model.wizardStartedAt)
                    if sounded, let alert = display.smartBanner, alert.event.kind == .rule {
                        XCTAssertNil(firstSweep, "The same continuous violation must not be announced again.")
                        XCTAssertEqual(alert.event.rule, rule.name)
                        XCTAssertEqual(alert.event.thresholdDbm, rule.limitDbm)
                        XCTAssertEqual(alert.event.priority, .alarm)
                        XCTAssertEqual(alert.frame.pass, 1)
                        XCTAssertEqual(display.feed.episodes.first?.alert.id, alert.id)
                        firstSweep = alert.frame.sweep.id
                        display.acknowledge(alert)
                        XCTAssertNil(display.smartBanner)
                    }
                    for sweep in sweeps.suffix(8) {
                        guard let frame = NativeZS407GuardFrame(sweep, scope: run.scope, since: nil),
                              let report = frame.smart, phases[frame.pass] == nil else { continue }
                        phases[frame.pass] = report.phase
                        XCTAssertEqual(report.reuse, reuse)
                        XCTAssertEqual(report.required, required)
                        XCTAssertEqual(report.completed, min(required, frame.pass))
                        if reuse { XCTAssertTrue(report.reference == frozen, "Revisit did not preserve the learned spectrum.") }
                        if !reuse && frame.pass == required { frozen = report.reference }
                    }
                    if let frame = display.feed.frame, frame.pass > required {
                        let status = NativeZS407GuidedStatus(worker: current, verified: verified, frame: frame,
                            latest: sweeps.last?.exactID, stale: model.measurementsStale, learn: plan.learn, now: now)
                        if status == .armed { observedArmed = true; break }
                        if case .partial = status { break }
                    }
                }
                model.stopStream(stream)
                for _ in 0..<150 {
                    if !model.busy && model.worker(for: stream.id)?.alive == false { break }
                    try await Task.sleep(for: .milliseconds(200))
                }
                let finished = try XCTUnwrap(model.worker(for: stream.id))
                XCTAssertFalse(finished.alive)
                XCTAssertNil(finished.lastError)
                let stopped = try await client.stopSession(sessionID)
                XCTAssertEqual(stopped.state, "stopped")
                let counts = try await client.workerCounts()
                guard counts.alive == 0 else { return XCTFail("Worker remained active after graceful stop.") }
                let original = try XCTUnwrap(firstSweep, "The first immediate rule did not reach the wizard banner.")
                for pass in 1..<required { XCTAssertEqual(phases[pass], reuse ? .checking : .learning) }
                XCTAssertEqual(phases[required], .armed)
                XCTAssertTrue(observedArmed, "The guided display did not show a complete active pass.")
                XCTAssertEqual(frozen.count, plan.points)
                let journal = try await client.zs407GuardHistory(sessionID: sessionID, streamID: stream.id, smartOnly: true)
                let violations = journal.entries.filter { $0.smartEvents.contains { $0.kind == .rule && $0.rule == rule.name } }
                XCTAssertEqual(violations.count, 1)
                XCTAssertEqual(violations.first?.payload.sweepId, original)
                if !reuse {
                    firstSession = sessionID
                    let visit = try XCTUnwrap(NativeWizardVisit(stopped, range: .fm))
                    let last = try await client.latestZS407Sweep(sessionID: sessionID, streamID: stream.id)
                    XCTAssertEqual(visit.phase(last), "armed")
                    var draft = NativeWizardProfile(latest: visit)
                    draft.referenceID = visit.id
                    monitor = try draft.monitor(plan: plan, prior: visit)
                    XCTAssertTrue(monitor.reuse)
                    XCTAssertEqual(monitor.reference, training.reference)
                    XCTAssertEqual(monitor.rules, training.rules)
                }
            } catch {
                if model.worker(for: stream.id)?.alive == true {
                    _ = try? await client.stopStream(sessionID: sessionID, streamID: stream.id, mode: .graceful)
                }
                throw error
            }
        }
    }

    @MainActor
    func testPhysicalGuardViaOperatorModel() async throws {
        let env = ProcessInfo.processInfo.environment
        guard env["ORI_RUN_PHYSICAL_ZS407_GUARD"] == "1",
              let url = env["ORI_ZS407_LIVE_URL"], let port = env["ORI_ZS407_LIVE_PORT"] else {
            throw XCTSkip("Requires an isolated local live node and an explicitly selected physical ZS407.")
        }
        let base = try PlatformBaseURL(url)
        guard base.isLoopback, port.hasPrefix("/dev/cu.usbmodem"), !port.dropFirst(5).contains("/") else {
            return XCTFail("Expected a local test node and a Mac USB modem port.")
        }
        let client = try PlatformClient(baseURL: url)
        let sessions = try await client.listSessions()
        guard sessions.isEmpty else { return XCTFail("Use an empty archive for the physical smoke test.") }
        let model = RemoteDualModel()
        model.serverURL = url
        model.connect(using: client)
        defer { model.disconnect() }
        for _ in 0..<100 where !model.coreReachable || model.busy { try await Task.sleep(for: .milliseconds(100)) }
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 118_000_000, stepHz: 100_000, learn: 4)
        model.createSerialSession(zs407Port: port, zs407Survey: plan)
        for _ in 0..<150 where model.busy { try await Task.sleep(for: .milliseconds(100)) }
        guard let stream = model.analyzer, stream.matchesZS407(survey: plan), model.receiver == nil,
              model.worker(for: stream.id)?.alive != true, !model.busy else {
            return XCTFail("The model did not create a dedicated, stopped survey.")
        }
        let scope = NativeZS407GuardFrame.Scope(sessionID: model.selectedSessionID, streamID: stream.id, plan: plan)
        model.startStream(stream)
        var learned = false, armed = false
        for _ in 0..<225 {
            try await Task.sleep(for: .milliseconds(400))
            if model.worker(for: stream.id)?.lastError != nil { break }
            for sweep in model.comparisonSweeps.suffix(6) {
                if let frame = NativeZS407GuardFrame(sweep, scope: scope, since: nil) {
                    learned = learned || (!frame.armed && frame.pass <= plan.learn && frame.count == 0)
                    armed = armed || (frame.armed && frame.pass > plan.learn && frame.index == plan.windows - 1)
                }
            }
            if armed || (!model.busy && model.errorText != nil && model.worker(for: stream.id)?.alive != true) { break }
        }
        model.stopStream(stream)
        for _ in 0..<150 {
            if !model.busy && model.worker(for: stream.id)?.alive != true { break }
            try await Task.sleep(for: .milliseconds(200))
        }
        let stopped = try await client.stopSession(scope.sessionID)
        XCTAssertEqual(stopped.state, "stopped")
        XCTAssertTrue(learned, "No live training frame reached the operator view")
        XCTAssertTrue(armed, "No complete armed pass reached the operator view")
        XCTAssertTrue(model.worker(for: stream.id)?.lastError == nil)
    }
}
