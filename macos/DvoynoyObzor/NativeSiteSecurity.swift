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

/// Fail-closed Phase 4 capability interpreter over `/api/v1/capabilities`.
/// Cryptographic decryption is never claimed.
struct NativeDecodeCapabilities: Equatable, Sendable {
    let afEvidenceExport: Bool
    let verifiedReceiverReadback: Bool
    let analogAudioInputs: Bool
    let remoteAudioStream: Bool
    let advertisedDigitalStandards: [String]
    let cryptoDecryptionSupported: Bool = false

    init(capabilities: MonitoringValue) {
        let features = capabilities["features"]
        afEvidenceExport = features["audio_evidence_export"].bool == true
        verifiedReceiverReadback = features["ardv1_rx_readback"].bool == true
        analogAudioInputs = features["analog_audio_inputs"].bool == true
        remoteAudioStream = features["remote_audio_stream"].bool == true
        var standards: [String] = []
        if case .object(let dict) = features {
            let prefix = "digital_decoder_"
            for (key, value) in dict where key.hasPrefix(prefix) && value.bool == true {
                let raw = String(key.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                let valid = !raw.isEmpty && raw.utf8.count <= 32 && raw.utf8.allSatisfy {
                    (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 95 || $0 == 45
                }
                if valid {
                    standards.append(raw.uppercased())
                }
            }
        }
        standards.sort()
        advertisedDigitalStandards = standards
    }
}

struct NativeWifiChannelMatch: Equatable, Sendable {
    let channel: Int
    let band: String
    let centerHz: Int64
    let offsetHz: Int64
}

struct NativeWifiInventoryEntry: Equatable, Sendable {
    let bssid: String
    let ssid: String
    let channel: Int
    let frequencyHz: Int64
    let reportedRSSIDbm: Double?
    let encryption: String
    let authorized: Bool
    let observedAt: String?
}

enum NativeWifiInventoryError: LocalizedError, Equatable, Sendable {
    case invalidBSSID
    case unsupportedChannel
    case invalidRSSI
    case invalidJSON
    case limitExceeded

    var errorDescription: String? {
        switch self {
        case .invalidBSSID: "Некорректный BSSID Wi-Fi (ожидается AA:BB:CC:DD:EE:FF)"
        case .unsupportedChannel: "Неподдерживаемый канал Wi-Fi 2,4 / 5 ГГц"
        case .invalidRSSI: "Некорректный уровень RSSI Wi-Fi"
        case .invalidJSON: "Ожидался формат ori.wifi-inventory.v1 или массив сетей Wi-Fi"
        case .limitExceeded: "Инвентарь Wi-Fi превышает 256 сетей"
        }
    }
}

/// Separate optional 2.4 / 5 GHz Wi-Fi site inventory helper aligned with `radioinspector/wifi.py`
/// and `clients/web/src/wifi-inventory.ts`. Uncalibrated Wi-Fi adapter RSSI is never mixed with Guard dBm.
enum NativeWifiInventory {
    static let maxEntries = 256

    private static let channels: [Int: Int64] = {
        var map: [Int: Int64] = [:]
        for ch in 1...13 {
            map[ch] = 2_407_000_000 + Int64(ch) * 5_000_000
        }
        map[14] = 2_484_000_000
        for ch in stride(from: 32, through: 176, by: 2) {
            map[ch] = 5_000_000_000 + Int64(ch) * 5_000_000
        }
        map[177] = 5_885_000_000
        return map
    }()

    static func frequencyHz(forChannel channel: Int) -> Int64? {
        channels[channel]
    }

    static func matchingChannels(frequencyHz: Int64, halfWidthHz: Int64 = 10_000_000) -> [NativeWifiChannelMatch] {
        guard frequencyHz > 0, halfWidthHz >= 0 else { return [] }
        var matches: [NativeWifiChannelMatch] = []
        for (channel, center) in channels {
            let offset = frequencyHz - center
            if abs(offset) <= halfWidthHz {
                matches.append(
                    NativeWifiChannelMatch(
                        channel: channel,
                        band: channel <= 14 ? "2.4 GHz" : "5 GHz",
                        centerHz: center,
                        offsetHz: offset
                    )
                )
            }
        }
        matches.sort {
            let lhs = abs($0.offsetHz), rhs = abs($1.offsetHz)
            return lhs == rhs ? $0.channel < $1.channel : lhs < rhs
        }
        return matches
    }

    static func normalizeBSSID(_ input: String) -> String? {
        let normalized = input.trimmingCharacters(in: .whitespacesAndNewlines)
            .uppercased()
            .replacingOccurrences(of: "-", with: ":")
        let parts = normalized.split(separator: ":", omittingEmptySubsequences: false)
        guard parts.count == 6 else { return nil }
        for part in parts {
            guard part.utf8.count == 2,
                  part.utf8.allSatisfy({ (48...57).contains($0) || (65...70).contains($0) }) else {
                return nil
            }
        }
        return normalized
    }

    static func createEntry(
        bssid: String,
        ssid: String = "",
        channel: Int,
        reportedRSSIDbm: Double? = nil,
        encryption: String = "",
        authorized: Bool = false,
        observedAt: String? = nil
    ) throws -> NativeWifiInventoryEntry {
        guard let cleanBSSID = normalizeBSSID(bssid) else {
            throw NativeWifiInventoryError.invalidBSSID
        }
        guard let frequency = frequencyHz(forChannel: channel) else {
            throw NativeWifiInventoryError.unsupportedChannel
        }
        if let rssi = reportedRSSIDbm {
            guard rssi.isFinite, (-130.0...10.0).contains(rssi) else {
                throw NativeWifiInventoryError.invalidRSSI
            }
        }
        let cleanSSID = String(ssid.trimmingCharacters(in: .whitespacesAndNewlines).prefix(64))
        let cleanEnc = String(encryption.trimmingCharacters(in: .whitespacesAndNewlines).prefix(40))
        let cleanObserved: String? = {
            guard let raw = observedAt?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
                return nil
            }
            return String(raw.prefix(64))
        }()
        return NativeWifiInventoryEntry(
            bssid: cleanBSSID,
            ssid: cleanSSID,
            channel: channel,
            frequencyHz: frequency,
            reportedRSSIDbm: reportedRSSIDbm,
            encryption: cleanEnc,
            authorized: authorized,
            observedAt: cleanObserved
        )
    }

    static func parseImport(_ jsonText: String) throws -> [NativeWifiInventoryEntry] {
        guard let data = jsonText.data(using: .utf8),
              let parsed = try? JSONSerialization.jsonObject(with: data) else {
            throw NativeWifiInventoryError.invalidJSON
        }
        let rawItems: [Any]
        if let array = parsed as? [Any] {
            rawItems = array
        } else if let dict = parsed as? [String: Any],
                  dict["schema"] as? String == "ori.wifi-inventory.v1",
                  let array = dict["networks"] as? [Any] {
            rawItems = array
        } else {
            throw NativeWifiInventoryError.invalidJSON
        }
        guard rawItems.count <= maxEntries else {
            throw NativeWifiInventoryError.limitExceeded
        }
        var orderedKeys: [String] = []
        var byBSSID: [String: NativeWifiInventoryEntry] = [:]
        for item in rawItems {
            guard let row = item as? [String: Any] else {
                throw NativeWifiInventoryError.invalidJSON
            }
            let bssid = row["bssid"] as? String ?? ""
            let ssid = row["ssid"] as? String ?? ""
            let channel: Int
            if let intVal = row["channel"] as? Int {
                channel = intVal
            } else if let num = row["channel"] as? NSNumber {
                channel = num.intValue
            } else {
                throw NativeWifiInventoryError.unsupportedChannel
            }
            let rssiValue = row["reported_rssi_dbm"] ?? row["level_dbm"]
            let rssi: Double?
            if rssiValue == nil || rssiValue is NSNull {
                rssi = nil
            } else if let number = rssiValue as? NSNumber {
                rssi = number.doubleValue
            } else {
                throw NativeWifiInventoryError.invalidRSSI
            }
            let entry = try createEntry(
                bssid: bssid,
                ssid: ssid,
                channel: channel,
                reportedRSSIDbm: rssi,
                encryption: row["encryption"] as? String ?? "",
                authorized: (row["authorized"] as? Bool) == true,
                observedAt: row["observed_at"] as? String
            )
            if byBSSID[entry.bssid] == nil {
                orderedKeys.append(entry.bssid)
            }
            byBSSID[entry.bssid] = entry
        }
        return orderedKeys.compactMap { byBSSID[$0] }
    }

    static func exportJSON(
        entries: [NativeWifiInventoryEntry],
        projectID: String,
        site: String,
        exportedAtUTC: String
    ) throws -> Data {
        let networks: [[String: Any]] = entries.map { item in
            [
                "bssid": item.bssid,
                "ssid": item.ssid,
                "channel": item.channel,
                "frequency_hz": item.frequencyHz,
                "reported_rssi_dbm": item.reportedRSSIDbm ?? NSNull(),
                "encryption": item.encryption,
                "authorized": item.authorized,
                "observed_at": item.observedAt ?? NSNull()
            ]
        }
        let root: [String: Any] = [
            "schema": "ori.wifi-inventory.v1",
            "exported_at_utc": exportedAtUTC,
            "project_id": projectID.isEmpty ? NSNull() : projectID,
            "site": site.isEmpty ? NSNull() : site,
            "calibration": "uncalibrated_adapter_rssi",
            "guard_dbm_mixed": false,
            "networks": networks,
            "notice": "Separate optional 2.4/5 GHz Wi-Fi inventory. Adapter RSSI values are uncalibrated and are never mixed with Guard spectrum analyzer dBm baselines or thresholds."
        ]
        return try JSONSerialization.data(withJSONObject: root, options: [.prettyPrinted, .sortedKeys])
    }
}
