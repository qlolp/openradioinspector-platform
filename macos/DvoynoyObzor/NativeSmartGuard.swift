import Foundation
import SpektrKomandy

extension NativeZS407GuardFrame {
    func estimate(from start: Date, progress: Double) -> String? {
        let elapsed = time.timeIntervalSince(start)
        guard elapsed >= 3, progress > 0, progress < 1 else { return nil }
        let remaining = elapsed * (1 - progress) / progress
        guard remaining < 86_400 else { return nil }
        let seconds = max(1, Int(remaining.rounded()))
        return seconds < 60 ? "\(seconds) с" : "\(seconds / 60) мин \(seconds % 60) с"
    }
}

/// A priority visit is a separate measurement nested in the following survey
/// sweep. Never substitute that sweep's grid, timestamp or baseline.
struct NativeSmartEvidence {
    let grid: [Int64]
    let levels, reference: [Double]
    let endedAt: String
    let time: Date
    let index: Int
    let priority: Bool

    init(sweep: PlatformSweep, index: Int, time: Date, reference: [Double] = []) {
        grid = sweep.frequenciesHz
        levels = sweep.levels
        self.reference = reference
        self.index = index
        self.time = time
        endedAt = sweep.interval.endedAt
        priority = false
    }

    init?(priorityIn sweep: PlatformSweep, expectedTarget: Int? = nil, since: Date? = nil) {
        guard let settings = sweep.settings,
              settings["scan_step_hz"]?.zsInt == PlatformZS407Survey.fullRangeStepHz,
              settings["scan_total"]?.zsInt == 35, settings["scan_start_hz"]?.zsInt == 100_000,
              settings["scan_stop_hz"]?.zsInt == 6_000_000_000,
              case let .object(raw) = settings["priority_scan"],
              raw["level_unit"] == .string("dBm"),
              let target = raw["target_hz"]?.zsInt, (100_000...6_000_000_000).contains(target),
              expectedTarget == nil || expectedTarget == target,
              let window = raw["index"]?.zsInt, (0..<35).contains(window),
              window != settings["scan_index"]?.zsInt,
              case let .object(interval) = raw["interval"],
              case let .string(start) = interval["started_at"],
              case let .string(end) = interval["ended_at"],
              let begin = NativeSpectrumTimeline.date(start), let finish = NativeSpectrumTimeline.date(end),
              let next = NativeSpectrumTimeline.date(sweep.interval.startedAt),
              begin >= (since ?? .distantPast), finish >= begin, finish <= next,
              case let .array(xs) = raw["frequencies_hz"], case let .array(ys) = raw["levels"],
              case let .object(report) = settings["smart_guard"],
              case let .object(summary) = report["priority"],
              case let .string(stamp) = summary["ended_at"], NativeSpectrumTimeline.date(stamp) == finish,
              let measured = summary["hz"]?.zsHz, let value = summary["level_dbm"]?.zsNumber
        else { return nil }
        let step = PlatformZS407Survey.fullRangeStepHz
        let offset = window * (10_001 / 35) + min(window, 10_001 % 35)
        let count = 10_001 / 35 + (window < 10_001 % 35 ? 1 : 0)
        let frequencies = xs.compactMap(\.zsHz)
        let samples = ys.compactMap(\.zsNumber)
        guard xs.count == count, ys.count == count, frequencies.count == count, samples.count == count,
              frequencies.enumerated().allSatisfy({ $1 == Int64(100_000 + (offset + $0) * step) }),
              samples.allSatisfy({ (-400...200).contains($0) }),
              measured == Int64(100_000 + ((target - 100_000 + step / 2) / step) * step),
              let bin = frequencies.firstIndex(of: measured), abs(samples[bin] - value) < 0.0001 else { return nil }
        if let centers = summary["reference_dbm"] {
            guard case let .array(stored) = centers, stored.count == count else { return nil }
            reference = stored.compactMap(\.zsNumber)
            guard reference.count == count else { return nil }
        } else { reference = [] }
        grid = frequencies
        levels = samples
        index = window
        time = finish
        endedAt = end
        priority = true
    }

    func validates(_ change: PlatformZS407SmartChange) -> Bool {
        guard priority == change.priorityScan, let i = grid.firstIndex(of: change.hz) else { return false }
        return grid.contains(change.startHz) && grid.contains(change.stopHz)
            && abs(levels[i] - change.levelDbm) < 0.0001
    }

