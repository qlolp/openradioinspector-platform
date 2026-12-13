import Foundation
import SpektrKomandy

/// One bounded display snapshot. Frequency navigation does not change recorded
/// UTC intervals, so it must not parse and sort them again for every pan tick.
@MainActor
final class NativeSpectrumTimeCache {
    final class Snapshot {
        let window: ClosedRange<Date>
        let sweeps: [PlatformSweep]
        let timeline: NativeSpectrumTimeline
        init(window: ClosedRange<Date>, sweeps: [PlatformSweep]) {
            self.window = window; self.sweeps = sweeps
            timeline = NativeSpectrumTimeline(sweeps, window: window)
        }
    }
    private var previousSweeps: [PlatformSweep] = []
    private var previousSeconds: Double?
    private var previousEnd: Date?
    private var value: Snapshot?

    func snapshot(_ sweeps: [PlatformSweep], seconds: Double, end: Date?) -> Snapshot {
        if let value,
           previousSeconds == seconds,
           previousEnd == end,
           (!sweeps.isEmpty || end != nil),
           Self.sameSweeps(previousSweeps, sweeps) {
            return value
        }
        let anchor = end ?? (sweeps.isEmpty ? Date() : NativeSpectrumTimeline(sweeps).end)
        let window = NativeTimeWindow.range(end: anchor, seconds: seconds)
        let snapshot = Snapshot(window: window, sweeps: NativeTimeWindow.rows(sweeps, within: window))
        previousSweeps = sweeps
        previousSeconds = seconds
        previousEnd = end
        value = snapshot
        return snapshot
    }

