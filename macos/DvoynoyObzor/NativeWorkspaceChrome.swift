import SwiftUI
import SpektrKomandy

enum NativeWorkspace: String, CaseIterable, Identifiable {
    case monitoring, research
    var id: String { rawValue }
    var title: String { self == .monitoring ? "Радиомониторинг" : "Исследование" }
    var symbol: String { self == .monitoring ? "waveform.path" : "clock.arrow.circlepath" }
}

struct NativeConnectionPane: View {
    @Bindable var model: RemoteDualModel
    @ObservedObject var connection: NativeNodeConnectionModel
    var localServiceRequired = false
    var localServiceReady = true
    var onLocalConnect: (() -> Void)?
    @AppStorage("connection.showAdvancedControls") private var showAdvanced = false

    private var canOperate: Bool {
        model.coreReachable && model.operatorClient != nil && !model.busy
    }

    private var nextStep: String {
        if connection.isBusy { return "Проверяем доступ к ядру…" }
        if !model.connected {
            if localServiceRequired && !localServiceReady { return "Запустите локальную службу ядра." }
            return localServiceRequired ? "Нажмите «Подключить»." : "Проверьте адрес ядра и нажмите «Подключить»."
        }
        if !model.coreReachable { return "Проверьте доступ к ядру и нажмите «Обновить»." }
        if model.operatorClient == nil { return "Только чтение. Выберите сеанс для просмотра измерений." }
        if model.busy { return "Дождитесь завершения операции." }
        if model.session == nil {
            return "Выберите сеанс или подключите приборы. Для знакомства без приборов откройте «Профи» и выберите «Учебный сеанс»."
        }
        if model.session?.streams.isEmpty == true { return "В сеансе нет источников. Нажмите «Подключить приборы…»." }
        return "Для управления приёмом откройте «Профи». Состояние записи проверяйте в строке архива."
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("Двойной обзор").font(.title2.weight(.semibold))
                Spacer()
                Label(model.coreReachable ? "Ядро доступно" : (model.connected ? "Связь с ядром потеряна" : "Нет подключения"), systemImage: model.coreReachable ? "network" : "network.slash")
                    .foregroundStyle(model.coreReachable ? Color.green : Color.secondary)
                Button("Подключить приборы…") { model.showSerialForm = true }
                    .accessibilityIdentifier("connection.open-devices")
                    .disabled(!canOperate)
            }
            if !showAdvanced || model.operatorClient == nil {
                Label("Быстрый старт · " + nextStep, systemImage: "arrow.right.circle")
                    .font(.callout)
                    .accessibilityIdentifier("connection.quick-start")
            }
            HStack {
                TextField("Адрес ядра", text: $model.serverURL).textFieldStyle(.roundedBorder).disabled(localServiceRequired || model.connected || connection.isBusy)
                if model.connected {
                    Button("Отключить интерфейс") { connection.cancel(); model.disconnect() }
                    Button("Обновить") { Task { await model.reloadSessions() } }
                } else {
                    Button("Подключить") {
                        if localServiceRequired { onLocalConnect?() }
                        else {
                            let endpoint = model.serverURL
                            Task { accept(await connection.preflight(server: endpoint)) }
                        }
                    }.disabled(connection.isBusy || !localServiceReady)
                }
                Picker("Сеанс", selection: Binding(get: { model.selectedSessionID }, set: model.selectSession).exactID) {
                    Text("Не выбран").tag(PlatformExactID(""))
                    ForEach(model.sessions, id: \.exactID) { session in
                        Text(session.streams.contains(where: \.isRFExplorer3G) ? session.name : "\(session.name) · \(session.state)")
                            .tag(session.exactID)
                    }
                }.disabled(!model.connected || model.busy)
            }
            if !localServiceRequired { securityControls }
            if model.analyzer?.isRFExplorer3G == true, model.operatorClient != nil {
                NativeAnalyzerReceptionLabel(model: model).font(.callout)
                NativeRFExplorerArchiveStatus(receptionAt: model.rfExplorerReception)
            }
            if model.errorText != model.rfExplorerStartError,
               model.analyzer?.isRFExplorer3G != true || model.rfExplorerReception(at: Date()).phase != .failed {
                ErrorLine(text: model.errorText)
            }
            if model.usesBundledLegacyHelper {
                Label("Локальное вспомогательное ядро: завершается вместе с приложением. Для автономной охраны подключите отдельную службу ядра.", systemImage: "desktopcomputer")
                    .font(.caption).foregroundStyle(.secondary)
            }
            DisclosureGroup("Профи · сеанс и приборы", isExpanded: $showAdvanced) {
                HStack {
                    Button("Пустой сеанс") { model.createSession(simulated: false) }
                    Button("Учебный сеанс") { model.createSession(simulated: true) }
                    Spacer()
                    if model.tinySAAnalyzer != nil {
                        Button("Экран и управление tinySA") { model.showTinySAControl = true }
                    }
                }.disabled(!canOperate)
                HStack {
                    if model.hasZS407 {
                        let active = model.worker(for: model.analyzer?.id)?.alive == true
                        Button("Начать приём ZS407") { model.startStream(model.analyzer) }.disabled(active)
                        Button("Завершить приём") { model.stopStream(model.analyzer) }.disabled(!active)
                        Button("Остановить сеанс") { model.stopSession() }.disabled(active || model.session?.state != "running")
                    } else if model.isStandaloneRFExplorer {
                        let active = model.worker(for: model.analyzer?.id)?.alive == true
                        Button("Начать приём RF Explorer") { model.startStream(model.analyzer) }.disabled(active)
                        Button("Завершить приём RF Explorer") { model.stopStream(model.analyzer) }.disabled(!active)
                    } else {
                        Button("Запустить сеанс") { model.startSession() }
                        Button("Остановить сеанс") { model.stopSession() }
                        Button(model.session?.streams.count == 1 ? "Начать приём" : "Начать приём на обоих") { model.startWorkers() }
                        Button(model.session?.streams.count == 1 ? "Завершить приём" : "Завершить приём на обоих") { model.stopWorkers() }
                    }
                }.disabled(model.session == nil || !canOperate)
                Text(model.status).font(.caption).foregroundStyle(.secondary)
            }
        }.padding(.horizontal, 16).padding(.vertical, 10)
            .onChange(of: PlatformExactID(model.serverURL)) { _, _ in if !localServiceRequired { connection.cancel() } }
            .onChange(of: model.authorizationRequired) { _, expired in
                if expired { connection.authenticationExpired(server: model.serverURL) }
            }
    }

    @ViewBuilder private var securityControls: some View {
        if connection.isBusy {
            HStack {
                ProgressView("Проверка доступа к узлу…").controlSize(.small)
                Button("Отмена") { connection.cancel() }
            }
        }
        if connection.phase == .pairingRequired {
            Text("Установите CA узла из доверенного источника в системную связку ключей. Оператор открывает короткое окно сопряжения на ядре; приложение не открывает его автоматически.")
                .font(.caption).foregroundStyle(.secondary)
            HStack {
                SecureField("Код сопряжения", text: $connection.pairingCode).frame(maxWidth: 220)
                TextField("Имя этого клиента", text: $connection.label).frame(maxWidth: 220)
                Button("Сопрячь этот Mac") {
                    let endpoint = model.serverURL
                    Task { accept(await connection.pair(server: endpoint)) }
                }
                    .disabled(connection.pairingCode.isEmpty || connection.label.isEmpty)
            }.textFieldStyle(.roundedBorder)
        }
        if connection.phase == .legacyConfirmation {
            Button("Подключиться к старому API без сопряжения") { accept(connection.confirmLegacy(server: model.serverURL)) }
        }
        HStack {
            if !connection.message.isEmpty {
                Text(connection.message).font(.caption).foregroundStyle(connection.phase == .failed ? Color.red : Color.secondary)
            }
            Spacer()
            if connection.authorizedNode?.access == .pairedTLS, model.connected {
                Button("Отозвать это сопряжение", role: .destructive) {
                    let endpoint = model.serverURL
                    let generation = model.connectionGeneration
                    Task {
                        if await connection.revokeCurrent(server: endpoint) {
                            model.disconnectIfCurrent(connection: generation, server: endpoint)
                        }
                    }
                }.disabled(connection.isBusy)
            }
            if connection.phase != .idle {
                Button("Забыть на этом Mac") {
                    let endpoint = model.serverURL
                    connection.cancel()
                    model.disconnect()
                    Task { _ = await connection.forget(server: endpoint) }
                }.disabled(connection.isBusy)
            }
        }
    }
    private func accept(_ node: NativeAuthorizedNode?) {
        guard let node, connection.accepts(node), node.server == PlatformExactID(model.serverURL) else { return }
        model.connect(using: node.client)
    }
}

