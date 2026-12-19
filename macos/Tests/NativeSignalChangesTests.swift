import XCTest
import SpektrKomandy
@testable import DvoynoyObzorSession

final class NativeSignalChangesTests: XCTestCase {
    private func makeSweep(id: String, levels: [Double], unit: String = "dBm", startHz: Int64 = 100_000_000) throws -> PlatformSweep {
        let freqs = levels.indices.map { startHz + Int64($0) * 10_000 }
        let dict: [String: Any] = [
            "id": id,
            "session_id": "s",
            "stream_id": "a",
            "interval": ["started_at": "2026-12-19T00:00:00Z", "ended_at": "2026-12-19T00:00:01Z"],
            "frequencies_hz": freqs,
            "levels": levels,
            "level_unit": unit,
        ]
        let data = try JSONSerialization.data(withJSONObject: dict)
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(PlatformSweep.self, from: data)
    }

    func testDetectsNewAndMissingAgainstPinnedReference() throws {
        let ref = try makeSweep(id: "ref", levels: [-95, -95, -95, -95, -95, -95, -62, -95])
        let cur = try makeSweep(id: "cur", levels: [-95, -95, -58, -95, -95, -95, -95, -95])
        let result = NativeSignalChanges.detect(selected: cur, history: [], reference: ref, threshold: 6)

        XCTAssertEqual(result.source, .reference)
        XCTAssertEqual(result.newCount, 1)
        XCTAssertEqual(result.missingCount, 1)
        XCTAssertEqual(result.changes.first?.kind, .new)
        XCTAssertEqual(result.changes.first?.frequencyHz, 100_020_000)
        XCTAssertEqual(result.changes.last?.kind, .missing)
        XCTAssertEqual(result.changes.last?.frequencyHz, 100_060_000)
        // Raw levels stay untouched.
        XCTAssertEqual(cur.levels[2], -58)
        XCTAssertEqual(ref.levels[6], -62)
    }

    func testDetectsNewAndMissingFromRollingHistoryAndRespectsSMeterOrientation() throws {
        let hist = try (0..<6).map { i in
            try makeSweep(id: "h-\(i)", levels: [90, 90, 90, 35, 90, 90], unit: "s_meter_count")
        }
        let cur = try makeSweep(id: "cur", levels: [90, 28, 90, 90, 90, 90], unit: "s_meter_count")
        let result = NativeSignalChanges.detect(selected: cur, history: hist, threshold: 15)

        XCTAssertEqual(result.source, .history)
        XCTAssertEqual(result.unit, "s_meter_count")
        XCTAssertEqual(result.newCount, 1)
        XCTAssertEqual(result.missingCount, 1)
        XCTAssertEqual(result.changes.first?.frequencyHz, 100_010_000)
        XCTAssertEqual(result.changes.last?.frequencyHz, 100_030_000)
    }

    func testClustersAdjacentBinsAndFormatsZoomLabels() throws {
        let base = [Double](repeating: -95, count: 120)
        let hist = try (0..<6).map { try makeSweep(id: "c-\($0)", levels: base) }
        var curLevels = base
        curLevels[40] = -70
        curLevels[41] = -52
        curLevels[42] = -71
        let cur = try makeSweep(id: "cur", levels: curLevels)
        let result = NativeSignalChanges.detect(selected: cur, history: hist, threshold: 6)

        XCTAssertEqual(result.newCount, 1)
        XCTAssertEqual(result.changes.first?.index, 41)
        XCTAssertEqual(NativeSignalChanges.zoomLabel(visible: 100...200, full: 100...200), "1×")
        XCTAssertEqual(NativeSignalChanges.zoomLabel(visible: 100...150, full: 100...200), "2×")
        XCTAssertEqual(NativeSignalChanges.zoomLabel(visible: 100...101, full: 100...300), "200×")
    }
}
