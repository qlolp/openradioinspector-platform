import Foundation
import SpektrKomandy
import XCTest
@testable import DvoynoyObzorSession

/// Physical opt-in. Only an explicit port on an empty local test node is accepted.
/// The same model as the operator pane creates, starts and drains the stream.
final class NativeZS407DeviceTests: XCTestCase {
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