struct NativeContinuityBar: View {
    @Bindable var model: RemoteDualModel
    @ObservedObject var workspace: MonitoringWorkspaceModel
    @State private var details = false
    @State private var showBands = false
    private func coverage(verified: Bool) -> String {
        let value = workspace.project["coverage"].text.isEmpty ? workspace.coverage : workspace.project["coverage"].text
        if model.receiver?.isCyclicARDV1 == true, model.coreReachable, verified, value == "wide" {
            return "Последовательный обзор · AR-DV1"
        }
        return NativeContinuityLabels.coverage(value, coreReachable: model.coreReachable,
            statusVerified: verified)
    }
    private func archiveLabel(at now: Date) -> String {
        guard model.coreStatusCurrent(at: now) else { return "Архив · состояние не подтверждено" }
        guard let capacity = model.displayArchiveCapacity else { return "Состояние архива неизвестно" }
        if capacity.measurementWritesBlocked { return "Запись в архив заблокирована" }
        let state = ["unlimited": "без лимита", "ok": "норма", "warning": "мало места", "full": "заполнен", "unavailable": "недоступен"][capacity.state.rawValue] ?? capacity.state.rawValue
        return "Архив · " + state
    }
    private func recordingLabel(at now: Date) -> String {
        guard model.workerStatusCurrent(at: now), let capacity = model.displayArchiveCapacity else { return "Запись не подтверждена" }
        if capacity.measurementWritesBlocked { return "Запись заблокирована" }
        func receiving(_ worker: PlatformWorker) -> Bool {
            guard worker.alive, worker.state == "running", worker.stopping != true,
                  (worker.consecutiveErrors ?? 0) == 0, (worker.measurements ?? 0) > 0,
                  let utc = worker.lastMeasurementAt, let ended = NativeSpectrumTimeline.date(utc) else { return false }
            return (-1...RemoteDualModel.measurementFreshnessInterval).contains(now.timeIntervalSince(ended))
        }
        if model.analyzer?.isRFExplorer3G == true {
            let reception = model.rfExplorerReception(at: now)
            if reception.phase == .recording { return "Идёт запись" }
            if let receiver = model.worker(for: model.receiver?.id), receiving(receiver) {
                return "Идёт запись AR-DV1"
            }
            switch reception.phase {
            case .waiting: return "Ожидается первая запись"
            case .stopped: return "Запись RF Explorer остановлена"
            default: return "Запись не подтверждена"
            }
        }
        let workers = [model.analyzer?.id, model.receiver?.id].compactMap { model.worker(for: $0) }
        guard !workers.isEmpty else { return "Запись не подтверждена" }
        let active = workers.filter(\.alive)
        guard !active.isEmpty else { return "Запись остановлена" }
        if active.contains(where: receiving) { return "Запись идёт" }
        if active.allSatisfy({ $0.state == "running" && $0.measurements == 0 }) { return "Ожидается первая запись" }
        return "Запись не подтверждена"
    }
    private func activity(_ stream: String?, at now: Date) -> String {
        guard let stream else { return "не выбран" }
        guard model.coreStatusCurrent(at: now) else { return "связь не подтверждена" }
        if model.analyzer?.isRFExplorer3G == true, PlatformExactID.same(model.analyzer?.id, stream) {
            return model.rfExplorerReception(at: now).title
        }
        guard model.workerStatusCurrent(at: now), let worker = model.worker(for: stream) else { return "приём не подтверждён" }
        if worker.stopping == true { return "останавливается" }
        if worker.state == "degraded" || worker.state == "error" { return "ошибка приёма" }
        return worker.alive ? "приём идёт" : "остановлен"
    }
    private func guardLabel(verified: Bool) -> String {
        NativeContinuityLabels.guardState(workspace.project["state"].text,
            coreReachable: model.coreReachable, selected: !workspace.selected.isEmpty,
            statusVerified: verified, armed: workspace.isArmed)
    }

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            let verified = workspace.projectStatusIsCurrent()
            let coreCurrent = model.coreStatusCurrent(at: context.date)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 16) {
                    HStack(spacing: 4) {
                        Image(systemName: "network").accessibilityHidden(true)
                        Text(coreCurrent ? "Ядро на связи" : "Нет подтверждённой связи с ядром")
                            .accessibilityIdentifier("continuity.core")
                    }
                        .foregroundStyle(coreCurrent ? Color.green : Color.orange)
                    Text(recordingLabel(at: context.date))
                        .accessibilityIdentifier("continuity.recording")
                    Text(archiveLabel(at: context.date))
                        .accessibilityIdentifier("continuity.archive")
                    if model.allowsProjectControls(in: workspace) {
                        Text(guardLabel(verified: verified))
                            .accessibilityIdentifier("continuity.guard")
                    }
                    Spacer(minLength: 0)
                    Button("Диагностика") { details.toggle() }.controlSize(.mini)
                        .popover(isPresented: $details) {
                            VStack(alignment: .leading, spacing: 8) {
                                if model.allowsProjectControls(in: workspace) { Text(coverage(verified: verified)) }
                                Text(model.eventStatus).textSelection(.enabled)
                                if model.measurementSource != nil { Button("Исходное событие…") { model.exportMeasurementSource() } }
                            }.padding().frame(width: 380)
                        }
                }.font(.caption).lineLimit(1)
                HStack(spacing: 16) {
                    if let analyzer = model.analyzer {
                        Text(analyzer.device + " · " + activity(analyzer.id, at: context.date)).accessibilityIdentifier("continuity.analyzer")
                    }
                    if model.allowsProjectControls(in: workspace) {
                        if let receiver = model.receiver {
                            Text("AR-DV1 · " + activity(receiver.id, at: context.date)).accessibilityIdentifier("continuity.receiver")
                        }
                        Text(coverage(verified: verified)).help(coverage(verified: verified))
                            .accessibilityIdentifier("continuity.coverage")
                        Button("По полосам") { showBands.toggle() }
                            .controlSize(.mini).accessibilityIdentifier("continuity.bands")
                            .popover(isPresented: $showBands) {
                                ScrollView {
                                    NativeBandCoveragePane(status: workspace.status, sessionID: model.selectedSessionID,
                                                           verified: model.coreReachable && verified)
                                        .padding(14).frame(maxWidth: .infinity, alignment: .leading)
                                }.frame(width: 410, height: 280)
                            }
                    }
                    Spacer(minLength: 0)
                    if model.receiver?.isCyclicARDV1 == true {
                        Text(model.latestObservation.map { "Последняя точка · " + $0.interval.endedAt } ?? "Последняя точка · нет данных")
                    } else if let time = model.acquisitionSweepTime {
                        let age = context.date.timeIntervalSince(time)
                        Text(age >= 0 ? "Последний свип: \(Int(min(age, Double(Int.max / 2)))) с назад" : "Последний свип: время в будущем")
                    } else {
                        Text("Последний свип: нет данных")
                    }
                }.font(.caption).lineLimit(1)
                if model.displayArchiveCapacity?.measurementWritesBlocked == true {
                    Label("Запись измерений заблокирована. Проверьте хранилище.", systemImage: "exclamationmark.octagon.fill")
                        .font(.callout).foregroundStyle(.red)
                }
                if let issue = model.measurementDisplayIssue { Text(issue.message).font(.caption).foregroundStyle(.orange) }
                if let notice = model.eventGapNotice {
                    HStack {
                        Label(notice, systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                        Button("Понятно") { model.eventGapNotice = nil }
                    }.font(.caption)
                }
            }.padding(.horizontal, 10).padding(.vertical, 3)
        }
    }
}
