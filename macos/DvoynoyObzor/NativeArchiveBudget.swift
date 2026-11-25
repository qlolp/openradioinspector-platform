import SwiftUI
import SpektrKomandy

/// Show the core's projection for the active project run, including missing source rates.
struct NativeArchiveBudget: View {
    let report: MonitoringValue
    let sessionID: String

    var body: some View {
        let budget = report["budget_30d"]
        VStack(alignment: .leading, spacing: 3) {
            if !sessionID.isEmpty, PlatformExactID.same(budget["session_id"].text, sessionID),
               budget["target_days"].integer == 30 {
                Text(summary(budget)).font(.callout)
                    .foregroundStyle(budget["status"].text == "shortfall" ? Color.orange : Color.primary)
                    .accessibilityIdentifier("archive.budget-30d")
                DisclosureGroup("Расчёт по измерениям") {
                    VStack(alignment: .leading, spacing: 3) {
                        ForEach(Array(budget["sources"].items.enumerated()), id: \.offset) { _, source in
                            let name = source["kind"].text == "ardv1" ? "AR-DV1" : "Анализатор"
                            Text("\(name) · \(source["level_unit"].text) · \(source["sample_count"].scalar) измерений · \(bytes(source["bytes_per_day"]))/сут")
                        }
                        Text("Всего \(bytes(budget["bytes_per_day"]))/сут · доступно суток с резервами \(budget["available_days"].scalar)")
                        Text("БД \(bytes(report["capacity"]["database_bytes"])) · WAL \(bytes(report["wal_bytes"])) · пик WAL \(bytes(budget["wal_peak_bytes"]))")
                        Text("Резерв WAL \(bytes(budget["wal_reserve_bytes"])) · свободный остаток \(bytes(budget["minimum_free_bytes"]))")
                        Text("Резерв копии \(bytes(budget["backup_reserve_bytes"])) · проверки восстановления \(bytes(budget["restore_reserve_bytes"]))")
                        Text("Требуется \(bytes(budget["required_free_bytes"])) · свободно на томе \(bytes(report["filesystem_free_bytes"]))")
                        if budget["status"].text == "shortfall" {
                            Text("Дефицит на томе \(bytes(budget["filesystem_shortfall_bytes"])) · по квоте \(bytes(budget["quota_shortfall_bytes"]))")
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }.font(.caption)
            } else {
                Text("Архив на 30 суток · оценка этого профиля пока недоступна").font(.callout)
                    .accessibilityIdentifier("archive.budget-30d")
            }
        }.monospacedDigit().textSelection(.enabled)
    }

    private func summary(_ budget: MonitoringValue) -> String {
        switch budget["status"].text {
        case "shortfall": return "Архив на 30 суток · не хватает \(bytes(budget["shortfall_bytes"]))"
        case "sufficient": return "Архив на 30 суток · места достаточно при измеренном темпе записи"
        default: return "Архив на 30 суток · недостаточно измерений или сведений о томе"
        }
    }

    private func bytes(_ value: MonitoringValue) -> String {
        guard let count = value.unsignedInteger else { return "—" }
        return count.formatted() + " Б"
    }
}

struct NativeNodeArchiveLocation: View {
    let location: MonitoringValue
    let error: String
    let localOwner: String?
    @State private var directory: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            if location != .null {
                Text(location["label"].text + " · " + location["database"].text)
                if localOwner != nil, let directory { Text(verbatim: directory).textSelection(.enabled) }
                if let free = location["available_bytes"].integer {
                    Text("Свободно на томе \(ByteCountFormatter.string(fromByteCount: free, countStyle: .file))")
                }
            } else {
                Text(error.isEmpty ? "Запрос папки архива на узле…" : "Папка архива недоступна. " + error)
            }
            Text("Папку выбирают на узле при остановленной службе. На личном Mac откройте «Подключение» → «Папка архива…».")
                .font(.caption).foregroundStyle(.secondary)
        }
        .task(id: [localOwner ?? "", location["label"].text, location["database"].text]) {
            directory = nil
            guard localOwner != nil else { return }
            let node = NativeLocalServicePaths.dataDirectory(), report = location
            let confirmed = await Task.detached(priority: .utility) {
                NativeLocalArchiveSelection.directory(node: node, location: report)
            }.value
            if !Task.isCancelled { directory = confirmed }
        }
    }
}