    static func journal(_ sweep: PlatformSweep, entry: PlatformZS407JournalPage.Entry,
                        priority: Bool) -> NativeSmartEvidence? {
        let payload = entry.payload
        guard PlatformExactID.same(sweep.id, payload.sweepId), PlatformExactID.same(sweep.streamId, payload.streamId),
              sweep.levelUnit == "dBm", let time = NativeSpectrumTimeline.date(sweep.interval.endedAt),
              time == NativeSpectrumTimeline.date(payload.endedAt),
              sweep.settings?["scan_pass"]?.zsInt == payload.pass,
              sweep.settings?["scan_index"]?.zsInt == payload.window - 1 else { return nil }
        let result: Self
        if priority {
            guard let nested = Self(priorityIn: sweep), nested.index + 1 == entry.priorityWindow,
                  let stamp = entry.priorityEndedAt, nested.time == NativeSpectrumTimeline.date(stamp) else { return nil }
            result = nested
        } else {
            result = Self(sweep: sweep, index: payload.window - 1, time: time)
        }
        if !entry.smartEvents.isEmpty {
            let matching = entry.smartEvents.filter { $0.priorityScan == priority }
            guard !matching.isEmpty, matching.allSatisfy({ result.validates($0) }) else { return nil }
        } else if priority { return nil }
        return result
    }
}

/// Compact summary of one frozen window. It can be recovered on the next
/// regular visit even if the first live snapshot was missed.
struct NativeSmartReferenceWindow {
    struct Peak: Identifiable {
        let id: Int64
        let level: Double
        let hits: Int
    }
    let lower, upper: Int64
    let unstable: Bool
    let peaks: [Peak]

    init?(_ raw: PlatformComparisonSetting?, grid: [Int64], reference: [Double], learn: Int, unstable: Bool) {
        guard case let .array(rows) = raw, let lo = grid.first, let hi = grid.last,
              grid.count == reference.count, rows.count <= (grid.count + 1) / 2 else { return nil }
        var previous = -2
        var list = [Peak]()
        for row in rows {
            guard case let .object(peak) = row, let index = peak["index"]?.zsInt,
                  grid.indices.contains(index), index > previous + 1, let n = peak["hits"]?.zsInt,
                  (1...learn).contains(n), n * 12 >= learn * 11 else { return nil }
            previous = index
            list.append(Peak(id: grid[index], level: reference[index], hits: n))
        }
        lower = lo
        upper = hi
        self.unstable = unstable
        peaks = unstable ? [] : list
    }
}

/// Presentation only. The core supplies every transition, hypothesis and decision.
struct NativeSmartReport {
    enum Phase: String { case learning, checking, armed, partial }
    struct Check {
        let hz: Int64
        let level, threshold: Double
        let exceeded, unstable: Bool
        let time: Date
    }
    let phase: Phase
    let site: String
    let reuse: Bool
    let completed, required, unstable: Int
    let windowUnstable: Bool
    let reference: [Double]
    let summary: NativeSmartReferenceWindow?
    let events: [PlatformZS407SmartChange]
    let check: Check?
    let secondary: NativeSmartEvidence?
    var ready: Bool { phase == .armed || phase == .partial }

    init?(_ raw: PlatformComparisonSetting, sweep: PlatformSweep, scope: NativeZS407GuardFrame.Scope,
          pass: Int, passes: Int, since: Date?) {
        guard case let .object(report) = raw, report["version"]?.zsInt == 1,
              case let .string(site) = report["site"], (1...64).contains(site.unicodeScalars.count),
              case let .boolean(reuse) = report["reuse"],
              case let .string(value) = report["phase"], let phase = Phase(rawValue: value),
              let required = report["required"]?.zsInt, required == (reuse ? 3 : scope.plan.learn),
              let completed = report["completed"]?.zsInt, completed == min(required, passes),
              let unstable = report["unstable"]?.zsInt, (0...scope.plan.windows).contains(unstable),
              case let .array(recorded) = report["reference_dbm"],
              case let .array(changes) = report["events"], changes.count <= 1024 else { return nil }
        if let monitor = scope.monitor {
            guard PlatformExactID.same(monitor.site, site), monitor.reuse == reuse else { return nil }
        }
        if completed < required {
            guard phase == (reuse ? .checking : .learning) else { return nil }
        } else {
            guard phase == .partial || (phase == .armed && unstable == 0) else { return nil }
        }
        reference = recorded.compactMap(\.zsNumber)
        guard reference.count == recorded.count, reference.count == sweep.levels.count ||
              (reference.isEmpty && phase == .learning) else { return nil }
        windowUnstable = report["window_unstable"] == .boolean(true)
        guard !windowUnstable || unstable > 0 else { return nil }
        summary = NativeSmartReferenceWindow(report["reference_peaks"], grid: sweep.frequenciesHz,
                                             reference: reference, learn: scope.plan.learn, unstable: windowUnstable)
        events = changes.compactMap { PlatformZS407SmartChange(raw: $0) }
        guard let end = NativeSpectrumTimeline.date(sweep.interval.endedAt),
              let index = sweep.settings?["scan_index"]?.zsInt else { return nil }
        let primary = NativeSmartEvidence(sweep: sweep, index: index, time: end)
        let extra = NativeSmartEvidence(priorityIn: sweep, expectedTarget: scope.monitor?.priorityHz, since: since)
        guard changes.count == events.count, events.allSatisfy({ change in
            let valid = change.priorityScan ? extra?.validates(change) == true : primary.validates(change)
            return valid && change.firstPass <= pass
        }) else { return nil }
        secondary = extra
        if case let .object(priority) = report["priority"] {
            // Older archives could contain the summary alone. Never use
            // that fallback to accept a corrupt or mismatched nested scan.
            if sweep.settings?["priority_scan"] != nil || priority["reference_dbm"] != nil {
                guard extra != nil else { return nil }
            }
            guard let hz = priority["hz"]?.zsHz, (scope.plan.startHz...scope.plan.stopHz).contains(Int(hz)),
                  let level = priority["level_dbm"]?.zsNumber, let threshold = priority["threshold_dbm"]?.zsNumber,
                  case let .boolean(exceeded) = priority["exceeded"],
                  case let .string(stamp) = priority["ended_at"],
                  let time = NativeSpectrumTimeline.date(stamp) else { return nil }
            check = .init(hz: hz, level: level, threshold: threshold, exceeded: exceeded,
                          unstable: priority["window_unstable"] == .boolean(true), time: time)
        } else { check = nil }
        self.phase = phase
        self.site = site
        self.reuse = reuse
        self.required = required
        self.completed = completed
        self.unstable = unstable
    }
}

