import Foundation
import SpektrKomandy

enum NativeSignalChangeKind: Equatable, Sendable {
    case new
    case missing
}

struct NativeSignalChange: Equatable, Identifiable, Sendable {
    let kind: NativeSignalChangeKind
    let frequencyHz: Int64
    let index: Int
    let level: Double
    let baselineLevel: Double
    let delta: Double
    let unit: String
    let fromReference: Bool

    var id: String { "\(kind == .new ? "new" : "missing")-\(frequencyHz)" }
}

struct NativeSignalChangesSummary: Equatable, Sendable {
    enum Source: Equatable, Sendable {
        case reference
        case history
        case none
    }

    let source: Source
    let threshold: Double
    let unit: String
    let changes: [NativeSignalChange]
    let newCount: Int
    let missingCount: Int

    static let empty = NativeSignalChangesSummary(
        source: .none,
        threshold: 6,
        unit: "dBm",
        changes: [],
        newCount: 0,
        missingCount: 0
    )
}

/// Display-only detection of newly appeared and disappeared signals.
/// Original sweep arrays and units are never modified or converted.
enum NativeSignalChanges {
    static let defaultThresholdDB: Double = 6
    static let defaultThresholdSMeter: Double = 15

    private static func median(_ values: [Double]) -> Double {
        let sorted = values.sorted()
        let mid = sorted.count / 2
        if sorted.count % 2 == 1 { return sorted[mid] }
        return (sorted[mid - 1] + sorted[mid]) / 2
    }

    private static func noiseFloor(_ levels: [Double], lowerIsStronger: Bool) -> Double {
        guard !levels.isEmpty else { return 0 }
        let step = max(1, levels.count / 256)
        var sample: [Double] = []
        sample.reserveCapacity(min(levels.count, 256))
        var i = 0
        while i < levels.count {
            if levels[i].isFinite { sample.append(levels[i]) }
            i += step
        }
        guard !sample.isEmpty else { return 0 }
        sample.sort()
        let idx = lowerIsStronger
            ? min(sample.count - 1, Int(Double(sample.count) * 0.75))
            : Int(Double(sample.count) * 0.25)
        return sample[idx]
    }

    private static func cluster(_ raw: [NativeSignalChange], minSpacingHz: Int64) -> [NativeSignalChange] {
        guard raw.count > 1 else { return raw }
        let sorted = raw.sorted { $0.frequencyHz < $1.frequencyHz }
        var out: [NativeSignalChange] = []
        for item in sorted {
            if let prev = out.last,
               prev.kind == item.kind,
               abs(item.frequencyHz - prev.frequencyHz) <= minSpacingHz {
                if abs(item.delta) > abs(prev.delta) {
                    out[out.count - 1] = item
                }
            } else {
                out.append(item)
            }
        }
        return out
    }

    static func detect(
        selected: PlatformSweep?,
        history: [PlatformSweep],
        reference: PlatformSweep? = nil,
        threshold: Double? = nil,
        maxMarkers: Int = 16
    ) -> NativeSignalChangesSummary {
        guard let selected,
              selected.levels.count >= 2,
              selected.frequenciesHz.count == selected.levels.count else {
            return .empty
        }
        let unit = selected.levelUnit
        let lowerIsStronger = unit == "s_meter_count"
        let activeThreshold: Double
        if let threshold, threshold.isFinite, threshold > 0 {
            activeThreshold = threshold
        } else {
            activeThreshold = lowerIsStronger ? defaultThresholdSMeter : defaultThresholdDB
        }

        let baselineLevels: [Double]
        let source: NativeSignalChangesSummary.Source
        if let reference,
           reference.streamId == selected.streamId,
           reference.levelUnit == unit,
           reference.frequenciesHz == selected.frequenciesHz,
           reference.levels.count == selected.levels.count {
            baselineLevels = reference.levels
            source = .reference
        } else {
            let compatible = history.filter {
                $0.exactID != selected.exactID &&
                $0.streamId == selected.streamId &&
                $0.levelUnit == unit &&
                $0.levels.count == selected.levels.count &&
                $0.frequenciesHz.first == selected.frequenciesHz.first &&
                $0.frequenciesHz.last == selected.frequenciesHz.last
            }
            guard compatible.count >= 3 else {
                return NativeSignalChangesSummary(
                    source: .none,
                    threshold: activeThreshold,
                    unit: unit,
                    changes: [],
                    newCount: 0,
                    missingCount: 0
                )
            }
            let olderCount = min(16, max(2, compatible.count / 2))
            let referenceRows = Array(compatible.prefix(olderCount))
            var scratch = [Double](repeating: 0, count: referenceRows.count)
            var medians = [Double](repeating: 0, count: selected.levels.count)
            for i in 0..<selected.levels.count {
                for r in 0..<referenceRows.count {
                    scratch[r] = referenceRows[r].levels[i]
                }
                medians[i] = median(scratch)
            }
            baselineLevels = medians
            source = .history
        }

        let floor = noiseFloor(baselineLevels, lowerIsStronger: lowerIsStronger)
        let spanHz = (selected.frequenciesHz.last ?? 0) - (selected.frequenciesHz.first ?? 0)
        let minSpacingHz = max(1, spanHz / 80)
        var raw: [NativeSignalChange] = []

        for i in 0..<selected.levels.count {
            let cur = selected.levels[i]
            let base = baselineLevels[i]
            guard cur.isFinite, base.isFinite else { continue }
            let gain = lowerIsStronger ? (base - cur) : (cur - base)
            let baseAboveFloor = lowerIsStronger ? (floor - base) : (base - floor)
            if gain >= activeThreshold {
                raw.append(NativeSignalChange(
                    kind: .new,
                    frequencyHz: selected.frequenciesHz[i],
                    index: i,
                    level: cur,
                    baselineLevel: base,
                    delta: cur - base,
                    unit: unit,
                    fromReference: source == .reference
                ))
            } else if baseAboveFloor >= activeThreshold && gain <= -activeThreshold {
                raw.append(NativeSignalChange(
                    kind: .missing,
                    frequencyHz: selected.frequenciesHz[i],
                    index: i,
                    level: cur,
                    baselineLevel: base,
                    delta: cur - base,
                    unit: unit,
                    fromReference: source == .reference
                ))
            }
        }

        let limited = cluster(raw, minSpacingHz: minSpacingHz)
            .sorted { abs($0.delta) > abs($1.delta) }
            .prefix(maxMarkers)
            .sorted { $0.frequencyHz < $1.frequencyHz }
        let items = Array(limited)
        return NativeSignalChangesSummary(
            source: source,
            threshold: activeThreshold,
            unit: unit,
            changes: items,
            newCount: items.filter { $0.kind == .new }.count,
            missingCount: items.filter { $0.kind == .missing }.count
        )
    }

    static func zoomLabel(visible: ClosedRange<Double>, full: ClosedRange<Double>) -> String {
        let fullSpan = max(1, full.upperBound - full.lowerBound)
        let viewSpan = max(1, visible.upperBound - visible.lowerBound)
        let factor = fullSpan / viewSpan
        if factor < 1.05 { return "1×" }
        if factor >= 100 { return "\(Int(factor.rounded()))×" }
        let rounded = String(format: "%.1f", factor)
        return (rounded.hasSuffix(".0") ? String(rounded.dropLast(2)) : rounded) + "×"
    }
}
