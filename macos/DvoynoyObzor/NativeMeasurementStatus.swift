import SwiftUI

struct NativeAnalyzerReceptionLabel: View {
    @Bindable var model: RemoteDualModel

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { tick in
            Text(model.analyzerReceptionLabel(at: tick.date))
        }
    }
}

struct NativeRFExplorerArchiveStatus: View {
    let receptionAt: (Date) -> NativeRFExplorerReception
    var showTitle = false

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { tick in
            let reception = receptionAt(tick.date)
            VStack(alignment: .leading, spacing: 3) {
                if showTitle { Text("RF Explorer · " + reception.title) }
                if let first = reception.firstUTC {
                    Text("Первый сохранённый свип · \(first)").accessibilityIdentifier("rf-explorer.first-sweep")
                } else if reception.lastUTC != nil {
                    Text("Первый сохранённый свип · время не сообщено ядром")
                }
                if let last = reception.lastUTC, let age = reception.lastAge {
                    let elapsed = age >= 0 ? "\(Int(age)) с назад" : "метка опережает часы Mac"
                    Text("Последний сохранённый свип · \(last) · \(elapsed)")
                        .accessibilityIdentifier("rf-explorer.last-sweep")
                }
                if let recovery = reception.recovery {
                    Label(recovery, systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                    if let detail = reception.detail, !detail.isEmpty {
                        DisclosureGroup("Причина ошибки") { Text(detail).textSelection(.enabled) }
                    }
                }
            }.font(.caption).monospacedDigit()
        }
    }
}

enum NativeDeviceStatus {
    static func title(_ state: String) -> String {
        switch state {
        case "running": return "Приём идёт"
        case "ready": return "Готов"
        case "disconnected", "stopped": return "Остановлен"
        case "error": return "Ошибка"
        case "degraded": return "Приём нестабилен"
        case "busy": return "Занят"
        case "draft": return "Подготовка"
        default: return state
        }
    }
}

struct NativeMeasurementStatus: View {
    @Bindable var model: RemoteDualModel

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            VStack(alignment: .leading, spacing: 4) {
                if !model.displayCurrent.isEmpty {
                    if model.measurementsStale || !model.coreReachable {
                        Label("Последние полученные данные · актуальность не подтверждена", systemImage: "clock.badge.exclamationmark")
                            .foregroundStyle(.orange)
                    }
                    if let date = model.lastMeasurementAt {
                        Text("Последнее измерение: \(max(0, Int(context.date.timeIntervalSince(date)))) с назад")
                    }
                }
                if let worker = model.worker(for: model.analyzer?.id) {
                    HStack {
                        Text("Измерений: \(worker.measurements ?? 0) · ошибок подряд: \(worker.consecutiveErrors ?? 0)")
                        if let stamp = worker.startedAt, let start = NativeSpectrumTimeline.date(stamp), worker.alive {
                            Text("· сеанс \(Int(max(0, context.date.timeIntervalSince(start)))) с")
                        }
                        if !worker.alive { Text("· обнаружение новых сигналов остановлено").foregroundStyle(.orange) }
                    }
                }
                if model.spectrumPresentation.paused {
                    Text("Показ зафиксирован. Пауза графика не управляет приёмом.")
                        .foregroundStyle(.orange)
                }
            }.font(.caption)
        }
    }
}
