import SwiftUI
import SpektrKomandy
import AppKit

struct ContentView: View {
    @State private var route: NativeWizardRoute
    private let supportsWizard: Bool
    @State private var model: RemoteDualModel
    @StateObject private var workspace: MonitoringWorkspaceModel
    @StateObject private var nodeConnection = NativeNodeConnectionModel()
    @StateObject private var localService = NativeLocalService()
    @State private var showRCPreparation = false
    @State private var trainingDutyDraft: NativeRCPreparationDraft?
    @State private var setupExpanded = false
    @State private var developmentCore = NativeDevelopmentCore()
    @State private var developmentConnectionTask: Task<Void, Never>?
    @State private var windowClosed = false
    @AppStorage("native.workspace") private var legacyWorkspaceMode = NativeWorkspace.monitoring.rawValue
    private var workspaceMode: String {
        navigation.destination.research == true ? NativeWorkspace.research.rawValue : NativeWorkspace.monitoring.rawValue
    }
    private var mode: NativeWorkspace { NativeWorkspace(rawValue: workspaceMode) ?? .monitoring }

    init() {
        let initial = NativeWizardRoute.initial(
            namespace: Bundle.main.infoDictionary?["ORIDevelopmentArchiveNamespace"] as? String,
            isRC: NativeLocalService.isPersonalRC, acceptance: NativeAcceptanceTrace.shared != nil)
        _route = State(initialValue: initial)
        supportsWizard = initial == .setup
        let workspace = MonitoringWorkspaceModel()
        _workspace = StateObject(wrappedValue: workspace)
        let remote = RemoteDualModel(requireRuntimeOwner: NativeLocalService.isPersonalRC, onArchiveContextReset: { [weak workspace] watermark in
            workspace?.resetArchiveContext(watermark: watermark)
        })
        if let evidence=NativeAcceptanceTrace.shared {remote.serverURL=evidence.profile.coreURL}
        else if NativeLocalService.isPersonalRC { remote.serverURL = NativeLocalService.endpoint }
        _model = State(initialValue: remote)
    }

    @AppStorage("native.workbench.tab") private var legacyTab = "range"
    @AppStorage("native.console.navigation.v1") private var savedNavigation = Data()
    @State private var navigation = NativeConsoleNavigation()
    @State private var restoredNavigation = false
    @State private var sourceSheet: PlatformSweep?
    @State private var prepareAfterSettings = false
    @State private var zs407Display = NativeZS407GuardDisplay()

    private var showGuard: Bool { model.allowsProjectControls(in: workspace) }

    private var consoleContext: NativeConsoleContext {
        .init(server: model.client?.baseURL.root.absoluteString ?? "", project: workspace.selected,
              session: model.selectedSessionID, stream: model.analyzer?.id ?? model.receiver?.id ?? "")
    }

    private var canOpenWizard: Bool {
        !model.busy && !developmentCore.busy && !nodeConnection.isBusy &&
            !model.workers.contains(where: { $0.alive }) &&
            (!model.connected || developmentCore.endpoint == model.connectedServerURL)
    }

    private var wizardButton: some View {
        Button("Мастер", systemImage: "wand.and.stars") { route = .setup }
            .disabled(!canOpenWizard)
            .help(canOpenWizard ? "Подключить tinySA и начать обучение" : "Сначала завершите приём или отключитесь от другого узла")
            .accessibilityIdentifier("wizard.reopen")
    }

