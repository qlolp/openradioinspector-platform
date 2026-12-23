import Foundation
import SpektrKomandy
import XCTest

final class NativeZS407JournalTests: XCTestCase {
    private final class Stub: URLProtocol {
        override class func canInit(with request: URLRequest) -> Bool { true }
        override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
        override func stopLoading() {}

        override func startLoading() {
            let url = request.url!
            XCTAssertEqual(request.httpMethod, "GET")
            if url.path == "/api/v1/health" {
                reply(["last_event_id": 64])
                return
            }
            XCTAssertEqual(url.path, "/api/v1/events/history")
            let query = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
            func value(_ name: String) -> Int? {
                query.first { $0.name == name }?.value.flatMap { Int($0) }
            }
            guard let after = value("after"), after >= 0,
                  let limit = value("limit"), (1...32).contains(limit) else {
                XCTFail("Missing or unbounded history request")
                reply([])
                return
            }
            if url.host == "budget.test", limit > 9 {
                reply(["code": "archive_query_budget", "message": "too large"], status: 503)
                return
            }
            // Return short replies, even when the client has already reduced its limit.
            var rows = (1...min(limit, 7)).map { row(after + $0) }
            if ["smart.test", "priority.test", "missingtime.test", "detail.test"].contains(url.host ?? ""), after == 32 {
                rows[0]["event_type"] = "zs407.smart"
                let event: [String: Any] = ["id": "rule-1", "kind": "rule", "hz": 101_100_001,
                    "start_hz": 101_100_001, "stop_hz": 101_100_001, "level_dbm": -59.5,
                    "reference_dbm": -68, "threshold_dbm": -68, "first_pass": 1, "priority": "alarm",
                    "hits": 3, "mask": 11, "visits": 4, "source": "Неизвестно", "reason": "Правило",
                    "rule": "Лимит", "sound": true]
                var payload: [String: Any] = ["stream_id": "récepteur", "sweep_id": "original",
                                              "ended_at": "2026-12-13T12:00:01Z", "pass": 4, "window": 2,
                                              "events": [event]]
                if url.host == "detail.test" {
                    var checked = event
                    checked["id"] = "peak"
                    checked["kind"] = "confirmed"
                    checked["detail"] = ["version": 1, "step_hz": 30_000, "status": "peak",
                                         "peak_hz": 101_130_001, "peak_dbm": -53.25,
                                         "ended_at": "2026-12-13T12:00:01.285001Z"] as [String: Any]
                    var damaged = event
                    damaged["id"] = "bad-extension"
                    damaged["detail"] = ["version": 1, "step_hz": 30_000, "status": "peak"] as [String: Any]
                    payload["events"] = [checked, damaged, event]
                } else if url.host != "smart.test" {
                    var extra = event
                    extra["priority_scan"] = true
                    extra["id"] = "extra"
                    payload["events"] = [extra, event]
                    payload["priority_window"] = 10
                    if url.host == "priority.test" { payload["priority_ended_at"] = "2026-12-13T12:00:00Z" }
                }
                rows[0]["payload"] = payload
            }
            switch url.host {
            case "gap.test": rows[0]["sequence"] = after + 2
            case "empty.test": rows = []
            case "duplicate.test": rows[1]["sequence"] = after + 1
            case "invalid.test": rows[0]["payload"] = ["stream_id": "récepteur"]
            default: break
            }
            reply(rows)
        }

        private func row(_ sequence: Int) -> [String: Any] {
            let stamp = "2026-12-13T12:00:01.123456Z"
            var row: [String: Any] = ["sequence": sequence, "occurred_at": stamp,
                "event_type": "zs407.guard", "session_id": "séance"]
            let changes: [[String: Any]] = ["new", "persistent", "gone", "ended", "returned"].map {
                ["kind": $0, "hz": 101_100_001, "start_hz": 101_100_000, "stop_hz": 101_100_002,
                 "level_dbm": -55.25, "reference_dbm": -79.5, "threshold_dbm": -68.75]
            }
            var payload: [String: Any] = ["stream_id": "récepteur", "sweep_id": "s-\(sequence)",
                "ended_at": stamp, "pass": 6, "window": 2, "events": changes]
            switch sequence {
            case 1, 32, 33, 40, 64: break
            case 34: row["session_id"] = "se\u{301}ance"
            case 35: payload["stream_id"] = "re\u{301}cepteur"
            case 36: payload = ["stream_id": "other"]
            case 37: row["session_id"] = NSNull()
            default: row["event_type"] = "sweep.committed"
            }
            row["payload"] = payload
            return row
        }

        private func reply(_ value: Any, status: Int = 200) {
            let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"])!
            let data = try! JSONSerialization.data(withJSONObject: ["contract": "openradioinspector-platform",
                "contract_version": 1, (status == 200 ? "data" : "error"): value])
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        }
    }

    private func node(_ host: String) throws -> PlatformClient {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [Stub.self]
        return try PlatformClient(baseURL: "https://\(host).test", session: URLSession(configuration: configuration))
    }

