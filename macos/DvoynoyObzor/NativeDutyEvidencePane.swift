import SwiftUI
import SpektrKomandy

struct NativeDutyEvidencePane: View {
    let model: RemoteDualModel

    private struct Original: Identifiable {
        let id = UUID()
        let kind: PlatformDutyEvidenceSource.SourceKind
        let raw: MonitoringValue
    }

    @State private var evidence: PlatformDutyEvidence?
    @State private var original: Original?
    @State private var openTask: Task<Void, Never>?
    @State private var opening: PlatformExactID?
    @State private var pinnedUTC = ""
    @State private var pinnedHz = ""
    @State private var loadID = UUID()
    @State private var message = ""
    @State private var loading = false
    @State private var supportsPeak = false
    @State private var check: PlatformPeakCheck?
    @State private var checking = false
    @State private var checkTask: Task<Void, Never>?

    private var session: PlatformSession? {
        guard let session = model.session, PlatformExactID.same(session.id, model.selectedSessionID),
              session.dutyPlan != nil else { return nil }
        return session
    }

    private var scope: [PlatformExactID] {
        [model.serverURL, model.selectedSessionID, session?.dutyPlan ?? "", String(model.connectionGeneration)]
            .map { PlatformExactID($0) }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                if let session {
                    filters(session)
                    if let evidence {
                        summary(evidence)
                        if supportsPeak, !session.isDutyReplay, session.dutyPlan == "crosscheck", model.operatorClient != nil {
                            Button("Проверить пик") { verify(evidence) }
                                .disabled(checking || evidence.frequencyHz == nil)
                                .accessibilityIdentifier("duty.verifyPeak")
                        }
                    }
                    if let check { peakResult(check) }
                    if loading { ProgressView().controlSize(.small).accessibilityLabel("Чтение архива") }
                    if !message.isEmpty {
                        Text(message).foregroundStyle(.secondary).textSelection(.enabled)
                            .accessibilityIdentifier("duty.message")
                    }
                    if let evidence {
                        ForEach(evidence.sources) { row in
                            sourceCard(row, sessionID: evidence.sessionId)
                        }
                    }
                } else {
                    ContentUnavailableView("Сравнение трёх источников", systemImage: "waveform.path",
                        description: Text("Выберите сеанс кросс-проверки или раздельного покрытия в списке сеансов."))
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding()
        }
        .accessibilityIdentifier("duty.evidence")
        .task(id: scope + [PlatformExactID(loadID.uuidString)]) { await fetch() }
        .onChange(of: scope) { _, _ in
            checkTask?.cancel(); checking = false; check = nil; supportsPeak = false
            pinnedUTC = ""; pinnedHz = ""; original = nil
            openTask?.cancel(); opening = nil
        }
        .onDisappear {
            checkTask?.cancel(); checking = false
            openTask?.cancel(); openTask = nil; opening = nil; original = nil
        }
        .sheet(item: $original) { NativeDutyOriginalPane(raw: $0.raw, kind: $0.kind) }
    }

    private func verify(_ evidence: PlatformDutyEvidence) {
        guard !checking, let client = model.operatorClient, let hz = evidence.frequencyHz else { return }
        let capturedScope = scope
        checking = true; message = ""; check = nil
        checkTask = Task { @MainActor in
            defer { if scope == capturedScope { checking = false } }
            do {
                var result = try await client.verifyPeak(sessionID: evidence.sessionId, frequencyHz: hz, at: evidence.asOf)
                while !Task.isCancelled && scope == capturedScope {
                    check = result
                    if result.state != "running" { return }
                    try await Task.sleep(for: .seconds(1))
                    result = try await client.peakCheck(sessionID: evidence.sessionId, id: result.id)
                }
            } catch {
                if !Task.isCancelled && scope == capturedScope { message = error.localizedDescription }
            }
        }
    }

