import SwiftUI
import SpektrKomandy

struct NativeZS407Journal: View {
    let client: PlatformClient
    let sessionID: String
    let streamID: String

    private struct Scope: Hashable {
        let server: ObjectIdentifier
        let session, stream: PlatformExactID
    }

    var body: some View {
        JournalPanel(client: client, sessionID: sessionID, streamID: streamID)
            .id(Scope(server: ObjectIdentifier(client), session: PlatformExactID(sessionID),
                      stream: PlatformExactID(streamID)))
    }
}

private struct JournalPanel: View {
    typealias Page = PlatformZS407JournalPage

    let client: PlatformClient
    let sessionID: String
    let streamID: String

    @Environment(\.dismiss) private var dismiss
    @State private var page: Page?
    @State private var original: Page.Entry?
    @State private var through: Int64?
    @State private var request = UUID()
    @State private var loading = true
    @State private var problem: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Журнал охраны ZS407").font(.title2.bold())
                Spacer()
                if loading { ProgressView().controlSize(.small) }
                Button("Обновить") { load(nil) }
                    .disabled(loading)
                    .accessibilityIdentifier("zs407.journal.refresh")
                Button("Закрыть") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            Text("Сеанс \(sessionID) · Поток \(streamID)")
                .foregroundStyle(.secondary).textSelection(.enabled)
            if let problem {
                Label(problem, systemImage: "exclamationmark.triangle")
                    .foregroundStyle(.red).textSelection(.enabled)
            }
            if let page, !page.entries.isEmpty {
                List {
                    ForEach(page.entries) { entry in
                        Section {
                            ForEach(entry.payload.events.indices, id: \.self) { index in
                                JournalChange(change: entry.payload.events[index])
                            }
                        } header: {
                            HStack {
                                Text(verbatim: entry.payload.endedAt)
                                Text("Проход \(entry.payload.pass) · Окно \(entry.payload.window)")
                                Spacer()
                                Button("Исходный свип") { original = entry }
                                    .help(entry.payload.sweepId)
                            }
                        }
                    }
                }
                .id(page.entries.first?.id)
            } else {
                Spacer()
                if let page {
                    Text(page.olderThrough == nil
                         ? "В проверенной части журнала нет изменений этого потока."
                         : "Здесь нет изменений этого потока. Нажмите «Ещё», чтобы проверить более ранние записи.")
                        .foregroundStyle(.secondary).frame(maxWidth: .infinity)
                }
                Spacer()
            }
            HStack {
                Text("Сначала новые события. Подсказка о полосе не определяет источник.")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                if let older = page?.olderThrough {
                    Button("Ещё") { load(older) }
                        .disabled(loading)
                        .help("Показать более ранние события вместо этой страницы")
                        .accessibilityIdentifier("zs407.journal.older")
                }
            }
        }
        .padding()
        .frame(minWidth: 690, idealWidth: 740, minHeight: 390, idealHeight: 550)
        .task(id: request) {
            do {
                let result = try await client.zs407GuardHistory(
                    sessionID: sessionID, streamID: streamID, through: through)
                try Task.checkCancellation()
                page = result
            } catch {
                guard !Task.isCancelled else { return }
                problem = error.localizedDescription
            }
            loading = false
        }
        .sheet(item: $original) { entry in
            JournalOriginal(client: client, sessionID: sessionID, streamID: streamID,
                            sweepID: entry.payload.sweepId)
        }
    }

    private func load(_ cursor: Int64?) {
        loading = true
        problem = nil
        through = cursor
        request = UUID()
    }
}

private struct JournalChange: View {
    let change: PlatformZS407JournalPage.Change

    private func mhz(_ hz: Int64) -> String {
        FrequencyText.formatScaled(hz, denominator: 1_000_000, separator: ",")
    }

    private func dbm(_ value: Double) -> String {
        value.formatted(.number.precision(.fractionLength(1))) + " дБм"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(change.kind.title).bold()
                Text("\(mhz(change.hz)) МГц").monospacedDigit()
                if change.startHz < change.stopHz {
                    Text("(\(mhz(change.startHz))–\(mhz(change.stopHz)) МГц)").foregroundStyle(.secondary)
                }
            }
            Text("Уровень \(dbm(change.levelDbm)) · Фон \(dbm(change.referenceDbm)) · Порог \(dbm(change.thresholdDbm))")
                .monospacedDigit()
            Text(NativeZS407Bands.hint(change.hz)).font(.caption).foregroundStyle(.secondary)
        }
        .textSelection(.enabled)
        .padding(.vertical, 4)
    }
}

private struct JournalOriginal: View {
    let client: PlatformClient
    let sessionID, streamID, sweepID: String

    @Environment(\.dismiss) private var dismiss
    @State private var sweep: PlatformSweep?
    @State private var problem: String?

    var body: some View {
        VStack(alignment: .leading) {
            HStack {
                Text("Исходный свип").font(.headline)
                Spacer()
                Button("Закрыть") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            Text(sweepID).font(.caption).textSelection(.enabled)
            if let sweep {
                Text(verbatim: sweep.interval.endedAt)
                List(sweep.frequenciesHz.indices, id: \.self) { index in
                    HStack {
                        Text("\(sweep.frequenciesHz[index]) Гц")
                        Spacer()
                        Text(verbatim: "\(sweep.levels[index]) дБм")
                    }.monospacedDigit().textSelection(.enabled)
                }
            } else if let problem {
                Text(problem).foregroundStyle(.red).textSelection(.enabled)
            } else {
                ProgressView("Загрузка свипа…")
            }
        }
        .padding().frame(width: 480, height: 420)
        .task {
            do {
                let source = try await client.archiveOriginalSweep(
                    sessionID: sessionID, streamID: streamID, sweepID: sweepID)
                try Task.checkCancellation()
                sweep = source
            } catch {
                if !Task.isCancelled { problem = error.localizedDescription }
            }
        }
    }
}
