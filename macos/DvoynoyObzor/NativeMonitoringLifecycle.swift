import SwiftUI
import SpektrKomandy

struct NativeMonitoringConnection: Equatable {
    let server: PlatformExactID
    let client: ObjectIdentifier?

    @MainActor init(_ model: RemoteDualModel) {
        let client = model.operatorClient
        server = PlatformExactID(client == nil ? "" : model.serverURL)
        self.client = client.map(ObjectIdentifier.init)
    }
}

/// Root-owned tasks continue while pages and inspectors come and go.
/// Nothing here opens a device or changes reception/guard state.
struct NativeMonitoringLifecycle: View {
    @Bindable var model: RemoteDualModel
    @ObservedObject var workspace: MonitoringWorkspaceModel
    @State private var sessionFollow = MonitoringProjectSessionFollowState()

    private var endpoint: String { model.operatorClient == nil ? "" : model.serverURL }

    @MainActor static func loadWorkspace(model: RemoteDualModel, workspace: MonitoringWorkspaceModel,
                                         scheduledFor scheduled: NativeMonitoringConnection? = nil) async {
        // Another task may connect between rendering and this task's start. Leave that
        // connection to its own task: SwiftUI cancels this one when the id changes, and
        // the replacement would skip loading while this request is still pending.
        if let scheduled, scheduled != NativeMonitoringConnection(model) { return }
        let client = model.operatorClient
        workspace.configure(client == nil ? "" : model.serverURL, client: client)
        guard client != nil else { return }
        async let capabilities: Void = workspace.loadMonitoringCapabilities()
        await workspace.load()
        await capabilities
        guard !Task.isCancelled, model.operatorClient === client else { return }
        await workspace.loadBandPlan()
    }

    var body: some View {
        let connection = NativeMonitoringConnection(model)
        Color.clear.frame(width: 0, height: 0).accessibilityHidden(true)
            .task(id: connection) {
                await Self.loadWorkspace(model: model, workspace: workspace, scheduledFor: connection)
            }
            .task(id: [PlatformExactID(endpoint), PlatformExactID(workspace.selected)]) {
                let server = endpoint, project = workspace.selected
                guard !server.isEmpty, !project.isEmpty else { return }
                await workspace.refreshStatus(syncConfiguration: true)
                await workspace.loadOperationsSettings()
                var tick = 0
                while !Task.isCancelled, workspace.matchesOperations(endpoint: server, projectID: project) {
                    await workspace.refreshStatus()
                    await workspace.pollSignalEvents()
                    await workspace.pollAlerts()
                    await workspace.refreshDuty()
                    if workspace.search["active"].bool == true || workspace.coverage == "restoring" {
                        await workspace.refreshSearch()
                    }
                    if tick % 6 == 0 { await workspace.refreshStorage() }
                    tick += 1
                    do { try await Task.sleep(for: .seconds(5)) } catch { return }
                }
            }
            .onChange(of: PlatformExactID(workspace.project["active_session_id"].text)) { _, id in
                if model.operatorClient != nil, let next = sessionFollow.sessionToFollow(endpoint: endpoint, projectID: workspace.selected,
                                                           activeSessionID: id.rawValue), model.allowsProjectControls(in: workspace) {
                    model.selectSession(next)
                    Task { await model.reloadSessions() }
                }
            }
            .onDisappear { workspace.configure("", client: nil) }
    }
}
