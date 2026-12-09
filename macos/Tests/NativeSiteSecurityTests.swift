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

    func testDecodeCapabilitiesFailClosedAndNeverClaimCryptoDecryption() {
        let empty = NativeDecodeCapabilities(capabilities: .null)
        XCTAssertFalse(empty.afEvidenceExport)
        XCTAssertFalse(empty.verifiedReceiverReadback)
        XCTAssertEqual(empty.advertisedDigitalStandards, [])
        XCTAssertFalse(empty.cryptoDecryptionSupported)

        let populated = NativeDecodeCapabilities(
            capabilities: .object([
                "features": .object([
                    "audio_evidence_export": .boolean(true),
                    "ardv1_rx_readback": .boolean(true),
                    "digital_decoder_dmr": .boolean(true),
                    "digital_decoder_dstar": .string("yes"),
                    "digital_decoder_p25": .boolean(false)
                ])
            ])
        )
        XCTAssertTrue(populated.afEvidenceExport)
        XCTAssertTrue(populated.verifiedReceiverReadback)
        XCTAssertEqual(populated.advertisedDigitalStandards, ["DMR"])
        XCTAssertFalse(populated.cryptoDecryptionSupported)
    }

    func testWifiInventoryMapsChannelsAndIsolatesUncalibratedRSSIFromGuardDbm() throws {
        XCTAssertEqual(NativeWifiInventory.frequencyHz(forChannel: 1), 2_412_000_000)
        XCTAssertEqual(NativeWifiInventory.frequencyHz(forChannel: 6), 2_437_000_000)
        XCTAssertEqual(NativeWifiInventory.frequencyHz(forChannel: 36), 5_180_000_000)
        XCTAssertNil(NativeWifiInventory.frequencyHz(forChannel: 999))

        let matches = NativeWifiInventory.matchingChannels(frequencyHz: 2_437_000_000)
        XCTAssertEqual(matches.first?.channel, 6)
        XCTAssertEqual(matches.first?.band, "2.4 GHz")
        XCTAssertEqual(matches.first?.offsetHz, 0)

        XCTAssertEqual(NativeWifiInventory.normalizeBSSID("aa-bb-cc-11-22-33"), "AA:BB:CC:11:22:33")
        XCTAssertNil(NativeWifiInventory.normalizeBSSID("bad"))

        let snapshot = """
        [{"ssid":"lab-2.4G","bssid":"00:11:22:33:44:55","channel":6,"level_dbm":-51.5,"encryption":"WPA2","authorized":true}]
        """
        let imported = try NativeWifiInventory.parseImport(snapshot)
        XCTAssertEqual(imported.count, 1)
        XCTAssertEqual(imported[0].bssid, "00:11:22:33:44:55")
        XCTAssertEqual(imported[0].frequencyHz, 2_437_000_000)
        XCTAssertEqual(imported[0].reportedRSSIDbm, -51.5)
        XCTAssertTrue(imported[0].authorized)

        let exportedData = try NativeWifiInventory.exportJSON(
            entries: imported,
            projectID: "proj-1",
            site: "Лаборатория",
            exportedAtUTC: "2026-12-08T14:00:00Z"
        )
        let parsed = try XCTUnwrap(JSONSerialization.jsonObject(with: exportedData) as? [String: Any])
        XCTAssertEqual(parsed["schema"] as? String, "ori.wifi-inventory.v1")
        XCTAssertEqual(parsed["calibration"] as? String, "uncalibrated_adapter_rssi")
        XCTAssertEqual(parsed["guard_dbm_mixed"] as? Bool, false)
        let roundTrip = try NativeWifiInventory.parseImport(String(decoding: exportedData, as: UTF8.self))
        XCTAssertEqual(roundTrip, imported)
    }
}
