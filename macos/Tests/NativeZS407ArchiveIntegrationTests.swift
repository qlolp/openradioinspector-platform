import Foundation
import SpektrKomandy
import XCTest
@testable import DvoynoyObzorSession

/// Opt in against a stopped real survey served by a local core. Only GETs.
final class NativeZS407ArchiveIntegrationTests: XCTestCase {
    func testArchivedGuardThresholdAndJournal() async throws {
        let env = ProcessInfo.processInfo.environment
        guard let url = env["ORI_ZS407_ARCHIVE_URL"], !url.isEmpty,
              let sessionID = env["ORI_ZS407_SESSION_ID"], !sessionID.isEmpty,
              let streamID = env["ORI_ZS407_STREAM_ID"], !streamID.isEmpty else {
            throw XCTSkip("Set ORI_ZS407_ARCHIVE_URL, ORI_ZS407_SESSION_ID and ORI_ZS407_STREAM_ID for a local archive.")
        }
        guard let base = try? PlatformBaseURL(url), base.isLoopback,
              let client = try? PlatformClient(baseURL: url) else {
            return XCTFail("The archive test requires a loopback URL.")
        }
        // Keep response bodies, identifiers and measurements out of test logs,
        // including on errors from the remote API or an incomplete archive.
        guard let session = try? await client.getSession(sessionID),
              PlatformExactID.same(session.id, sessionID), session.state == "stopped",
              let stream = session.streams.first(where: { PlatformExactID.same($0.id, streamID) }),
              let plan = stream.zs407Survey else {
            return XCTFail("Expected a stopped ZS407 survey with a valid stream plan.")
        }
        let scope = NativeZS407GuardFrame.Scope(sessionID: sessionID, streamID: streamID, plan: plan)
        guard let sweeps = try? await client.listSweeps(sessionID: sessionID, streamID: streamID),
              !sweeps.isEmpty else { return XCTFail("Could not read archived sweeps.") }
        let frames = sweeps.compactMap { NativeZS407GuardFrame($0, scope: scope, since: nil) }
        guard frames.count == sweeps.count,
              let armed = frames.filter(\.armed).max(by: { $0.time < $1.time }),
              armed.completed == plan.learn,
              armed.thresholds.count == armed.sweep.frequenciesHz.count,
              armed.thresholds.allSatisfy(\.isFinite) else {
            return XCTFail("Missing or invalid archived per-frequency thresholds.")
        }
        guard let original = try? await client.archiveOriginalSweep(
            sessionID: sessionID, streamID: streamID, sweepID: armed.sweep.id),
              let restored = NativeZS407GuardFrame(original, scope: scope, since: nil),
              restored.armed, restored.thresholds == armed.thresholds,
              original.frequenciesHz == armed.sweep.frequenciesHz,
              original.levels == armed.sweep.levels else {
            return XCTFail("The original sweep does not reproduce the archived chart.")
        }

        // Inspect the newest matching group. A quiet run may have no changes,
        // but an empty page alone cannot prove that the journal is empty.
        var cursor: Int64?
        for _ in 0..<64 {
            guard let page = try? await client.zs407GuardHistory(
                sessionID: sessionID, streamID: streamID, through: cursor) else {
                return XCTFail("Could not read the guard history.")
            }
            if let payload = page.entries.first?.payload {
                guard PlatformExactID.same(payload.streamId, streamID),
                      let source = try? await client.archiveOriginalSweep(
                        sessionID: sessionID, streamID: streamID, sweepID: payload.sweepId),
                      let frame = NativeZS407GuardFrame(source, scope: scope, since: nil),
                      frame.armed, frame.pass == payload.pass, frame.index + 1 == payload.window,
                      frame.time == NativeSpectrumTimeline.date(payload.endedAt),
                      !frame.events.isEmpty, frame.events.count == payload.events.count else {
                    return XCTFail("The journal entry does not match its original sweep.")
                }
                for (event, saved) in zip(frame.events, payload.events) {
                    guard event.kind == saved.kind, event.hz == saved.hz,
                          event.startHz == saved.startHz, event.stopHz == saved.stopHz,
                          event.level == saved.levelDbm, event.reference == saved.referenceDbm,
                          event.threshold == saved.thresholdDbm,
                          let bin = source.frequenciesHz.firstIndex(of: event.hz),
                          abs(event.level - source.levels[bin]) < 1e-8 else {
                        return XCTFail("A journal change differs from the saved measurement.")
                    }
                    // Disappearance and recovery use different thresholds.
                    if event.kind == .new || event.kind == .persistent {
                        XCTAssertTrue(abs(event.threshold - frame.thresholds[bin]) < 1e-8,
                                      "The rise threshold differs from the chart.")
                    }
                }
                return
            }
            guard let next = page.olderThrough else {
                XCTAssertTrue(frames.allSatisfy { $0.count == 0 && $0.events.isEmpty },
                              "A recorded change is missing from the journal.")
                return
            }
            cursor = next
        }
        XCTFail("Journal search limit reached. Use a smaller isolated archive.")
    }
}