    nonisolated static func sameSweep(_ a: PlatformSweep, _ b: PlatformSweep) -> Bool {
        guard a.frequenciesHz.count == b.frequenciesHz.count,
              a.levels.count == b.levels.count,
              a.id.utf8.elementsEqual(b.id.utf8),
              a.sessionId.utf8.elementsEqual(b.sessionId.utf8),
              a.streamId.utf8.elementsEqual(b.streamId.utf8),
              a.levelUnit.utf8.elementsEqual(b.levelUnit.utf8),
              a.interval == b.interval else { return false }
        let sameFreq = a.frequenciesHz.withUnsafeBufferPointer { ap in
            b.frequenciesHz.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        let sameLevels = a.levels.withUnsafeBufferPointer { ap in
            b.levels.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        guard (sameFreq || a.frequenciesHz == b.frequenciesHz),
              (sameLevels || a.levels == b.levels) else { return false }
        return sameSettings(a.settings, b.settings)
    }

    nonisolated static func sameSharedSweep(_ a: PlatformSweep, _ b: PlatformSweep) -> Bool {
        guard a.frequenciesHz.count == b.frequenciesHz.count,
              a.levels.count == b.levels.count,
              a.id.utf8.elementsEqual(b.id.utf8),
              a.sessionId.utf8.elementsEqual(b.sessionId.utf8),
              a.streamId.utf8.elementsEqual(b.streamId.utf8),
              a.levelUnit.utf8.elementsEqual(b.levelUnit.utf8),
              a.interval == b.interval else { return false }
        let sameFreq = a.frequenciesHz.withUnsafeBufferPointer { ap in
            b.frequenciesHz.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        guard sameFreq else { return false }
        let sameLevels = a.levels.withUnsafeBufferPointer { ap in
            b.levels.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        guard sameLevels else { return false }
        return sameSettings(a.settings, b.settings)
    }

    nonisolated private static func sameSettings(
        _ left: [String: PlatformComparisonSetting]?,
        _ right: [String: PlatformComparisonSetting]?
    ) -> Bool {
        switch (left, right) {
        case (nil, nil): return true
        case let (a?, b?):
            guard a.count == b.count else { return false }
            for (key, value) in a {
                guard let other = b[key], b.keys.contains(where: { $0.utf8.elementsEqual(key.utf8) }),
                      sameSettingValue(value, other) else { return false }
            }
            return true
        default: return false
        }
    }

    nonisolated private static func sameSettingValue(_ left: PlatformComparisonSetting, _ right: PlatformComparisonSetting) -> Bool {
        switch (left, right) {
        case let (.string(a), .string(b)): return a.utf8.elementsEqual(b.utf8)
        case let (.number(a), .number(b)): return a == b
        case let (.boolean(a), .boolean(b)): return a == b
        case (.null, .null): return true
        case let (.array(a), .array(b)): return a.count == b.count && zip(a, b).allSatisfy(sameSettingValue)
        case let (.object(a), .object(b)): return sameSettings(a, b)
        default: return false
        }
    }

    private static func sameSweeps(_ a: [PlatformSweep], _ b: [PlatformSweep]) -> Bool {
        guard a.count == b.count else { return false }
        for index in a.indices where !sameSweep(a[index], b[index]) { return false }
        return true
    }
}

/// Presentation-only inspection of saved bins. Never interpolates measured levels or per-bin time.
struct NativeSpectrumSample: Equatable {
    let sweep: PlatformSweep
    let bin: Int
    var frequency: Int64 { sweep.frequenciesHz[bin] }
    var level: Double { sweep.levels[bin] }
    var readout: String {
        MeasurementText.hertz(frequency) + " · " + MeasurementText.level(level, unit: sweep.levelUnit)
            + " · " + NativeSpectrumInspection.interval(sweep)
    }
}

/// A working connection or a running acquisition alone cannot establish that the
/// displayed spectrum is fresh. Offline inspection and a paused display take priority.
enum NativeSpectrumStatus: String {
    case archive = "ИСТОРИЯ"
    case paused = "ПАУЗА ПОКАЗА"
    case receiving = "ИДЁТ ПРИЁМ"
    case last = "ПОСЛЕДНИЕ ДАННЫЕ"
    case waiting = "ОЖИДАНИЕ ДАННЫХ"
    case empty = "НЕТ ДАННЫХ"

    init(history: Bool, paused: Bool, receiving: Bool, stale: Bool, hasSamples: Bool) {
        if history { self = .archive }
        else if paused { self = .paused }
        else if !hasSamples { self = receiving ? .waiting : .empty }
        else if stale || !receiving { self = .last }
        else { self = .receiving }
    }
}

struct NativeSpectrumTimeline {
    struct Row {
        let sweep: PlatformSweep
        let start: Date
        let end: Date
    }
    let rows: [Row]
    let start: Date
    let end: Date
    var duration: Double { max(0.001, end.timeIntervalSince(start)) }

    init(_ sweeps: [PlatformSweep], window: ClosedRange<Date>? = nil) {
        rows = sweeps.compactMap { sweep in
            guard let start = Self.date(sweep.interval.startedAt), let end = Self.date(sweep.interval.endedAt), end >= start else { return nil }
            return Row(sweep: sweep, start: start, end: end)
        }.sorted { $0.end < $1.end }
        start = window?.lowerBound ?? rows.map(\.start).min() ?? .distantPast
        end = window?.upperBound ?? rows.map(\.end).max() ?? .distantPast
    }

    func fraction(_ date: Date) -> Double { end.timeIntervalSince(date) / duration }
    func waterfallRect(for row: Row, in frame: CGRect) -> CGRect? {
        let top = frame.minY + max(0, fraction(row.end)) * frame.height
        let bottom = frame.minY + min(1, fraction(row.start)) * frame.height
        guard bottom > top else { return nil }
        return CGRect(x: frame.minX, y: top, width: frame.width, height: bottom - top)
    }
    func row(at fraction: Double) -> Row? {
        guard (0...1).contains(fraction) else { return nil }
        let date = end.addingTimeInterval(-fraction * duration)
        // A point in an acquisition gap has no measurement. Newest wins for overlapping intervals.
        return rows.reversed().first { date >= $0.start && date <= $0.end }
    }
    static func date(_ value: String) -> Date? {
        if let exact=try? PlatformTimestamp(value) {
            return Date(timeIntervalSince1970:Double(exact.utcMicroseconds)/1_000_000)
        }
        if let date = try? Date.ISO8601FormatStyle(includingFractionalSeconds: true).parse(value) {
            return date
        }
        return try? Date.ISO8601FormatStyle().parse(value)
    }
    // DateFormatter supports concurrent formatting; configuration is immutable
    // after construction. Do not rebuild its ICU calendar for each axis label.
    private static let utcFormatter: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "HH:mm:ss.SSS"
        return formatter
    }()
    static func utc(_ date: Date) -> String {
        utcFormatter.string(from: date)
    }
}

enum NativeSpectrumInspection {
    static func selectedSweep(_ id: PlatformExactID?, in sweeps: [PlatformSweep]) -> PlatformSweep? {
        guard let id else { return sweeps.last }
        return sweeps.first { $0.exactID == id } ?? sweeps.last
    }

    static func visibleBins(in sweep: PlatformSweep, range: ClosedRange<Double>) -> Range<Int> {
        guard let first = sweep.frequenciesHz.firstIndex(where: { range.contains(Double($0)) }),
              let last = sweep.frequenciesHz.lastIndex(where: { range.contains(Double($0)) }) else {
            return 0..<0
        }
        return first..<(last + 1)
    }

    static func nearestBin(_ frequency: Double, in sweep: PlatformSweep) -> Int? {
        guard frequency.isFinite, !sweep.frequenciesHz.isEmpty else { return nil }
        return sweep.frequenciesHz.indices.min { abs(Double(sweep.frequenciesHz[$0]) - frequency) < abs(Double(sweep.frequenciesHz[$1]) - frequency) }
    }
    static func peaks(in sweep: PlatformSweep, range: ClosedRange<Double>, limit: Int = 3) -> [Int] {
        let values = sweep.levels
        let candidates = values.indices.filter { i in
            range.contains(Double(sweep.frequenciesHz[i])) &&
            (i == 0 || values[i] > values[i - 1]) &&
            (i == values.count - 1 || values[i] >= values[i + 1])
        }.sorted { values[$0] == values[$1] ? $0 < $1 : values[$0] > values[$1] }
        var selected: [Int] = []
        for i in candidates where selected.allSatisfy({ abs($0 - i) >= 3 }) {
            if selected.count >= limit { break }
            selected.append(i)
        }
        return selected
    }
    static func frequency(_ hz: Double) -> String { String(format: "%.3f МГц", hz / 1_000_000) }
    static func interval(_ sweep: PlatformSweep) -> String {
        let start = MeasurementText.utc(sweep.interval.startedAt)
        let end = MeasurementText.utc(sweep.interval.endedAt)
        guard start.hasSuffix("Z"), end.hasSuffix("Z") else { return "Время неизвестно" }
        let firstDay = start.prefix(10)
        let endDay = end.prefix(10)
        let firstTime = start.dropFirst(11).dropLast()
        let endTime = end.dropFirst(11).dropLast()
        return "\(firstDay) \(firstTime)–\(firstDay == endDay ? "" : String(endDay) + " ")\(endTime) UTC"
    }
    static func delta(_ a: NativeSpectrumSample, _ b: NativeSpectrumSample) -> String {
        let dt = NativeSpectrumTimeline.date(b.sweep.interval.endedAt).flatMap { end in
            NativeSpectrumTimeline.date(a.sweep.interval.endedAt).map { end.timeIntervalSince($0) }
        }
        return String(format: "Δf %+.3f кГц · ΔL %+.1f дБ", Double(b.frequency - a.frequency) / 1000, b.level - a.level)
            + (dt.map { String(format: " · Δt %+.3f с (концы свипов)", $0) } ?? "")
    }
}