    private var simpleMonitor: some View {
        VStack(spacing: 0) {
            HStack(spacing: 14) {
                Label("Наблюдение", systemImage: "waveform.path.ecg").font(.headline)
                Spacer()
                wizardButton
                Button("Все функции", systemImage: "slider.horizontal.3") {
                    navigation.destination.page = .observation
                    route = .console
                }.accessibilityIdentifier("wizard.console")
            }.padding(.horizontal, 18).padding(.vertical, 12)
            Divider()
            NativeZS407GuardAlerts(model: model, display: zs407Display)
            if let stream = model.analyzer, let plan = stream.zs407Survey, model.session?.streams.count == 1,
               PlatformExactID.same(model.session?.id, model.selectedSessionID) {
                NativeZS407GuardPane(model: model, stream: stream, survey: plan, display: zs407Display, guided: true)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ContentUnavailableView("Приём недоступен", systemImage: "cable.connector",
                    description: Text("Проверьте подключение tinySA и откройте мастер."))
            }
        }
    }

    @ViewBuilder private var content: some View {
        switch route {
        case .setup:
            NativeZS407Wizard(model: model, core: developmentCore, connection: nodeConnection) { next, page in
                navigation.destination.page = page
                route = next
            }
        case .monitor: simpleMonitor
        case .console: console
        }
    }

