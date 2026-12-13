import SpektrKomandy
import SwiftUI

extension FieldRecordKind {
    var title: String {
        switch self {
        case .sweep: "Спектр"
        case .observation: "Наблюдение"
        case .note: "Заметка"
        case .gps: "GPS"
        case .gap: "Разрыв"
        }
    }
}

struct ArchiveList: View {
    let document: PlatformFieldDocument
    let demo: Bool
    @State private var kind: FieldRecordKind?

    var body: some View {
        let rows = document.rows.filter { kind == nil || $0.id.kind == kind }
        List {
            Section(demo ? "Учебный выезд · синтетические данные" : "Выезд") {
                Text(verbatim: document.sessionID)
                DisclosureGroup("Источники (\(document.sources.count))") {
                    ForEach(document.sources, id: \.fieldID) { source in
                        LabeledContent(source.device, value: source.profile)
                        Text(verbatim: source.id).font(.caption)
                    }
                }
            }
            Section("Записи") {
                Picker("Показать", selection: $kind) {
                    Text("Все").tag(nil as FieldRecordKind?)
                    ForEach([FieldRecordKind.sweep, .observation, .note, .gps, .gap], id: \.self) { item in
                        Text(item.title).tag(Optional(item))
                    }
                }
                if rows.isEmpty {
                    ContentUnavailableView {
                        Label("Записей нет", systemImage: "tray")
                    } actions: {
                        if kind != nil {
                            Button("Показать все записи") { kind = nil }
                        }
                    }
                }
                ForEach(rows) { row in
                    NavigationLink(value: row.id) {
                        VStack(alignment: .leading) {
                            Text(row.id.kind.title).font(.headline)
                            Text(verbatim: row.summary)
                            Text(verbatim: row.timeUTC).font(.caption).foregroundStyle(.secondary)
                        }
                    }.accessibilityIdentifier("row-" + row.id.kind.rawValue)
                }
            }
        }
    }
}

private extension FieldSourceDescriptor {
    var fieldID: PlatformExactID { .init(id) }
}

struct ArchiveRecord: View {
    let file: FieldFile
    let key: FieldRecordKey
    @State private var detail: FieldRecordDetail?
    @State private var failure: String?

    var body: some View {
        List {
            if let row = file.document.row(key) {
                Section {
                    LabeledContent("Время UTC", value: MeasurementText.utc(row.timeUTC))
                    DisclosureGroup("Идентификаторы") {
                        LabeledContent("Запись", value: row.id.identifier.rawValue)
                        LabeledContent("Поток", value: row.id.stream.rawValue)
                    }
                }
                if let detail {
                    switch detail {
                    case .sweep(let sweep, let raw):
                        SweepSections(sweep: sweep)
                        rawRecord(raw)
                    case .observation(let observation, let raw):
                        ObservationSection(observation: observation)
                        rawRecord(raw)
                    case .event(let description, let raw):
                        Section(key.kind.title) { Text(verbatim: description) }
                        rawRecord(raw)
                    }
                } else if let failure { Text(failure).foregroundStyle(.red) }
                else { ProgressView() }
                if let link = row.link {
                    Section("Связанная запись") {
                        let title = link.kind == .sweep ? "Исходный свип" :
                            (link.kind == .observation ? "Исходное наблюдение" : link.kind.title)
                        NavigationLink(title + " · " + link.identifier.rawValue, value: link)
                            .accessibilityIdentifier("linked-" + link.kind.rawValue)
                    }
                }
                let linked = file.document.linkedRows(key)
                if !linked.isEmpty {
                    Section("Ссылки на эту запись") {
                        ForEach(linked) { item in
                            NavigationLink(item.id.kind.title + " · " + item.id.identifier.rawValue, value: item.id)
                        }
                    }
                }
            }
        }
        .navigationTitle(key.kind.title)
        .textSelection(.enabled)
        .task(id: key) {
            detail = nil
            failure = nil
            do {
                let result = try await Task.detached { try file.document.detail(for: key) }.value
                try Task.checkCancellation()
                detail = result
            } catch { if !Task.isCancelled { failure = error.localizedDescription } }
        }
    }

    private func rawRecord(_ raw: String) -> some View {
        DisclosureGroup("Исходная запись JSON") { Text(verbatim: raw).font(.caption.monospaced()) }
    }
}

struct SweepSections: View {
    let sweep: PlatformSweep

    var body: some View {
        Section("Спектр · " + MeasurementText.unit(sweep.levelUnit)) {
            Canvas { context, size in
                let frequencies = sweep.frequenciesHz
                let levels = sweep.levels
                guard let first = frequencies.first, let last = frequencies.last,
                      let low = levels.min(), let high = levels.max() else { return }
                let y = PlatformTraceVerticalScale(minimum: low, maximum: high)
                var path = Path()
                for index in frequencies.indices {
                    let x = first == last ? size.width / 2 : Double(frequencies[index] - first) / Double(last - first) * size.width
                    let point = CGPoint(x: x, y: (1 - y.fraction(levels[index])) * size.height)
                    if index == 0 { path.move(to: point) } else { path.addLine(to: point) }
                    if frequencies.count == 1 {
                        context.fill(Path(ellipseIn: CGRect(x: point.x - 2, y: point.y - 2, width: 4, height: 4)), with: .color(.accentColor))
                    }
                }
                context.stroke(path, with: .color(.accentColor), lineWidth: 1.5)
            }.frame(height: 150).accessibilityLabel("Спектр, \(sweep.levels.count) точек, \(MeasurementText.unit(sweep.levelUnit))")
            if let first = sweep.frequenciesHz.first, let last = sweep.frequenciesHz.last {
                VStack(alignment: .leading) {
                    Text("Диапазон").font(.caption).foregroundStyle(.secondary)
                    Text(verbatim: MeasurementText.hertz(first) + " – " + MeasurementText.hertz(last))
                        .monospacedDigit()
                }
            }
            LabeledContent("Начало UTC", value: MeasurementText.utc(sweep.interval.startedAt))
            LabeledContent("Окончание UTC", value: MeasurementText.utc(sweep.interval.endedAt))
            NavigationLink("Исходные значения (\(sweep.levels.count))") {
                List {
                    LabeledContent("Исходная единица", value: sweep.levelUnit).font(.caption)
                    ForEach(sweep.levels.indices, id: \.self) { index in
                        LabeledContent(MeasurementText.hertz(sweep.frequenciesHz[index]),
                                       value: MeasurementText.level(sweep.levels[index], unit: sweep.levelUnit))
                            .monospacedDigit()
                    }
                }.navigationTitle("Исходные значения").textSelection(.enabled)
            }.accessibilityIdentifier("source-values")
        }
    }
}

struct ObservationSection: View {
    let observation: PlatformObservation
    var body: some View {
        Section("Наблюдение") {
            LabeledContent("Частота", value: MeasurementText.hertz(observation.frequencyHz)).monospacedDigit()
            LabeledContent("Режим", value: observation.mode)
            LabeledContent("Уровень", value: MeasurementText.level(observation.level, unit: observation.levelUnit))
                .monospacedDigit()
            LabeledContent("Исходная единица", value: observation.levelUnit).font(.caption)
            LabeledContent("Начало UTC", value: MeasurementText.utc(observation.interval.startedAt))
            LabeledContent("Окончание UTC", value: MeasurementText.utc(observation.interval.endedAt))
            if let open = observation.squelchOpen { LabeledContent("Шумоподавитель", value: open ? "Открыт" : "Закрыт") }
            if let mode = observation.decodedMode { LabeledContent("Определённый режим", value: mode) }
        }
    }
}
