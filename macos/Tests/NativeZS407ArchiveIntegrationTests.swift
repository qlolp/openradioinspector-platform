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
        let scope = NativeZS407GuardFrame.Scope(sessionID: sessionID, streamID: streamID, plan: plan,
                                                monitor: stream.zs407Monitor)
        guard let sweeps = try? await client.listSweeps(sessionID: sessionID, streamID: streamID),
              !sweeps.isEmpty else { return XCTFail("Could not read archived sweeps.") }
        let frames = sweeps.compactMap { NativeZS407GuardFrame($0, scope: scope, since: nil) }
        guard frames.count == sweeps.count,
              let armed = frames.filter(\.armed).max(by: { $0.time < $1.time }),
              armed.completed == (stream.zs407Monitor?.reuse == true ? 3 : plan.learn),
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

        if let monitor = stream.zs407Monitor {
            guard frames.allSatisfy({ $0.smart?.site == monitor.site && $0.smart?.reuse == monitor.reuse }) else {
                return XCTFail("The archived visit is not bound to the selected site.")
            }
            guard let latest = try? await client.zs407GuardHistory(
                sessionID: sessionID, streamID: streamID, smartOnly: true) else {
                return XCTFail("Could not read the site journal.")
            }
            let exhaustive = env["ORI_ZS407_ARCHIVE_VERIFY_ALL"] == "1"
            var entries = Array(latest.entries.prefix(exhaustive ? latest.entries.count : 1))
            var older = latest.olderThrough
            while exhaustive, let upper = older {
                guard let page = try? await client.zs407GuardHistory(
                    sessionID: sessionID, streamID: streamID, through: upper, smartOnly: true),
                      page.olderThrough.map({ $0 < upper }) ?? true else {
                    return XCTFail("The site journal could not be paged in sequence.")
                }
                entries.append(contentsOf: page.entries)
                older = page.olderThrough
            }
            var feed = NativeZS407GuardFeed()
            var seen = Set<PlatformExactID>()
            for entry in entries.reversed() {
                guard let original = try? await client.archiveOriginalSweep(
                    sessionID: sessionID, streamID: streamID, sweepID: entry.payload.sweepId),
                      seen.insert(original.exactID).inserted,
                      let group = NativeZS407GuardFrame(original, scope: scope, since: nil),
                      let smart = group.smart, group.pass == entry.payload.pass,
                      group.index + 1 == entry.payload.window,
                      group.time == NativeSpectrumTimeline.date(entry.payload.endedAt),
                      !smart.events.isEmpty, smart.events.count == entry.smartEvents.count else {
                    return XCTFail("Smart journal entry lost its source.")
                }
                for priority in Set(smart.events.map(\.priorityScan)) {
                    guard NativeSmartEvidence.journal(original, entry: entry, priority: priority) != nil else {
                        return XCTFail("Journal detail could not restore the measured spectrum.")
                    }
                }
                // Even if the archive were read at acquisition time, an old
                // event cannot ring again when the view becomes live.
                _ = feed.update([original], scope: scope, since: nil, live: false, now: group.time)
                XCTAssertNil(feed.audible)
                _ = feed.update([original], scope: scope, since: nil, live: true, now: group.time)
                XCTAssertNil(feed.audible)
                for (change, archived) in zip(smart.events, entry.smartEvents) {
                    guard change.exactID == archived.exactID, change.kind == archived.kind,
                          change.levelDbm == archived.levelDbm, change.hz == archived.hz,
                          change.mask == archived.mask, change.sound == archived.sound else {
                        return XCTFail("Smart journal differs from the original measurement.")
                    }
                }
            }
            if entries.isEmpty && older == nil {
                XCTAssertTrue(frames.allSatisfy { $0.smart?.events.isEmpty == true })
            }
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
