import Foundation
import SpektrKomandy

/// Operator-facing site RF control priority aligned with `clients/web/src/signal-id.ts`.
/// Never produces an automatic implant or legality verdict.
enum NativeSiteAlertPriority: String, Equatable, Sendable {
    case unauthorized = "unauthorized"
    case authorizedChange = "authorized_change"
    case reviewed = "reviewed"
    case other = "other"

    static func classify(_ event: MonitoringValue) -> Self {
        let disposition = event["disposition"].text
        if !disposition.isEmpty && disposition != "unreviewed" {
            return .reviewed
        }
        let kind = event["kind"].text
        if kind == "authorized_changed" {
            return .authorizedChange
        }
        if ["persistent", "impulse", "broadband_change", "dense_change"].contains(kind) {
            return .unauthorized
        }
        return .other
    }

    var title: String {
        switch self {
        case .unauthorized: "Подозрение на неразрешённый на объекте"
        case .authorizedChange: "Изменение разрешённого"
        case .reviewed: "Рассмотрено"
        case .other: "Прочее срабатывание"
        }
    }
}

enum NativeSignalWorkbench {
    static let dispositionChecklist: [String] = [
        "Сопоставить пиковый уровень и устойчивость по исходным свипам",
        "Прослушать AF-запись, если тракт приёмника настроен",
        "Зафиксировать наблюдение в журнале или на схеме объекта",
        "Выбрать решение: разрешённый, исследовать или ложное срабатывание"
    ]

    /// Stable operator passport key `scope|center_frequency_hz|unit|bandwidth_hz`
    /// matching `signalPassportId` in `clients/web/src/signal-id.ts`.
    static func passportID(for event: MonitoringValue, fallbackProjectID: String = "") -> String {
        let start = event["start_frequency_hz"].integer ?? 0
        let end = event["end_frequency_hz"].integer ?? 0
        let bandwidth = max(Int64(0), end - start)
        let unit = event["level_unit"].text.isEmpty ? "dBm" : event["level_unit"].text
        let runSession = event["run_session_id"].text
        let project = event["project_id"].text.isEmpty ? fallbackProjectID : event["project_id"].text
        let scope = runSession.isEmpty ? project : runSession
        let center = event["center_frequency_hz"].integer.map(String.init) ?? event["center_frequency_hz"].scalar
        return [scope, center, unit, String(bandwidth)].joined(separator: "|")
    }

    /// Builds a validated `allowed` rule payload centered on the event with `watch_changes: true`.
    static func allowedRuleBody(for event: MonitoringValue, customName: String? = nil) -> [String: MonitoringValue]? {
        guard let center = event["center_frequency_hz"].integer,
              let start = event["start_frequency_hz"].integer,
              let end = event["end_frequency_hz"].integer,
              start <= end, center >= 0, center <= 20_000_000_000 else {
            return nil
        }
        let halfSpan = max(Int64(1_000), (end - start) / 2)
        let ruleStart = max(Int64(0), center - halfSpan)
        let ruleEnd = min(Int64(20_000_000_000), center + halfSpan)
        guard ruleStart <= ruleEnd else { return nil }
        let fallbackName = "Разрешено · \(NativeAnalyzerDraft.mhz(center)) МГц"
        let trimmed = customName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let title = String((trimmed.isEmpty ? fallbackName : trimmed).prefix(200))
        return [
            "name": .string(title),
            "start_hz": .integer(ruleStart),
            "end_hz": .integer(ruleEnd),
            "watch_changes": .boolean(true)
        ]
    }

    static func eventCardJSON(
        for event: MonitoringValue,
        fallbackProjectID: String = "",
        exportedAtUTC: String
    ) throws -> Data {
        let projectID = event["project_id"].text.isEmpty ? fallbackProjectID : event["project_id"].text
        let comment = event["operator_comment"].text
        let analysisState = event["analysis"]["state"].text
        let decodedMode = event["analysis"]["decoded_mode"].text
        let audioID = event["analysis"]["audio"]["id"].text
        let unit = event["level_unit"].text.isEmpty ? "dBm" : event["level_unit"].text

        let eventObject: [String: Any] = [
            "id": event["id"].text,
            "project_id": projectID,
            "kind": event["kind"].text,
            "state": event["state"].text,
            "disposition": event["disposition"].text.isEmpty ? "unreviewed" : event["disposition"].text,
            "operator_comment": comment.isEmpty ? NSNull() : comment,
            "first_seen": event["first_seen"].text,
            "last_seen": event["last_seen"].text,
            "center_frequency_hz": event["center_frequency_hz"].integer ?? 0,
            "start_frequency_hz": event["start_frequency_hz"].integer ?? 0,
            "end_frequency_hz": event["end_frequency_hz"].integer ?? 0,
            "peak_level": event["peak_level"].double ?? 0,
            "level_unit": unit,
            "source_count": event["source_count"].integer ?? 0,
            "analysis_state": analysisState.isEmpty ? NSNull() : analysisState,
            "decoded_mode": decodedMode.isEmpty ? NSNull() : decodedMode,
            "audio_id": audioID.isEmpty ? NSNull() : audioID
        ]

        let root: [String: Any] = [
            "schema": "ori.event-card.v1",
            "exported_at_utc": exportedAtUTC,
            "passport_id": passportID(for: event, fallbackProjectID: fallbackProjectID),
            "site_priority": NativeSiteAlertPriority.classify(event).rawValue,
            "event": eventObject,
            "notice": "Operator review is required. This card is not an automatic implant or legality verdict."
        ]
        return try JSONSerialization.data(withJSONObject: root, options: [.prettyPrinted, .sortedKeys])
    }
}