struct NativeSmartAlert: Identifiable {
    let event: PlatformZS407SmartChange
    let frame: NativeZS407GuardFrame
    let evidence: NativeSmartEvidence

    init?(event: PlatformZS407SmartChange, frame: NativeZS407GuardFrame) {
        self.event = event
        self.frame = frame
        if event.priorityScan {
            guard let check = frame.smart?.secondary else { return nil }
            evidence = check
        } else {
            evidence = NativeSmartEvidence(sweep: frame.sweep, index: frame.index,
                                           time: frame.time, reference: frame.smart?.reference ?? [])
        }
    }
    var id: PlatformExactID { event.exactID }
    var rank: Int {
        if event.priority == .alarm { return 3 }
        if event.sound { return 2 }
        return event.priority == .review ? 1 : 0
    }
}

/// One live card per episode. Keep the latest evidence and pin a missed
/// escalation until reviewed, even if the condition subsequently clears.
struct NativeSmartEpisodes {
    struct Row: Identifiable {
        var alert: NativeSmartAlert
        var peak: NativeSmartAlert
        var accepted = false
        var id: PlatformExactID { alert.id }
        var importance: Int { accepted ? -1 : peak.rank }
        var reviewPeak: Bool { !accepted && peak.rank > alert.rank }
        var presented: NativeSmartAlert { reviewPeak ? peak : alert }
    }
    private(set) var rows: [Row] = []
    var pending: Int { rows.lazy.filter { $0.importance > 0 }.count }
    var first: Row? {
        rows.first { !$0.accepted }
    }

    private mutating func sort() {
        rows.sort {
            if $0.importance == $1.importance { return $0.alert.evidence.time > $1.alert.evidence.time }
            return $0.importance > $1.importance
        }
        // The separate journal has the complete transition history.
        if rows.count > 48 { rows.removeLast(rows.count - 48) }
    }

    mutating func acknowledge(_ alert: NativeSmartAlert) {
        guard let index = rows.firstIndex(where: { $0.id == alert.id }),
              rows[index].alert.frame.sweep.exactID == alert.frame.sweep.exactID else { return }
        rows[index].accepted = true
        sort()
    }

    mutating func accept(_ events: [PlatformZS407SmartChange], frame: NativeZS407GuardFrame) -> [NativeSmartAlert] {
        guard !events.isEmpty else { return [] }
        var sounds: [NativeSmartAlert] = []
        for event in events {
            guard let alert = NativeSmartAlert(event: event, frame: frame) else { continue }
            if let index = rows.firstIndex(where: { $0.id == alert.id }) {
                let escalated = alert.rank > rows[index].peak.rank
                if escalated {
                    rows[index].accepted = false
                    rows[index].peak = alert
                    if event.sound { sounds.append(alert) }
                }
                rows[index].alert = alert
            } else {
                if event.sound { sounds.append(alert) }
                rows.append(Row(alert: alert, peak: alert))
            }
        }
        sort()
        return sounds
    }
}
