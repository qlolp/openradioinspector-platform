import Foundation
import XCTest
@testable import DvoynoyObzorSession

final class NativeZS407BandsTests: XCTestCase {
    func testClipsBandsAndDistinguishesPointFromVisibleInterval() {
        XCTAssertEqual(NativeZS407Bands.spans(88_000_000, 108_000_000), [
            NativeZS407Band(startHz: 88_000_000, stopHz: 108_000_000, label: "FM")
        ])
        XCTAssertEqual(NativeZS407Bands.spans(108_000_000, 108_000_000).map(\.label), ["FM", "Авианавигация"])
        let boundary = NativeZS407Bands.hint(108_000_000)
        XCTAssertTrue(boundary.contains("FM") && boundary.contains("радионавигация"))
        XCTAssertTrue(NativeZS407Bands.spans(2, 1).isEmpty)
        XCTAssertTrue(NativeZS407Bands.spans(100_000, 500_000).isEmpty)
        XCTAssertTrue(NativeZS407Bands.spans(5_350_000_000, 5_470_000_000).isEmpty)
        XCTAssertEqual(NativeZS407Bands.spans(5_725_000_000, 6_000_000_000), [
            NativeZS407Band(startHz: 5_725_000_000, stopHz: 5_850_000_000, label: "5 ГГц · WLAN")
        ])
        XCTAssertTrue(NativeZS407Bands.hint(6_000_000_000).contains("неизвестен"))
    }

    func testHintsDescribePossibleUsesOfSharedBands() {
        let shared = NativeZS407Bands.hint(2_437_000_000)
        for name in ["Возможные", "Wi-Fi", "Bluetooth", "Zigbee", "Thread"] {
            XCTAssertTrue(shared.contains(name))
        }
        XCTAssertFalse(shared.contains("Matter"))
        XCTAssertTrue(NativeZS407Bands.hint(1_575_420_000).contains("GNSS"))
        XCTAssertTrue(NativeZS407Bands.hint(446_006_250).contains("PMR446"))
        XCTAssertTrue(NativeZS407Bands.hint(433_920_000).contains("датчики"))
        XCTAssertTrue(NativeZS407Bands.hint(161_975_000).contains("AIS 1"))
        XCTAssertTrue(NativeZS407Bands.hint(162_025_000).contains("AIS 2"))
        XCTAssertTrue(NativeZS407Bands.hint(5_800_000_000).contains("Wi-Fi"))
        XCTAssertTrue(NativeZS407Bands.hint(5_400_000_000).contains("неизвестен"))
    }

    func testMeshtasticHypothesisOnlyWithinRUProfile() {
        for hz: Int64 in [868_700_000, 868_950_000, 869_200_000] {
            let hint = NativeZS407Bands.hint(hz)
            XCTAssertTrue(hint.contains("Возможные") && hint.contains("LoRa") && hint.contains("Meshtastic RU"))
        }
        for hz: Int64 in [868_699_999, 869_200_001] {
            XCTAssertFalse(NativeZS407Bands.hint(hz).contains("Meshtastic"))
        }
    }

    func testScaleCoversExactlyTheSameRangesAsSharedRussianGuide() throws {
        struct Plan: Decodable {
            struct Band: Decodable {
                let startHz: Int64
                let endHz: Int64
            }
            let items: [Band]
        }
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let data = try Data(contentsOf: root.appendingPathComponent("crates/ori-guard/src/band-plan-ru-v1.json"))
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let guide = try decoder.decode(Plan.self, from: data).items.map { $0.startHz...$0.endHz }
        let scale = NativeZS407Bands.spans(0, 6_000_000_000)
        XCTAssertTrue(zip(scale, scale.dropFirst()).allSatisfy { $0.stopHz <= $1.startHz })
        let projection = scale.map { $0.startHz...$0.stopHz }
        // Membership can only change on an edge or just beyond it.
        for range in guide + projection {
            for hz in [range.lowerBound - 1, range.lowerBound, range.upperBound, range.upperBound + 1] {
                let covered = guide.contains { $0.contains(hz) }
                XCTAssertEqual(covered, projection.contains { $0.contains(hz) }, "Hz=\(hz)")
                XCTAssertEqual(covered, NativeZS407Bands.hint(hz).hasPrefix("Возможные"), "Hz=\(hz)")
            }
        }
    }
}