    private func peakResult(_ check: PlatformPeakCheck) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text("Проверка · \(check.frequencyHz) Гц · " + (check.state == "running" ? "идёт" : check.state == "complete" ? "завершена" : check.state == "cancelled" ? "отменена" : "частичный результат")).bold()
            Text((check.changed.isEmpty ? "Исходное окно" : "Окно смещено") + " · время отдельного бина неизвестно")
            if check.state == "running" {
                Button("Отменить проверку") {
                    let capturedScope = scope
                    Task { @MainActor in
                        do {
                            if let reply = try await model.operatorClient?.cancelPeakCheck(sessionID: check.sessionId, id: check.id),
                               scope == capturedScope { self.check = reply }
                        } catch { if scope == capturedScope { message = error.localizedDescription } }
                    }
                }.disabled(check.cancelRequested == true)
            }
            if check.rfContinued == true { Text("Обзор RF Explorer продолжался") }
            if let timing = check.acquisitionTiming {
                Text("Зазор интервалов \(Double(timing.gapUs)/1000, specifier: "%.3f") мс · разброс середин \(Double(timing.midpointSpreadUs)/1000, specifier: "%.3f") мс")
            }
            ForEach(Array(check.sources.enumerated()), id: \.offset) { _, row in
                HStack {
                    Text([row.role, ["before":"до проверки", "held":"удержание", "during":"во время проверки", "returned":"после возврата"][row.phase] ?? row.phase,
                          row.level.map { String(format: "%.1f", $0) } ?? "—", row.levelUnit, row.interval.startedAt, row.interval.endedAt].joined(separator: " · "))
                    if let excess = row.localExcessDb { Text("Над соседями \(excess, specifier: "%.1f") дБ") }
                    if let counts = row.sampleCounts { Text("Свипов \(counts.sweeps) · плоских \(counts.flat)") }
                    if row.flatSweep == true { Text("Плоский свип") }
                    Button("Исходник") {
                        openPeak(kind: row.kind == "sweep" ? .sweep : .observation) { client in try await client.peakOriginal(row) }
                    }
                }
            }
            if let d = check.detail {
                Button("Открыть узкий свип") {
                    openPeak(kind: .sweep) { client in
                        try await client.tinySAArtifactJSON(sessionID: d.sessionId, streamID: d.streamId, id: d.artifact.id)
                    }
                }
            }
            ForEach(Array(check.errors.enumerated()), id: \.offset) { _, error in Text(error.role + " · " + error.message) }
            if check.state != "running" {
                Text("Возврат подтверждён · tinySA " + (check.wideRestored == true ? "✓" : "—")
                     + " · RF Explorer " + (check.rfRestored == true ? "✓" : check.rfContinued == true ? "продолжал обзор" : "—")
                     + " · AR-DV1 " + (check.receiverRestored == true ? "✓" : "—"))
            }
        }.font(.caption).textSelection(.enabled)
    }

    private func openPeak(kind: PlatformDutyEvidenceSource.SourceKind,
                          read: @escaping (PlatformClient) async throws -> MonitoringValue) {
        guard let client = model.client else { return }
        let capturedScope = scope
        openTask?.cancel()
        openTask = Task { @MainActor in
            do {
                let raw = try await read(client)
                if !Task.isCancelled && scope == capturedScope { original = Original(kind: kind, raw: raw) }
            } catch {
                if !Task.isCancelled && scope == capturedScope { message = error.localizedDescription }
            }
        }
    }

    private func filters(_ session: PlatformSession) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(session.isDutyReplay ? "Архивное воспроизведение" : "Физический план · чтение архива").font(.headline)
                .accessibilityIdentifier("duty.provenance")
            Text(session.dutyPlan == "crosscheck" ? "Кросс-проверка в общей полосе" : "Раздельное покрытие")
                .foregroundStyle(.secondary)
            HStack(spacing: 12) {
                TextField("Метка UTC", text: $pinnedUTC, prompt: Text("ГГГГ-ММ-ДДTчч:мм:ссZ"))
                    .textFieldStyle(.roundedBorder).frame(maxWidth: 300)
                    .accessibilityIdentifier("duty.cursor.utc")
                TextField("Частота, Гц", text: $pinnedHz, prompt: Text("Автоматически"))
                    .textFieldStyle(.roundedBorder).frame(maxWidth: 185)
                    .accessibilityIdentifier("duty.cursor.hz")
                Button("Проверить") { loadID = UUID() }.disabled(loading)
                    .accessibilityIdentifier("duty.refresh")
                Button("Последний исходник") { pinnedUTC = ""; loadID = UUID() }.disabled(loading)
                    .accessibilityIdentifier("duty.latest")
            }
        }
    }

    private func summary(_ evidence: PlatformDutyEvidence) -> some View {
        let deferred = evidence.analysisDeferral != nil
        let heading = switch evidence.analysisDeferral {
        case .acquisitionPressure: "Анализ отложен на время приёма"
        case .analysisBusy: "Служба анализа занята. Оценка кандидатов отложена."
        case nil: classification(evidence.classification)
        }
        return VStack(alignment: .leading, spacing: 5) {
            HStack {
                Label(heading,
                      systemImage: deferred ? "pause.circle" : "scope")
                    .font(.headline).accessibilityIdentifier("duty.classification")
                if deferred && evidence.evidenceSource == "live_committed_heads" {
                    Text("Последние записанные измерения").foregroundStyle(.secondary)
                } else if !deferred {
                    Text("Проверка оператором").foregroundStyle(.secondary)
                }
                Spacer()
                if let hz = evidence.frequencyHz { Text("\(hz) Гц").monospacedDigit() }
                Text(evidence.asOf).foregroundStyle(.secondary).monospacedDigit().textSelection(.enabled)
            }
            if let timing = evidence.acquisitionTiming {
                let gap = Double(timing.gapUs) / 1000
                let spread = Double(timing.midpointSpreadUs) / 1000
                Text("Зазор интервалов \(gap, specifier: "%.3f") мс · разброс середин \(spread, specifier: "%.3f") мс")
                    .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                    .help("Интервал анализатора охватывает весь свип.")
            }
        }
    }

    private func sourceCard(_ row: PlatformDutyEvidenceSource, sessionID: String) -> some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 6) {
                if let profile = row.physicalProfile, let firmware = profile.firmware {
                    let fields = ["Прошивка " + firmware, profile.input, profile.detector, profile.mode].compactMap { $0 }
                    Text(fields.joined(separator: " · "))
                        .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                }
                HStack {
                    Text(quality(row.quality)).font(.headline)
                    Text(coverage(row.coverage)).foregroundStyle(.secondary)
                    Spacer()
                    if let simulated = row.simulated {
                        Text(simulated ? "Синтетический исходник" : "Физический исходник")
                            .foregroundStyle(.secondary)
                    }
                    Button("Открыть исходник") { open(row, sessionID: sessionID) }
                        .disabled(row.sourceId == nil || opening != nil)
                        .accessibilityIdentifier("duty.original." + row.streamId)
                }
                HStack(spacing: 18) {
                    if let level = row.level { Text("\(level) \(row.levelUnit)").monospacedDigit() }
                    if let hz = row.frequencyHz { Text("\(hz) Гц").monospacedDigit() }
                    if let step = row.stepHz { Text("Шаг \(step) Гц") }
                    if let rbw = row.rbwHz {
                        Text(row.rbwAppliedState == "unknown" ? "Запрошенная RBW \(rbw) Гц" : "RBW \(rbw) Гц")
                    }
                    if let bin = row.binIndex { Text("Бин \(bin)") }
                    if row.smallerIsStronger { Text("Меньшее значение — сильнее").foregroundStyle(.secondary) }
                }.font(.callout)
                if let interval = row.interval {
                    HStack {
                        Text("\(interval.startedAt) — \(interval.endedAt)").textSelection(.enabled)
                        if let age = row.ageSeconds {
                            Text("Возраст \(age, format: .number.precision(.fractionLength(1))) с")
                                .foregroundStyle(.secondary)
                        }
                    }.monospacedDigit()
                }
                if let source = row.sourceId {
                    Text(source).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                        .accessibilityIdentifier("duty.source.id." + row.streamId)
                }
                if row.sourceKind == .sweep {
                    Text("Превышение над соседями · " + (row.localExcessDb.map { String(format: "%.1f дБ", $0) } ?? "—")
                         + " · бинов " + (row.neighborBins.map(String.init) ?? "—")
                         + " · плоский свип " + (row.flatSweep.map { $0 ? "да" : "нет" } ?? "—"))
                        .font(.caption)
                }
                if let baseline = row.baselineP95Dbm, let excess = row.excessDb {
                    DisclosureGroup("Эталон и превышение") {
                        VStack(alignment: .leading, spacing: 4) {
                            Text("P95 \(baseline) dBm · отклонение \(excess) дБ").monospacedDigit()
                            if let threshold = row.thresholdDb { Text("Порог \(threshold) дБ") }
                            if let ids = row.windowSourceIds, !ids.isEmpty {
                                Text("Проверенные свипы · " + ids.joined(separator: ", ")).textSelection(.enabled)
                            }
                            if let ids = row.baselineSourceIds, !ids.isEmpty {
                                Text("Эталонные свипы · " + ids.joined(separator: ", ")).textSelection(.enabled)
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }.font(.caption)
                }
            }.frame(maxWidth: .infinity, alignment: .leading)
        } label: {
            Text(row.device).font(.headline)
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("duty.source." + row.streamId)
    }

    private func fetch() async {
        guard let session, let client = model.client else {
            evidence = nil; loading = false
            return
        }
        let capturedScope = scope
        func current() -> Bool { !Task.isCancelled && scope == capturedScope && model.client === client }
        evidence = nil; message = ""; loading = true
        defer { if current() { loading = false } }
        do {
            let frequency: Int64?
            let hz = pinnedHz.trimmingCharacters(in: .whitespacesAndNewlines)
            if hz.isEmpty {
                frequency = nil
            } else {
                guard hz.utf8.allSatisfy({ (48...57).contains($0) }), let value = Int64(hz),
                      (1...20_000_000_000).contains(value) else {
                    message = "Укажите целую частоту от 1 Гц до 20 ГГц"
                    return
                }
                frequency = value
            }
            let utc = pinnedUTC.trimmingCharacters(in: .whitespacesAndNewlines)
            let features = try await client.workbenchFeatures()
            guard current() else { return }
            supportsPeak = features.contains("peak_checks")
            guard features.contains("duty_evidence") else {
                message = "Узел не предоставляет сравнение трёх источников"
                return
            }
            var reply = try await client.dutyEvidence(sessionID: session.id, at: utc.isEmpty ? nil : utc, frequencyHz: frequency)
            if session.isDutyReplay, utc.isEmpty,
               let latest = reply.sources.compactMap({ $0.interval?.endedAt }).max() {
                reply = try await client.dutyEvidence(sessionID: session.id, at: latest, frequencyHz: frequency)
            }
            guard current() else { return }
            guard reply.plan == session.dutyPlan,
                  Set(reply.sources.map(\.id)) == Set(session.streams.map { PlatformExactID($0.id) }) else {
                message = "Состав архивного плана изменился. Обновите список сеансов."
                return
            }
            evidence = reply
        } catch {
            if current() { message = error.localizedDescription }
        }
    }

    private func open(_ row: PlatformDutyEvidenceSource, sessionID: String) {
        guard let client = model.client, row.sourceId != nil, opening == nil else { return }
        let capturedScope = scope
        opening = row.id
        openTask = Task { @MainActor in
            defer { if scope == capturedScope { opening = nil } }
            do {
                let raw = try await client.dutyOriginal(sessionID: sessionID, source: row)
                try Task.checkCancellation()
                guard scope == capturedScope, model.client === client else { return }
                original = Original(kind: row.sourceKind, raw: raw)
            } catch {
                if !Task.isCancelled, scope == capturedScope { message = error.localizedDescription }
            }
        }
    }

    private func classification(_ kind: PlatformDutyEvidence.Classification) -> String {
        switch kind {
        case .corroboratedCandidate: "Кандидат согласован по двум анализаторам"
        case .candidate: "Кандидат для проверки"
        case .observed: "Есть измерения"
        case .insufficientEvidence: "Недостаточно данных"
        }
    }

    private func coverage(_ kind: PlatformDutyEvidenceSource.Coverage) -> String {
        switch kind {
        case .measured: "Частота измерена"
        case .unmeasured: "Частота не измерена"
        case .missing: "Исходник отсутствует"
        }
    }

    private func quality(_ kind: PlatformDutyEvidenceSource.Quality) -> String {
        switch kind {
        case .candidate: "Кандидат"
        case .measured: "Измерено"
        case .stale: "Устаревший отсчёт"
        case .unmeasured: "Вне измеренной сетки"
        case .missing: "Нет данных"
        case .unqualified: "Исходник вне профиля"
        case .insufficientBaseline: "Эталон формируется"
        case .unverifiedReadback: "Частота приёмника не подтверждена"
        }
    }
}