    private var console: some View {
        VStack(spacing: 0) {
            if let evidence=NativeAcceptanceTrace.shared {
                Text((evidence.profile.phase == "ui-test" ? "UI-автотест · синтетические данные · " : "Приёмочный тест · "+evidence.profile.phase+" · ")+evidence.profile.runID)
                    .font(.caption).foregroundStyle(.orange).accessibilityIdentifier("engineering.scope")
            }
            HStack(spacing: 12) {
                Label {
                    Text("Двойной обзор")
                } icon: {
                    if let icon = NSImage(named: NSImage.applicationIconName) {
                        Image(nsImage: icon)
                            .resizable()
                            .scaledToFit()
                            .frame(width: 28, height: 28)
                            .accessibilityHidden(true)
                    } else {
                        Image(systemName: "waveform.path")
                    }
                }.font(.headline)
                Picker("Рабочая область", selection: Binding(get: { navigation.destination.page },
                    set: { navigation.destination.page = $0 })) {
                    ForEach(NativeConsolePage.allCases, id: \.self) { Text($0.title).tag($0) }
                }.pickerStyle(.segmented).labelsHidden().frame(maxWidth: 430)
                    .accessibilityIdentifier("workbench.navigation")
                Spacer(minLength: 0)
                if supportsWizard { wizardButton }
                Button("Настройки", systemImage: "gearshape") { navigation.destination.settings = .connection }
                    .accessibilityIdentifier("workbench.settings")
            }.fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal, 10).padding(.vertical, 6).controlSize(.small)
            Divider()
            NativeOperatorHeader(model: model, setupExpanded: $setupExpanded, workspace: mode,
                                 openWorkspace: { navigation.destination.settings = .guardSettings })
            NativeZS407GuardAlerts(model: model, display: zs407Display)
            if navigation.destination.page != .duty {
                if showGuard {
                    NativeObservationActions(model: model, workspace: workspace, prepare: presentPreparation,
                        settings: { navigation.destination.settings = $0 })
                } else if !model.hasZS407 {
                    Button("Подготовить дежурство…", action: presentPreparation).disabled(!model.connected)
                        .accessibilityIdentifier("preparation.open")
                }
            }
            Group {
                switch navigation.destination.page {
                case .observation:
                    HSplitView {
                        if let stream = model.analyzer, stream.isZS407, let survey = stream.zs407Survey,
                           model.session?.streams.count == 1,
                           PlatformExactID.same(model.session?.id, model.selectedSessionID) {
                            NativeZS407GuardPane(model: model, stream: stream, survey: survey, display: zs407Display)
                                .id([PlatformExactID(model.serverURL), PlatformExactID(model.selectedSessionID),
                                     stream.exactID, PlatformExactID(String(model.connectionGeneration)),
                                     PlatformExactID(model.worker(for: stream.id)?.startedAt ?? "")])
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                        } else if let receiver = model.receiver, receiver.isCyclicARDV1, let client = model.client {
                            NativeReceiverPanoramaPane(model: model, workspace: workspace, client: client,
                                stream: receiver, session: model.selectedSessionID)
                                .id([PlatformExactID(model.selectedSessionID), PlatformExactID(receiver.id), PlatformExactID(String(model.connectionGeneration))])
                                .frame(minWidth: 520, maxWidth: .infinity, maxHeight: .infinity)
                        } else {
                            RemoteUltraPane(model: model, research: true, scanBands: currentScanBands,
                                            bandPlanWorkspace: showGuard ? workspace : nil, compact: true)
                                .frame(minWidth: 620, maxWidth: .infinity, maxHeight: .infinity)
                        }
                        if showGuard {
                            NativeGuardSignalsPane(workspace: workspace,
                                openGuard: { navigation.destination.settings = .guardSettings }, compact: true, research: mode == .research,
                                openReceiver: { navigation.destination.settings = .receiver }, remote: model)
                                .frame(minWidth: 300, idealWidth: 350, maxWidth: 540, maxHeight: .infinity)
                                .accessibilityElement(children: .contain)
                                .accessibilityIdentifier("observation.events")
                        }
                    }
                case .archive:
                    if let receiver = model.receiver, receiver.isCyclicARDV1, let client = model.client {
                        NativeReceiverPanoramaPane(model: model, workspace: workspace, client: client, stream: receiver,
                            session: model.selectedSessionID)
                            .id([PlatformExactID(model.selectedSessionID), PlatformExactID(receiver.id), PlatformExactID(String(model.connectionGeneration))])
                    } else { NativeArchivePage(model: model, openSpectrum: { navigation.destination.page = .observation }) }
                case .duty:
                    NativeDutyEvidencePane(model: model)
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
            Divider()
            NativeContinuityBar(model: model, workspace: workspace)
        }
        .focusedSceneValue(\.nativeConsoleActions, NativeConsoleActions(
            observe: { navigation.destination.page = .observation },
            archive: { navigation.destination.page = .archive },
            duty: { navigation.destination.page = .duty },
            settings: { navigation.destination.settings = .connection },
            prepare: presentPreparation))
        .background(NativeMonitoringLifecycle(model: model, workspace: workspace))
    }

    var body: some View {
        content
        .background(Color(nsColor: .windowBackgroundColor))
        .frame(minWidth: route == .setup ? 780 : 1000, minHeight: route == .setup ? 590 : 700)
        .task {
            await NativeConsoleServiceWatch.run(enabled: NativeLocalService.isPersonalRC,
                                               inspect: { await localService.inspect() })
        }
        .onChange(of: consoleContext, initial: true) { _, context in
            let migrateMode = !restoredNavigation && savedNavigation.isEmpty
            if !restoredNavigation {
                navigation = (try? JSONDecoder().decode(NativeConsoleNavigation.self, from: savedNavigation)) ?? NativeConsoleNavigation()
                navigation.destination.settings = nil
                restoredNavigation = true
            }
            navigation.activate(context, legacyTab: legacyTab)
            if route != .console { navigation.destination.settings = nil }
            if migrateMode { navigation.destination.research = legacyWorkspaceMode == NativeWorkspace.research.rawValue }
        }
        .onChange(of: navigation) { _, value in
            var stored = value
            stored.destination.settings = nil
            if let data = try? JSONEncoder().encode(stored) { savedNavigation = data }
        }
        .onChange(of: setupExpanded) { _, expanded in
            if expanded { navigation.destination.settings = .connection; setupExpanded = false }
        }
        .sheet(item: Binding(get: { navigation.destination.settings }, set: { navigation.destination.settings = $0 }),
               onDismiss: {
                   if prepareAfterSettings { prepareAfterSettings = false; showRCPreparation = model.connected }
               }) { section in
            NativeConsoleSettingsPane(model: model, workspace: workspace, workspaceMode: Binding(
                get: { workspaceMode },
                set: { navigation.destination.research = $0 == NativeWorkspace.research.rawValue }),
                                      initialSection: section, access: nodeConnection.authorizedNode?.access) { devicesPage }
        }
        .onChange(of: workspace.signalOriginal) { _, sweep in
            guard navigation.destination.settings == nil, let sweep else { return }
            if PlatformExactID.same(sweep.sessionId, model.selectedSessionID),
               PlatformExactID.same(sweep.streamId, model.analyzer?.id ?? "") {
                model.reviewedSweep = sweep; model.reviewedSweepRequest = UUID()
            } else { sourceSheet = sweep }
            workspace.clearSignalOriginal()
        }
        .sheet(item: $sourceSheet) { NativeGuardOriginalPane(sweep: $0) }
        .onChange(of: model.reviewedSweepRequest) { _, _ in if model.reviewedSweep != nil { navigation.destination.page = .observation } }
        .sheet(isPresented: Binding(get: { navigation.destination.settings == nil && model.showFrequencyHistory }, set: { model.showFrequencyHistory = $0 })) { NativeFrequencyHistoryPane(model:model) }
        .sheet(isPresented: $showRCPreparation, onDismiss: { trainingDutyDraft = nil }) {
            NativeRCPreparationPane(model: model, workspace: workspace, initialDraft: trainingDutyDraft)
        }
        .sheet(isPresented: Binding(get: { navigation.destination.settings == nil && model.showSerialForm }, set: { model.showSerialForm = $0 })) { RemoteSerialSessionPane(model: model, workspace: workspace) }
        .sheet(isPresented: Binding(get: { navigation.destination.settings == nil && model.showTinySAControl }, set: { model.showTinySAControl = $0 })) {
            if let analyzer = model.tinySAAnalyzer {
                RemoteTinySAControlPane(server: model.serverURL, sessionID: model.selectedSessionID, streamID: analyzer.id,
                    client: model.client, access: nodeConnection.authorizedNode?.access)
            }
        }
        .background(WindowCloseObserver {
            windowClosed = true
            developmentConnectionTask?.cancel()
            developmentConnectionTask = nil
            nodeConnection.cancel()
            model.disconnect()
            // Retain the owner until exit is confirmed, even if the first stop times out.
            let core = developmentCore
            Task {
                while core.ownsProcess || core.busy {
                    await core.stop()
                    if core.ownsProcess { try? await Task.sleep(for: .seconds(1)) }
                }
            }
        })
        .task {
            guard let evidence=NativeAcceptanceTrace.shared else{return}
            NSApp.activate(ignoringOtherApps:true)
            if evidence.profile.phase=="load" || evidence.profile.phase=="ui-test" {
                navigation.destination.page = .observation; model.connect()
                await model.reloadSessions()
                model.selectSession(evidence.profile.warmupSessionID ?? evidence.profile.sessionID)
            }
            let root=URL(fileURLWithPath:evidence.profile.outputDirectory)
            if evidence.profile.phase == "ui-test",
               let request = try? String(contentsOf: root.appendingPathComponent("training-window.request"), encoding: .utf8),
               request == evidence.profile.runID {
                await NativeTrainingWindowCapture.run(profile: evidence.profile, model: model, workspace: workspace) { draft in
                    trainingDutyDraft = draft
                    presentPreparation()
                }
                NSApp.terminate(nil)
                return
            }
            var switched=false
            var serviceStopHandled=false
            while !Task.isCancelled {
                if evidence.profile.phase=="hardware",!serviceStopHandled,
                   let value=try? String(contentsOf:root.appendingPathComponent("service-stop.request"),encoding:.utf8),
                   value.trimmingCharacters(in:.whitespacesAndNewlines)==evidence.profile.runID {
                    serviceStopHandled=true
                    await NativeAcceptanceServiceCleanup.finish(service:localService){successful,message in
                        evidence.serviceStopped(successful:successful,message:message)
                    }
                    if localService.phase == .stopped {NSApp.terminate(nil);return}
                }
                if !switched,let value=try? String(contentsOf:root.appendingPathComponent("use-workload.request"),encoding:.utf8),
                   value.trimmingCharacters(in:.whitespacesAndNewlines)==evidence.profile.runID {
                    switched=true;model.selectSession(evidence.profile.sessionID)
                    await model.reloadSessions()
                }
                if let value=try? String(contentsOf:root.appendingPathComponent("ui-stop.request"),encoding:.utf8),
                   value.trimmingCharacters(in:.whitespacesAndNewlines)==evidence.profile.runID {
                    NSApp.terminate(nil);return
                }
                do {try await Task.sleep(for:.milliseconds(100))}catch{return}
            }
        }
        .onChange(of: workspaceMode) { _, value in
            NativeAcceptanceTrace.shared?.record("workspace.changed", ["value": NativeWorkspace(rawValue: value)?.rawValue ?? "unknown"])
        }
        .onChange(of: model.coreReachable) { _, reachable in
            if reachable { setupExpanded = false }
        }
        .onChange(of: model.serverURL) { _, _ in cancelSupersededDevelopmentStartup() }
        .onChange(of: model.connected) { _, _ in cancelSupersededDevelopmentStartup() }
        .onChange(of: nodeConnection.phase) { _, _ in cancelSupersededDevelopmentStartup() }
        .onChange(of: localService.status?.instanceID) { _, owner in
            guard NativeLocalService.isPersonalRC else { return }
            nodeConnection.cancel()
            model.observeVerifiedRuntimeOwner(owner)
            if owner != nil { connectLocalService() }
        }
    }

    private var currentScanBands: [MonitoringValue] {
        let project = workspace.project
        guard !model.selectedSessionID.isEmpty,
              PlatformExactID.same(project["active_session_id"].text, model.selectedSessionID) else { return [] }
        return project["scan_plan"]["config"]["bands"].items
    }

    private func presentPreparation() {
        if !model.connected {
            prepareAfterSettings = true; navigation.destination.settings = .connection
        } else if navigation.destination.settings != nil {
            prepareAfterSettings = true; navigation.destination.settings = nil
        } else { showRCPreparation = true }
    }

    private var devicesPage: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if NativeLocalService.isPersonalRC {
                    NativeLocalServicePane(service: localService, connect: connectLocalService,
                        disconnect: { nodeConnection.cancel(); model.disconnect() })
                    NativeConnectionPane(model: model, connection: nodeConnection, localServiceRequired: true,
                        localServiceReady: localService.status != nil, onLocalConnect: connectLocalService)
                } else {
                    NativeDevelopmentCorePane(core: developmentCore, model: model, connection: nodeConnection,
                        connectionTask: $developmentConnectionTask, windowClosed: $windowClosed)
                    NativeConnectionPane(model: model, connection: nodeConnection)
                }
                if model.receiver != nil { RemoteArPane(model: model).frame(minHeight: 320) }
            }.padding(12)
        }
    }

    private func cancelSupersededDevelopmentStartup() {
        // Changes made by another connection control supersede an outstanding launch.
        // Once ready, the pane's preflight checks protect its own connection handoff.
        if developmentCore.phase == .starting { developmentConnectionTask?.cancel() }
    }

    private func connectLocalService() {
        guard let owner = localService.status?.instanceID else { return }
        model.serverURL = NativeLocalService.endpoint
        Task {
            if let node = await nodeConnection.preflight(server: model.serverURL, runtimeInstanceID: owner),
               localService.status?.instanceID == owner, nodeConnection.accepts(node) {
                model.connect(using: node.client)
            }
        }
    }
}

extension View {
    /// Keep presentation and project polling alive while changing workspace tabs.
    func workbenchVisible(_ visible: Bool) -> some View {
        self.opacity(visible ? 1 : 0).allowsHitTesting(visible).accessibilityHidden(!visible)
            .frame(maxWidth: visible ? .infinity : 0, maxHeight: visible ? .infinity : 0).clipped()
    }
}