    func testNewestFirstPreservesEveryChangeAcrossBatchAndPageBoundaries() async throws {
        let client = try node("budget")
        let latest = try await client.zs407GuardHistory(sessionID: "séance", streamID: "récepteur")
        XCTAssertEqual(latest.entries.map(\.id), [64, 40, 33])
        XCTAssertEqual(latest.olderThrough, 32)
        let older = try await client.zs407GuardHistory(sessionID: "séance", streamID: "récepteur",
                                                        through: latest.olderThrough)
        XCTAssertEqual(older.entries.map(\.id), [32, 1])
        XCTAssertNil(older.olderThrough)
        let entry = try XCTUnwrap(older.entries.first?.payload)
        XCTAssertEqual(entry.sweepId, "s-32")
        XCTAssertEqual(entry.window, 2)
        XCTAssertEqual(entry.pass, 6)
        XCTAssertEqual(entry.events.map(\.kind), [.new, .persistent, .gone, .ended, .returned])
        let change = try XCTUnwrap(entry.events.first)
        XCTAssertEqual(change.hz, 101_100_001)
        XCTAssertEqual(change.levelDbm, -55.25)
        XCTAssertEqual(change.referenceDbm, -79.5)
        XCTAssertEqual(change.thresholdDbm, -68.75)
    }

    func testSmartHistoryAndRawTransitionsRemainIndependentlyReadable() async throws {
        let client = try node("smart")
        let smart = try await client.zs407GuardHistory(sessionID: "séance", streamID: "récepteur", smartOnly: true)
        XCTAssertEqual(smart.entries.map(\.id), [33])
        XCTAssertEqual(smart.entries.first?.payload.sweepId, "original")
        let change = try XCTUnwrap(smart.entries.first?.smartEvents.first)
        XCTAssertEqual(change.kind, .rule)
        XCTAssertEqual(change.thresholdDbm, -68)
        XCTAssertEqual(change.rule, "Лимит")
        XCTAssertEqual(change.mask, 11)
        let raw = try await client.zs407GuardHistory(sessionID: "séance", streamID: "récepteur")
        XCTAssertEqual(raw.entries.map(\.id), [64, 40])
        XCTAssertTrue(raw.entries.allSatisfy(\.smartEvents.isEmpty))
    }

    func testSmartHistoryRetainsOriginalEvidenceAcrossOptionalDetailVersions() async throws {
        let page = try await node("detail").zs407GuardHistory(sessionID: "séance", streamID: "récepteur", smartOnly: true)
        let entry = try XCTUnwrap(page.entries.first)
        XCTAssertEqual(entry.payload.endedAt, "2026-12-13T12:00:01Z")
        XCTAssertEqual(entry.smartEvents.map(\.id), ["peak", "bad-extension", "rule-1"])
        XCTAssertTrue(entry.smartEvents.allSatisfy { $0.hz == 101_100_001 && $0.levelDbm == -59.5 })
        let extra = try XCTUnwrap(entry.smartEvents.first?.detail)
        XCTAssertEqual(extra.endedAt, "2026-12-13T12:00:01.285001Z")
        XCTAssertEqual(extra.peakHz, 101_130_001)
        XCTAssertEqual(extra.peakDbm, -53.25)
        XCTAssertTrue(entry.smartEvents.dropFirst().allSatisfy { $0.detail == nil })
    }

    func testPriorityHistoryPreservesBothVisitsAndRequiresTime() async throws {
        let page = try await node("priority").zs407GuardHistory(sessionID: "séance", streamID: "récepteur", smartOnly: true)
        let entry = try XCTUnwrap(page.entries.first)
        XCTAssertEqual(entry.priorityWindow, 10)
        XCTAssertEqual(entry.priorityEndedAt, "2026-12-13T12:00:00Z")
        XCTAssertEqual(entry.smartEvents.map(\.priorityScan), [true, false])
        do {
            _ = try await node("missingtime").zs407GuardHistory(sessionID: "séance", streamID: "récepteur", smartOnly: true)
            XCTFail("Priority events may not borrow the overview sweep time")
        } catch PlatformError.invalidResponse { }
    }

    func testBoundedScanOfUnrelatedRowsCanContinueAtLastUncheckedSequence() async throws {
        let client = try node("sparse")
        let empty = try await client.zs407GuardHistory(sessionID: "séance", streamID: "récepteur", through: 320)
        XCTAssertTrue(empty.entries.isEmpty)
        XCTAssertEqual(empty.olderThrough, 64)
        let next = try await client.zs407GuardHistory(sessionID: "séance", streamID: "récepteur",
                                                       through: empty.olderThrough)
        XCTAssertEqual(next.entries.map(\.id), [64, 40, 33])
    }

    func testBrokenOrIncompletePageNeverReturnsAnAdvancedCursor() async throws {
        for fixture in ["gap", "duplicate", "empty", "invalid"] {
            do {
                _ = try await node(fixture).zs407GuardHistory(sessionID: "séance", streamID: "récepteur")
                XCTFail("Accepted \(fixture)")
            } catch PlatformError.invalidResponse { }
        }
    }
}
