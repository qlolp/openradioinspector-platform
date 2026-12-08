import AppKit
import SwiftUI
import SpektrKomandy

struct NativeConsoleEventCard: View {
    @ObservedObject var workspace: MonitoringWorkspaceModel
    let summary: NativeGuardSignal
    let detail: NativeGuardSignal?
    let openReceiver: () -> Void
    var remote: RemoteDualModel?
    @State private var queueTask: Task<Void, Never>?
    @State private var loadingSource = false
    @State private var queueError = ""
    @State private var checkedSteps: Set<Int> = []
    @State private var exportNotice = ""

    private var signal: NativeGuardSignal { detail ?? summary }
    private var investigationScope: NativeConsoleInvestigation.Scope? {
        guard let remote, let client = remote.client, let source = detail?.source, let receiver = remote.receiver,
              signal.id == workspace.signalQueue.selectedID, workspace.signalEvent.exactID == signal.id,
              remote.coreReachable, source.sessionID == PlatformExactID(remote.selectedSessionID),
              source.streamID == PlatformExactID(remote.analyzer?.id ?? "") else { return nil }
        return .init(server: client.baseURL.root.absoluteString, project: workspace.selected, event: signal.id.rawValue,
                     session: remote.selectedSessionID, analyzer: source.streamID.rawValue,
                     receiver: receiver.id, source: source.sweepID.rawValue, runtime: client.baseURL.runtimeInstanceID ?? "")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            Text(signal.detectorKind).font(.headline)
            HStack(spacing: 6) {
                Text(signal.detectorState).font(.caption).foregroundStyle(.secondary)
                Text("·").font(.caption).foregroundStyle(.secondary)
                Text(signal.sitePriority.title)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(signal.sitePriority == .unauthorized ? Color.orange : Color.secondary)
            }
            Text("Паспорт · " + signal.passportID(projectID: workspace.selected))
                .font(.caption2.monospaced())
                .foregroundStyle(.secondary)
                .textSelection(.enabled)
            GroupBox("Измерено") {
                VStack(alignment: .leading, spacing: 5) {
                    Text(NativeGuardSignal.frequency(signal.value["start_frequency_hz"]) + "–" +
                         NativeGuardSignal.frequency(signal.value["end_frequency_hz"]) + " МГц")
                    Text("Пик · " + signal.peakReading)
                    Text("Превышение фона · " + signal.excessReading)
                    let confirmedMode = signal.value["recognition"]["observed_features"]["confirmed_receiver_mode"].text
                    if !confirmedMode.isEmpty {
                        Text("Подтверждённый режим приёмника · " + confirmedMode)
                    } else {
                        Text("Режим не подтверждён обратным чтением приёмника").font(.caption).foregroundStyle(.secondary)
                    }
                    if let centerHz = signal.value["center_frequency_hz"].integer {
                        let wifiHits = NativeWifiInventory.matchingChannels(frequencyHz: centerHz)
                        if !wifiHits.isEmpty {
                            let summary = wifiHits.prefix(4).map { "ch \($0.channel)" }.joined(separator: ", ")
                            Text("Каналы Wi-Fi 2,4/5 ГГц · \(summary) (отдельно от Guard dBm)")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                    Text(remote?.receiver == nil && remote != nil ? "Дополнительный AR-DV1 не подключён" : signal.receiver)
                    if let reason = signal.receiverReason { Text(reason).foregroundStyle(.secondary) }
                    let analysis = signal.value["analysis"]
                    let matched = analysis["verification_evidence"]["receiver"]
                    let reading = matched != .null ? matched : analysis["receiver_status"].items.last ?? .null
                    if reading != .null {
                        let unit = reading["level_unit"].text == "s_meter_count" ? "отсч. S-метра" : reading["level_unit"].text
                        Text((matched != .null ? "Связанное измерение AR-DV1 · " : "Последнее измерение AR-DV1 · ") +
                             reading["level"].scalar + " " + unit)
                            .accessibilityIdentifier("observation.receiver-level")
                    }
                    if let ref = signal.observationSource {
                        Text("Одноприборное событие. Обзор продолжается до ручного удержания.").font(.caption)
                        Button("Удерживать \(ref.frequencyHz) Гц · приостановить обзор") {
                            workspace.perform { await workspace.holdPrimaryReceiver(frequencyHz: ref.frequencyHz) }
                        }.disabled(!workspace.isArmed || !workspace.projectStatusIsCurrent() || workspace.researchPending.contains("control") ||
                            !PlatformExactID.same(workspace.project["active_session_id"].text, ref.session.rawValue))
                        if workspace.leases["receiver"] != nil {
                            Button("Возобновить обзор") { workspace.perform { await workspace.manual("return", role: "receiver") } }
                                .disabled(workspace.researchPending.contains("control"))
                        }
                        ErrorLine(text: workspace.researchError)
                    } else if remote?.receiver != nil {
                    Button("В очередь AR-DV1") { enqueueOriginal() }
                        .disabled(investigationScope == nil || loadingSource || remote?.consoleInvestigation.pending == true ||
                                  remote?.consoleInvestigation.canEnqueue != true)
                        .help("По пику исходного свипа внутри полосы события. Постановка в очередь не означает начало приёма.")
                        .accessibilityIdentifier("observation.enqueue")
                    }
                    if loadingSource || remote?.consoleInvestigation.pending == true {
                        ProgressView("Проверка исходника и постановка в очередь…").controlSize(.small)
                    }
                    if let message = remote?.consoleInvestigation.message, !message.isEmpty { Text(message) }
                    ErrorLine(text: queueError)
                    ErrorLine(text: remote?.consoleInvestigation.error ?? "")
                    if remote?.receiver != nil && !signal.isReceiverPrimary {
                        Button("Очередь и управление AR-DV1…", action: openReceiver)
                            .accessibilityIdentifier("observation.receiver")
                    }
                }.font(.callout).monospacedDigit().frame(maxWidth: .infinity, alignment: .leading)
            }
            DisclosureGroup("Справка и гипотезы") {
                Text("Частотный план и совпадение с каталогом не подтверждают идентификацию сигнала.")
                Text(signal.recognition)
                let baseline = signal.value["baseline_comparison"]
                if baseline != .null {
                    if let p95 = baseline["p95_dbm"].double {
                        Text("Эталон P95 · " + NativeGuardSignal.level(.number(p95), unit: "дБм"))
                    }
                    if let excess = baseline["peak_excess_db"].double {
                        Text("Превышение над эталоном · " + NativeGuardSignal.level(.number(excess), unit: "дБ"))
                    }
                    if let seconds = baseline["duration_seconds"].double, seconds.isFinite {
                        Text(String(format: "Длительность · %.2f с", seconds))
                    }
                }
                ForEach(Array(signal.value["recognition"]["hypotheses"].items.enumerated()), id: \.offset) { _, value in
                    Text(value["label"].text + " · " + value["reason"].text)
                }
                let interference = signal.value["interference_hypotheses"].items
                if !interference.isEmpty {
                    Divider()
                    Text("Интерференционные гипотезы (справочно)").fontWeight(.semibold)
                    ForEach(Array(interference.enumerated()), id: \.offset) { _, item in
                        Text(item["label"].text + " · " + item["reason"].text)
                    }
                }
            }.font(.caption)
            GroupBox("Решение оператора") {
                VStack(alignment: .leading, spacing: 6) {
                    DisclosureGroup("Чеклист разбора · 4 шага") {
                        VStack(alignment: .leading, spacing: 4) {
                            ForEach(Array(NativeSignalWorkbench.dispositionChecklist.enumerated()), id: \.offset) { index, step in
                                Toggle(
                                    step,
                                    isOn: Binding(
                                        get: { checkedSteps.contains(index) },
                                        set: { if $0 { checkedSteps.insert(index) } else { checkedSteps.remove(index) } }
                                    )
                                )
                            }
                        }.font(.caption)
                    }
                    Picker("Результат разбора", selection: $workspace.consoleVerdict.disposition) {
                        Text("Не рассмотрено").tag("unreviewed")
                        Text("Разрешённый сигнал").tag("authorized")
                        Text("Ложное срабатывание").tag("false_positive")
                        Text("Исследовать").tag("investigate")
                    }.disabled(workspace.signalPending.contains(.review))
                    TextField("Комментарий оператора", text: $workspace.consoleVerdict.comment, axis: .vertical).lineLimit(2...4)
                        .disabled(workspace.signalPending.contains(.review))
                    Text("\(workspace.consoleVerdict.comment.unicodeScalars.count) / 1000 символов Unicode")
                        .font(.caption).foregroundStyle(workspace.consoleVerdict.valid ? Color.secondary : Color.red)
                    if workspace.consoleVerdict.dirty { Text("Есть несохранённые изменения").font(.caption).foregroundStyle(.secondary) }
                    HStack {
                        Button("Сохранить решение") {
                            let id = signal.id, value = workspace.consoleVerdict.disposition, note = workspace.consoleVerdict.comment
                            workspace.perform { await workspace.reviewSignalEvent(eventID: id, disposition: value, comment: note) }
                        }.disabled(detail == nil || !workspace.consoleVerdict.valid || workspace.signalPending.contains(.review))
                            .accessibilityIdentifier("observation.save-review")
                        Button("Разрешить полосу события") {
                            let target = signal.value
                            workspace.perform { await workspace.allowSignalBand(event: target) }
                        }.disabled(workspace.selected.isEmpty || workspace.pending || NativeSignalWorkbench.allowedRuleBody(for: signal.value) == nil)
                    }
                    Button("Копировать карточку смены JSON") {
                        if let data = try? NativeSignalWorkbench.eventCardJSON(
                            for: signal.value,
                            fallbackProjectID: workspace.selected,
                            exportedAtUTC: NativeTimeWindow.iso(Date())
                        ), let text = String(data: data, encoding: .utf8) {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(text, forType: .string)
                            exportNotice = "Карточка ori.event-card.v1 скопирована в буфер обмена."
                        }
                    }
                    if !exportNotice.isEmpty { Text(exportNotice).font(.caption).foregroundStyle(.secondary) }
                    if workspace.signalPending.contains(.review) { ProgressView("Сохранение…").controlSize(.small) }
                    ErrorLine(text: workspace.signalErrors[.review] ?? "")
                }.controlSize(.small)
            }
            DisclosureGroup("Идентификаторы исходника") {
                Text(signal.id.rawValue)
                if let source = signal.source {
                    Text(source.sweepID.rawValue)
                    Text(source.sessionID.rawValue + " / " + source.streamID.rawValue)
                }
            }.font(.caption).textSelection(.enabled)
        }
        .onChange(of: investigationScope, initial: true) { _, scope in
            queueTask?.cancel(); queueTask = nil; loadingSource = false; queueError = ""
            remote?.consoleInvestigation.configure(scope)
        }
        .onChange(of: remote?.connectionGeneration) { _, _ in
            queueTask?.cancel(); loadingSource = false
            remote?.consoleInvestigation.configure(nil)
            remote?.consoleInvestigation.configure(investigationScope)
        }
        .onDisappear { queueTask?.cancel() }
    }

    private func enqueueOriginal() {
        guard !loadingSource, let scope = investigationScope, let remote, let client = remote.client,
              let start = signal.value["start_frequency_hz"].integer,
              let stop = signal.value["end_frequency_hz"].integer else { return }
        loadingSource = true; queueError = ""
        let mode = remote.mode
        queueTask = Task { @MainActor in
            defer { if scope == investigationScope { loadingSource = false } }
            do {
                let original = try await client.archiveOriginalSweep(sessionID: scope.session.rawValue,
                    streamID: scope.analyzer.rawValue, sweepID: scope.source.rawValue)
                try Task.checkCancellation()
                guard scope == investigationScope, client === remote.client else { return }
                try await remote.consoleInvestigation.enqueue(scope: scope, original: original, startHz: start, stopHz: stop,
                    mode: mode, create: { draft in
                        guard scope == investigationScope, client === remote.client, !Task.isCancelled else { throw CancellationError() }
                        return try await client.createCandidate(sessionID: scope.session.rawValue, draft: draft).id
                    }, enqueue: { candidate, draft in
                        guard scope == investigationScope, client === remote.client, !Task.isCancelled else { throw CancellationError() }
                        return try await client.enqueueInvestigation(sessionID: scope.session.rawValue, candidateID: candidate, draft: draft).id
                    })
                if scope == investigationScope { await remote.refresh() }
            } catch is CancellationError { }
              catch { if scope == investigationScope { queueError = error.localizedDescription } }
        }
    }
}
