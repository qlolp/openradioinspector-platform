import Foundation
import XCTest
@testable import DvoynoyObzorSession
import SpektrKomandy

final class NativeSiteSecurityTests: XCTestCase {
    private func sampleEvent(
        id: String,
        kind: String,
        disposition: String = "unreviewed",
        centerHz: Int64 = 433_920_000,
        startHz: Int64 = 433_910_000,
        endHz: Int64 = 433_930_000,
        runSessionID: String = "run-1"
    ) -> MonitoringValue {
        .object([
            "id": .string(id),
            "project_id": .string("proj-1"),
            "run_session_id": .string(runSessionID),
            "kind": .string(kind),
            "state": .string("open"),
            "disposition": .string(disposition),
            "first_seen": .string("2026-11-11T10:00:00.000000Z"),
            "last_seen": .string("2026-11-11T10:00:04.000000Z"),
            "center_frequency_hz": .integer(centerHz),
            "start_frequency_hz": .integer(startHz),
            "end_frequency_hz": .integer(endHz),
            "peak_level": .number(-54.5),
            "level_unit": .string("dBm"),
            "source_count": .integer(5)
        ])
    }

    func testClassifiesSitePriorityAndBuildsPassportAndEventCardJSON() throws {
        let unauthorized = sampleEvent(id: "e1", kind: "persistent")
        let authorizedChange = sampleEvent(id: "e2", kind: "authorized_changed")
        let reviewed = sampleEvent(id: "e3", kind: "impulse", disposition: "authorized")

        XCTAssertEqual(NativeSiteAlertPriority.classify(unauthorized), .unauthorized)
        XCTAssertEqual(NativeSiteAlertPriority.classify(authorizedChange), .authorizedChange)
        XCTAssertEqual(NativeSiteAlertPriority.classify(reviewed), .reviewed)

        XCTAssertEqual(
            NativeSignalWorkbench.passportID(for: unauthorized),
            "run-1|433920000|dBm|20000"
        )

        let rule = try XCTUnwrap(NativeSignalWorkbench.allowedRuleBody(for: unauthorized))
        XCTAssertEqual(rule["start_hz"], .integer(433_910_000))
        XCTAssertEqual(rule["end_hz"], .integer(433_930_000))
        XCTAssertEqual(rule["watch_changes"], .boolean(true))

        let jsonData = try NativeSignalWorkbench.eventCardJSON(
            for: unauthorized,
            exportedAtUTC: "2026-12-08T12:00:00Z"
        )
        let parsed = try XCTUnwrap(JSONSerialization.jsonObject(with: jsonData) as? [String: Any])
        XCTAssertEqual(parsed["schema"] as? String, "ori.event-card.v1")
        XCTAssertEqual(parsed["site_priority"] as? String, "unauthorized")
        XCTAssertEqual(parsed["passport_id"] as? String, "run-1|433920000|dBm|20000")
        XCTAssertTrue((parsed["notice"] as? String ?? "").contains("not an automatic implant"))
    }

    func testSummarizesShiftJournalWithCoverageGapsAndExportsHandoffJSON() throws {
        let events = [
            sampleEvent(id: "e1", kind: "persistent"),
            sampleEvent(id: "e2", kind: "authorized_changed"),
            sampleEvent(id: "e3", kind: "impulse", disposition: "investigate")
        ]
        let coverageRows = [
            NativeBandCoverage(
                band: .object(["id": .string("walk_vhf"), "name": .string("VHF walk")]),
                report: .object(["id": .string("walk_vhf"), "state": .string("fresh"), "deadline_missed": .boolean(false)])
            ),
            NativeBandCoverage(
                band: .object(["id": .string("walk_uhf_433"), "name": .string("UHF 433 walk")]),
                report: .object(["id": .string("walk_uhf_433"), "state": .string("stale"), "deadline_missed": .boolean(true)])
            )
        ]

        let summary = NativeShiftJournalSummary(events: events, coverageRows: coverageRows)
        XCTAssertEqual(summary.unauthorizedOpen, 1)
        XCTAssertEqual(summary.unreviewed, 2)
        XCTAssertEqual(summary.authorizedChanged, 1)
        XCTAssertEqual(summary.investigated, 1)
        XCTAssertEqual(summary.falsePositive, 0)
        XCTAssertEqual(summary.coverageGaps, 1)
        XCTAssertEqual(summary.overdueBands, ["UHF 433 walk"])
        XCTAssertEqual(summary.total, 3)

        let jsonData = try summary.exportJSON(
            projectID: "proj-1",
            projectName: "Восточный корпус",
            site: "Склад №2",
            exportedAtUTC: "2026-12-08T12:00:00Z"
        )
        let parsed = try XCTUnwrap(JSONSerialization.jsonObject(with: jsonData) as? [String: Any])
        XCTAssertEqual(parsed["schema"] as? String, "ori.shift-journal.v1")
        XCTAssertTrue((parsed["notice"] as? String ?? "").contains("A coverage gap is not silence"))
    }

    func testWalkthroughTemplateProducesValid10kHzTinySAGridBands() {
        XCTAssertEqual(NativeWalkthroughTemplate.planTitle(site: "Склад №2"), "Обход помещений · Склад №2")
        let drafts = NativeWalkthroughTemplate.tinySADrafts()
        XCTAssertEqual(drafts.count, 3)
        for draft in drafts {
            XCTAssertTrue(draft.usesGrid)
            XCTAssertNotNil(draft.gridPoints)
            let payload = draft.payload
            XCTAssertNotNil(payload)
            XCTAssertEqual(payload?["step_hz"], .integer(10_000))
            XCTAssertEqual(payload?["rbw_hz"], .integer(10_000))
        }
    }
}