private struct NativeDutyOriginalPane: View {
    @Environment(\.dismiss) private var dismiss
    let raw: MonitoringValue
    let kind: PlatformDutyEvidenceSource.SourceKind

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(kind == .sweep ? "Исходный свип" : "Исходное наблюдение").font(.headline)
                Spacer()
                Button("Закрыть") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            Text(raw["id"].text).textSelection(.enabled).accessibilityIdentifier("duty.original.id")
            Text(raw["interval"]["started_at"].text + " — " + raw["interval"]["ended_at"].text)
                .font(.caption.monospaced()).textSelection(.enabled)
            if kind == .sweep {
                let points = zip(raw["frequencies_hz"].items, raw["levels"].items).compactMap { hz, sample -> PlotPoint? in
                    guard let hz = hz.double, let level = sample.double else { return nil }
                    return PlotPoint(x: hz, y: level)
                }
                MonitoringCurveChart(curves: [.init(title: raw["level_unit"].text, color: .blue, points: points)])
                    .frame(minHeight: 220)
                fields(raw["settings"])
            } else {
                Text("\(raw["frequency_hz"].scalar) Гц · \(raw["level"].scalar) \(raw["level_unit"].text)")
                    .font(.headline.monospacedDigit())
                fields(raw)
            }
        }
        .padding()
        .frame(minWidth: 640, idealWidth: 760, minHeight: 440)
        .accessibilityIdentifier("duty.original")
    }

    private func fields(_ value: MonitoringValue) -> some View {
        ScrollView {
            Text(value.pretty).font(.system(.caption, design: .monospaced))
                .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
        }.frame(maxHeight: 240)
    }
}