struct NativeShiftJournalSummary: Equatable, Sendable {
    let unauthorizedOpen: Int
    let unreviewed: Int
    let authorizedChanged: Int
    let investigated: Int
    let falsePositive: Int
    let coverageGaps: Int
    let overdueBands: [String]
    let total: Int

    static func isCoverageGap(_ row: NativeBandCoverage) -> Bool {
        row.report["deadline_missed"].bool == true ||
            ["overdue", "stale", "gap", "coverage_lost"].contains(row.report["state"].text)
    }

    init(events: [MonitoringValue], coverageRows: [NativeBandCoverage] = []) {
        var unauthorizedOpen = 0
        var unreviewed = 0
        var authorizedChanged = 0
        var investigated = 0
        var falsePositive = 0
        for event in events {
            let disposition = event["disposition"].text
            if disposition.isEmpty || disposition == "unreviewed" { unreviewed += 1 }
            if disposition == "investigate" { investigated += 1 }
            if disposition == "false_positive" { falsePositive += 1 }
            if event["kind"].text == "authorized_changed" { authorizedChanged += 1 }
            if NativeSiteAlertPriority.classify(event) == .unauthorized { unauthorizedOpen += 1 }
        }
        let overdue = coverageRows.filter(Self.isCoverageGap).map { row in
            let name = row.band["name"].text
            return name.isEmpty ? row.band["id"].text : name
        }
        self.unauthorizedOpen = unauthorizedOpen
        self.unreviewed = unreviewed
        self.authorizedChanged = authorizedChanged
        self.investigated = investigated
        self.falsePositive = falsePositive
        self.coverageGaps = overdue.count
        self.overdueBands = overdue
        self.total = events.count
    }

    func exportJSON(
        projectID: String,
        projectName: String,
        site: String,
        exportedAtUTC: String
    ) throws -> Data {
        let summaryObject: [String: Any] = [
            "unauthorized_open": unauthorizedOpen,
            "unreviewed": unreviewed,
            "authorized_changed": authorizedChanged,
            "investigated": investigated,
            "false_positive": falsePositive,
            "coverage_gaps": coverageGaps,
            "overdue_bands": overdueBands,
            "total": total
        ]
        let root: [String: Any] = [
            "schema": "ori.shift-journal.v1",
            "exported_at_utc": exportedAtUTC,
            "project_id": projectID.isEmpty ? NSNull() : projectID,
            "project_name": projectName.isEmpty ? NSNull() : projectName,
            "site": site.isEmpty ? NSNull() : site,
            "summary": summaryObject,
            "notice": "A coverage gap is not silence. Operator review is required; this journal is not an automatic implant or legality verdict."
        ]
        return try JSONSerialization.data(withJSONObject: root, options: [.prettyPrinted, .sortedKeys])
    }
}

enum NativeWalkthroughTemplate {
    static func planTitle(site: String) -> String {
        let trimmed = site.trimmingCharacters(in: .whitespacesAndNewlines)
        let title = trimmed.isEmpty ? "Обход помещений" : "Обход помещений · \(trimmed)"
        return String(title.prefix(200))
    }

    /// Validated 10 kHz gridded tinySA walkthrough windows (<= 1.3 GHz) without proximity claims.
    static func tinySADrafts() -> [ScanBandDraft] {
        func band(id: String, name: String, start: String, stop: String, points: String) -> ScanBandDraft {
            var draft = ScanBandDraft()
            draft.id = id
            draft.name = name
            draft.start = start
            draft.stop = stop
            draft.points = points
            draft.rbw = "10000"
            draft.revisit = "30"
            draft.usesGrid = true
            return draft
        }
        return [
            band(id: "walk_vhf", name: "VHF walk", start: "100000000", stop: "108000000", points: "801"),
            band(id: "walk_uhf_433", name: "UHF 433 walk", start: "430000000", stop: "440000000", points: "1001"),
            band(id: "walk_srd_868", name: "SRD 868 walk", start: "863000000", stop: "870000000", points: "701")
        ]
    }
}
