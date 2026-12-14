import Foundation
import Testing
import SpektrKomandy
@testable import DvoynoyObzorSession

@Suite struct NativeRFExplorerTests {
    private final class Core {
        let port = "/dev/cu.usbserial-fixture"
        private let lock = NSLock()
        private var actions: [String] = []
        private var created = false
        private var running = false
        private var acquiring = false
        private var holdSessionStart: Bool
        private var failNextWorker: Bool
        let survey: Bool
        let zs407: Bool
        let wizard: Bool
        private var zs407Supported = true
        func removeZS407Support() { lock.withLock { zs407Supported = false } }
        private var pendingStart: NativeNodeConnectionTests.Stub?
        var startIsPending: Bool { lock.withLock { pendingStart != nil } }
        var posted: [String] { lock.withLock { actions } }
        let timestamp = ISO8601DateFormatter().string(from: Date())

        init(holdSessionStart: Bool = false, failNextWorker: Bool = false, survey: Bool = false, zs407: Bool = false,
             wizard: Bool = false) {
            self.holdSessionStart = holdSessionStart
            self.failNextWorker = failNextWorker
            self.survey = survey
            self.zs407 = zs407 || wizard
            self.wizard = wizard
        }

        func releaseSessionStart() throws {
            let stub = lock.withLock {
                holdSessionStart = false
                defer { pendingStart = nil }
                return pendingStart
            }
            if let stub { try reply(stub) }
        }

        private var sweep: [String: Any] {
            var settings: [String: Any] = ["detector": survey ? "normal" : "max_hold",
                "rbw_hz": survey ? 15_000 : 10_000, "active_input": "right", "active_board": "expansion",
                "board_min_hz": 15_000_000, "board_max_hz": 2_700_000_000,
                "settings_readback": true, "settings_source": "device_readback"]
            if survey {
                settings["survey"] = ["start_hz": 100_000_000, "stop_hz": 400_000_000, "step_hz": 10_000,
                    "pass": 2, "tile": 1, "tiles": 268, "pass_id": "run-2"] as [String: Any]
            }
            return ["id": "captured", "session_id": "rf", "stream_id": "source", "level_unit": "dBm",
             "interval": ["started_at": timestamp, "ended_at": timestamp],
             "settings": settings,
             "frequencies_hz": (0..<112).map { 100_000_000 + $0 * 10_000 },
             "levels": (0..<112).map { -100.0 + Double($0 % 9) / 2 }]
        }

        func reply(_ stub: NativeNodeConnectionTests.Stub) throws {
            try lock.withLock {
                let path = stub.request.url!.path
                let sessionPath = "/api/v1/sessions/rf"
                let workerPath = sessionPath + "/streams/source"
                if holdSessionStart, stub.request.httpMethod == "POST", path == sessionPath + "/start" {
                    pendingStart = stub
                    return
                }
                if stub.request.httpMethod == "POST" {
                    actions.append(path)
                    if failNextWorker, path == workerPath + "/start" {
                        failNextWorker = false
                        try stub.reply([:], status: 503)
                        return
                    }
                    switch path {
                    case "/api/v1/sessions": created = true
                    case sessionPath + "/start": running = true
                    case workerPath + "/start": acquiring = true
                    case workerPath + "/stop": acquiring = false
                    default: break
                    }
                }
                var streamSettings: [String: Any] = ["adapter": "rf-explorer-3g-serial"]
                if zs407 {
                    streamSettings = ["adapter": "tinysa-serial", "receive_profile": PlatformTinySAProfile.zs407.rawValue]
                }
                if survey { streamSettings["survey_step_hz"] = 10_000 }
                if wizard {
                    streamSettings["period_s"] = 0.05
                    streamSettings["zs407_survey"] = ["start_hz": 88_000_000, "stop_hz": 108_000_000,
                        "step_hz": 100_000, "rbw_hz": 30_000, "ultra": false, "learn": 12, "margin_db": 15] as [String: Any]
                }
                let session: [String: Any] = ["id": "rf", "name": wizard ? "Охрана tinySA · мастер" : "RF Explorer",
                    "state": running ? "running" : "draft",
                    "streams": [["id": "source", "device": zs407 ? "tinySA Ultra+ ZS407" : "RF Explorer 3G Combo", "role": "spectrum_analyzer",
                        "level_unit": "dBm", "port": port, "capabilities": ["sweep","waterfall"],
                        "state": acquiring ? "connected" : "disconnected", "settings": streamSettings]]]
                var worker: [String: Any] = ["stream_id": "source", "state": acquiring ? "running" : "stopped", "alive": acquiring]
                if acquiring {
                    worker["started_at"] = timestamp
                    worker["measurements"] = 1
                    worker["first_measurement_at"] = timestamp
                    worker["last_measurement_at"] = timestamp
                }
                switch path {
                case "/api/v1/workers/counts":
                    try stub.reply(["sessions": created ? 1 : 0, "workers": acquiring ? 1 : 0,
                                    "alive": acquiring ? 1 : 0, "states": ["running": acquiring ? 1 : 0]])
                case "/api/v1/capabilities":
                    try stub.reply(["features": ["rf_explorer_3g_spectrum": true, "rf_explorer_10khz_survey": survey,
                        "explicit_serial_adapters": true, "tinysa_zs407_receive": zs407 && zs407Supported,
                        "tinysa_zs407_guard": wizard && zs407Supported, "graceful_device_stop": true]])
                case "/api/v1/sessions":
                    if stub.request.httpMethod == "POST" { try stub.reply(session) }
                    else { try stub.reply(created ? [session] : []) }
                case sessionPath, sessionPath + "/start": try stub.reply(session)
                case workerPath + "/start", workerPath + "/stop": try stub.reply(worker)
                case sessionPath + "/workers": try stub.reply([worker])
                case sessionPath + "/sweeps": try stub.reply([sweep])
                case sessionPath + "/sweeps/captured": try stub.reply(sweep)
                case sessionPath + "/sweep-summaries":
                    try stub.reply(["items": [["id": "captured", "session_id": "rf", "stream_id": "source",
                        "level_unit": "dBm", "point_count": 112, "min_frequency_hz": 100_000_000, "max_frequency_hz": 101_110_000,
                        "peak_frequency_hz": 100_080_000, "peak_level": -96,
                        "interval": ["started_at": timestamp, "ended_at": timestamp]]]])
                default: try stub.reply([], status: 404)
                }
            }
        }
    }

    @MainActor private func withConnectedCore(_ core: Core, localHost: String? = nil,
        perform: @MainActor (RemoteDualModel, PlatformClient) async throws -> Void) async throws {
        let host = localHost ?? "rf-\(UUID().uuidString.lowercased()).example"
        NativeNodeConnectionTests.Stub.register(host: host, handler: core.reply)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [NativeNodeConnectionTests.Stub.self]
        let model = RemoteDualModel()
        defer { model.disconnect(); NativeNodeConnectionTests.Stub.remove([host]) }
        model.serverURL = "https://\(host)"
        // Queued analysis tasks retain the client. Its transport owns the session until those references are released.
        let client = try PlatformClient(baseURL: model.serverURL, session: URLSession(configuration: configuration))
        model.connect(startPolling: false, using: client)
        for _ in 0..<400 where !model.coreReachable { try await Task.sleep(for: .milliseconds(5)) }
        #expect(model.coreReachable)
        try await perform(model, client)
    }

    @Test @MainActor func catalogRequestRetainedAcrossFixtureTeardownReceivesCancellation() async throws {
        var retained: PlatformClient?
        try await withConnectedCore(Core()) { _, client in retained = client }
        let client = try #require(retained)
        await #expect(throws: CancellationError.self) { try await client.measurementCatalog() }
    }

    @Test func explicitZS407DraftRequiresPortAndValidSingleWindow() throws {
        var draft = NativeZS407Draft()
        #expect(throws: PlatformError.self) { try draft.configuration() }
        draft.port = "sim://tiny"
        #expect(throws: PlatformError.self) { try draft.configuration() }
        draft.port = "/dev/cu.usbserial-fixture"
        draft.startMHz = "88,5"
        draft.points = "290"
        draft.rbwHz = 10_000
        let expected = try PlatformSerialReceiveConfiguration(startHz: 88_500_000, stopHz: 108_000_000,
                                                               points: 290, rbwHz: 10_000)
        #expect(try draft.configuration() == expected)
        for invalid in ["0", "1", "291", "two"] {
            draft.points = invalid
            #expect(throws: PlatformError.self) { try draft.configuration() }
        }
        draft.points = "201"
        draft.stopMHz = "801"
        #expect(throws: PlatformError.self) { try draft.configuration() }
    }

    @Test @MainActor func explicitZS407DraftAndStartAreSeparateReceiveOnlyActions() async throws {
        let core = Core(zs407: true)
        try await withConnectedCore(core) { model, _ in
            model.tinySAPort = "other-analyzer"
            model.receiverPort = "other-receiver"
            model.showTinySAControl = true
            model.createSerialSession(zs407Port: core.port)
            for _ in 0..<400 where model.busy { try await Task.sleep(for: .milliseconds(5)) }
            #expect(core.posted == ["/api/v1/sessions"])
            #expect(model.hasZS407)
            #expect(!model.showTinySAControl && model.tinySAAnalyzer == nil)
            #expect(!model.allowsProjectControls(in: MonitoringWorkspaceModel()))
            #expect(model.analyzer?.port == core.port && model.receiver == nil)
            model.startStream(model.analyzer)
            for _ in 0..<400 where model.busy { try await Task.sleep(for: .milliseconds(5)) }
            #expect(core.posted == ["/api/v1/sessions", "/api/v1/sessions/rf/start", "/api/v1/sessions/rf/streams/source/start"])
            #expect(model.worker(for: "source")?.alive == true)
            model.stopStream(model.analyzer)
            for _ in 0..<400 where model.busy { try await Task.sleep(for: .milliseconds(5)) }
            #expect(core.posted.last == "/api/v1/sessions/rf/streams/source/stop")
            #expect(model.worker(for: "source")?.alive == false)
        }
    }

    @Test @MainActor func zs407RevalidatesNodeBeforeStartingDraft() async throws {
        let core = Core(zs407: true)
        try await withConnectedCore(core) { model, _ in
            model.createSerialSession(zs407Port: core.port)
            for _ in 0..<400 where model.busy { try await Task.sleep(for: .milliseconds(5)) }
            #expect(model.hasZS407)
            core.removeZS407Support()
            model.startWorkers()
            for _ in 0..<400 where model.busy { try await Task.sleep(for: .milliseconds(5)) }
            #expect(core.posted == ["/api/v1/sessions"])
            #expect(model.errorText?.contains("ZS407") == true)
        }
    }

    @Test @MainActor func wizardRetriesOpenInSameSessionWithoutStoppingActiveReception() async throws {
        let core = Core(failNextWorker: true, wizard: true)
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 108_000_000, stepHz: 100_000)
        try await withConnectedCore(core, localHost: "127.58.81.1") { model, _ in
            do {
                try await model.startWizardSurvey(port: core.port, plan: plan)
                Issue.record("A failed port open must not dismiss the wizard.")
            } catch is PlatformError {}
            #expect(!model.busy)
            #expect(model.session?.state == "running")
            #expect(model.worker(for: "source")?.alive != true)

            try await model.startWizardSurvey(port: core.port, plan: plan)
            #expect(model.selectedSessionID == "rf")
            #expect(model.analyzer?.zs407Survey == plan)
            #expect(model.worker(for: "source")?.alive == true)
            #expect(!model.busy)
            do {
                try await model.startWizardSurvey(port: core.port, plan: plan)
                Issue.record("An active worker must not be interrupted or duplicated.")
            } catch PlatformError.invalidCommand(_) {}
            #expect(core.posted == ["/api/v1/sessions", "/api/v1/sessions/rf/start",
                "/api/v1/sessions/rf/streams/source/start", "/api/v1/sessions/rf/streams/source/start"])
        }
    }

    @Test @MainActor func wizardRejectsRemoteNodesInvalidPortsAndMissingGuardSupport() async throws {
        let core = Core(wizard: true)
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 108_000_000, stepHz: 100_000)
        try await withConnectedCore(core) { model, _ in
            do {
                try await model.startWizardSurvey(port: core.port, plan: plan)
                Issue.record("The wizard must never send a local USB port to a remote node.")
            } catch PlatformError.invalidCommand(_) {}
        }
        try await withConnectedCore(core, localHost: "127.58.81.2") { model, _ in
            for invalid in ["", "sim://tiny", "/dev/cu.", "/dev/cu.usbmodem/../disk0"] {
                do {
                    try await model.startWizardSurvey(port: invalid, plan: plan)
                    Issue.record("Expected a valid local serial port.")
                } catch PlatformError.invalidCommand(_) {}
            }
            core.removeZS407Support()
            do {
                try await model.startWizardSurvey(port: core.port, plan: plan)
                Issue.record("The node must confirm the guard capability before creating a session.")
            } catch PlatformError.invalidCommand(_) {}
            #expect(!model.busy)
            #expect(core.posted.isEmpty)
        }
    }

    @Test @MainActor func wizardNeverOpensAfterNodeChangesDuringSessionStart() async throws {
        let core = Core(holdSessionStart: true, wizard: true)
        let plan = try PlatformZS407Survey(startHz: 88_000_000, stopHz: 108_000_000, stepHz: 100_000)
        try await withConnectedCore(core, localHost: "127.58.81.3") { model, _ in
            let task = Task { try await model.startWizardSurvey(port: core.port, plan: plan) }
            for _ in 0..<400 where !core.startIsPending { try await Task.sleep(for: .milliseconds(5)) }
            #expect(core.startIsPending)
            #expect(model.busy)
            model.disconnect()
            try core.releaseSessionStart()
            do {
                try await task.value
                Issue.record("The previous node should be stale.")
            } catch is CancellationError {}
            #expect(!model.busy)
            #expect(model.session == nil)
            #expect(core.posted == ["/api/v1/sessions", "/api/v1/sessions/rf/start"])
        }
    }

    @Test func formChoosesWholeInputOrBothMHzBoundsWithoutCarryingOverTheSurveyStep() throws {
        var draft = NativeRFExplorerDraft()
        #expect(draft.port.isEmpty)
        #expect(throws: PlatformError.self) { try draft.configuration() }
        draft.port = "/dev/cu.usbserial-fixture"
        let follow = try PlatformRFExplorerConfiguration(port: draft.port)
        #expect(try draft.configuration() == follow)
        draft.mode = .survey
        let full = try PlatformRFExplorerConfiguration(port: draft.port, surveyStepHz: 10_000)
        #expect(try draft.configuration() == full)
        draft.customSurveyRange = true
        draft.startMHz = "100"
        #expect(throws: PlatformError.self) { try draft.configuration() }
        draft.stopMHz = "400"
        let custom = try PlatformRFExplorerConfiguration(port: draft.port,
            startHz: 100_000_000, stopHz: 400_000_000, surveyStepHz: 10_000)
        #expect(try draft.configuration() == custom)
        draft.customSurveyRange = false
        #expect(try draft.configuration() == full)
        draft.mode = .window
        draft.stopMHz = "101,110"
        let window = try PlatformRFExplorerConfiguration(port: draft.port, startHz: 100_000_000, stopHz: 101_110_000)
        #expect(try draft.configuration() == window)
        draft.mode = .instrument
        #expect(try draft.configuration() == follow)
    }

    @Test @MainActor func surveyShowsRecordedPassAndTileBesidePlannedRangeAndReadbackRBW() async throws {
        let core = Core(survey: true)
        try await withConnectedCore(core) { model, _ in
            let configuration = try PlatformRFExplorerConfiguration(port: core.port,
                startHz: 100_000_000, stopHz: 400_000_000, surveyStepHz: 10_000)
            let connected = await model.connectRFExplorer(configuration)
            #expect(connected)
            let sweep = try #require(model.displayInspectorSweeps.last)
            let progress = try #require(NativeRFExplorerSurveyProgress(sweep.settings?["survey"]))
            #expect(progress.startHz == 100_000_000 && progress.stopHz == 400_000_000 && progress.stepHz == 10_000)
            #expect(progress.pass == 2 && progress.tile == 1 && progress.tiles == 268 && progress.passID == "run-2")
            #expect(progress.tileLabel.contains("Проход 2") && progress.tileLabel.contains("окно 1 из 268"))
            #expect(sweep.frequenciesHz.last == 101_110_000)
            let description = NativeSpectrumRangeHeader.acquisitionDetails(sweep, rfExplorer: true)
            #expect(description.contains("Normal") && description.contains("текущий уровень"))
            #expect(description.contains("15000 Гц"))
        }
    }

    @Test func malformedSurveyProgressNeverBecomesAPassOrTileLabel() {
        let fields: [String: PlatformComparisonSetting] = ["start_hz": .number(100_000_000), "stop_hz": .number(400_000_000),
            "step_hz": .number(10_000), "pass": .number(2), "tile": .number(1), "tiles": .number(268),
            "pass_id": .string("run-2")]
        #expect(NativeRFExplorerSurveyProgress(nil) == nil)
        for (key, value): (String, PlatformComparisonSetting) in [("pass", .number(0)), ("tile", .number(269)),
            ("tile", .number(1.5)), ("tiles", .boolean(true)), ("pass_id", .string(""))] {
            var invalid = fields
            invalid[key] = value
            #expect(NativeRFExplorerSurveyProgress(.object(invalid)) == nil)
        }
    }

    @Test @MainActor func connectSelectsRFExplorerAndDisplaysPersistedBinsAfterStop() async throws {
        let core = Core()
        try await withConnectedCore(core) { model, client in
            let connected = await model.connectRFExplorer(try PlatformRFExplorerConfiguration(port: core.port))
            #expect(connected)
            #expect(model.selectedSessionID == "rf")
            #expect(model.isStandaloneRFExplorer)
            #expect(model.tinySAAnalyzer == nil)
            #expect(model.receiver == nil)
            #expect(model.sessions.map(\.id) == ["rf"])
            #expect(model.worker(for: "source")?.alive == true)
            #expect(core.posted == ["/api/v1/sessions", "/api/v1/sessions/rf/start", "/api/v1/sessions/rf/streams/source/start"])
            let sweep = try #require(model.displayInspectorSweeps.last)
            #expect(model.displayCurrent.count == 112)
            #expect(model.displayWaterfall.rows.last == sweep.levels)
            #expect(sweep.frequenciesHz.first == 100_000_000 && sweep.frequenciesHz.last == 101_110_000)
            let description = NativeSpectrumRangeHeader.acquisitionDetails(sweep, rfExplorer: true)
            #expect(description.contains("Max Hold") && description.contains("удержанный максимум"))
            #expect(NativeRFExplorerSurveyProgress(sweep.settings?["survey"]) == nil)
            #expect(description.contains("10000 Гц"))
            #expect(description.contains("правый вход SMA"))
            model.stopStream(model.analyzer)
            for _ in 0..<400 where model.busy { try await Task.sleep(for: .milliseconds(5)) }
            #expect(core.posted.last == "/api/v1/sessions/rf/streams/source/stop")
            #expect(model.worker(for: "source")?.alive == false)
            #expect(model.displayInspectorSweeps.last?.id == "captured")
            let archive = NativeArchiveBrowser()
            await archive.search(client: client, session: model.selectedSessionID, stream: "source", loadSources: true)
            #expect(archive.rows.first?.pointCount == 112)
            #expect(archive.sources.first == sweep)
        }
    }

    @Test @MainActor func changingSelectionDuringSessionStartKeepsSelectionAndDoesNotOpenPort() async throws {
        let core = Core(holdSessionStart: true)
        try await withConnectedCore(core) { model, _ in
            let configuration = try PlatformRFExplorerConfiguration(port: core.port)
            let connecting = Task { await model.connectRFExplorer(configuration) }
            for _ in 0..<400 where !core.startIsPending { try await Task.sleep(for: .milliseconds(5)) }
            #expect(core.startIsPending)
            model.selectSession("another")
            try core.releaseSessionStart()
            let connected = await connecting.value
            #expect(!connected)
            #expect(model.selectedSessionID == "another")
            #expect(!core.posted.contains("/api/v1/sessions/rf/streams/source/start"))
            #expect(!model.busy)
        }
    }

    @Test @MainActor func failedWorkerCanRestartInTheAlreadySelectedSession() async throws {
        let core = Core(failNextWorker: true)
        try await withConnectedCore(core) { model, _ in
            let connected = await model.connectRFExplorer(try PlatformRFExplorerConfiguration(port: core.port))
            #expect(!connected)
            #expect(model.errorText != nil)
            #expect(model.rfExplorerReception(at: Date()).phase == .failed)
            #expect(model.rfExplorerReception(at: Date()).recovery != nil)
            #expect(model.selectedSessionID == "rf")
            model.startStream(model.analyzer)
            for _ in 0..<400 where model.busy { try await Task.sleep(for: .milliseconds(5)) }
            #expect(model.worker(for: "source")?.alive == true)
            #expect(model.rfExplorerReception(at: Date()).phase == .recording)
            #expect(model.rfExplorerStartError == nil)
            #expect(core.posted == ["/api/v1/sessions", "/api/v1/sessions/rf/start",
                "/api/v1/sessions/rf/streams/source/start", "/api/v1/sessions/rf/streams/source/start"])
        }
    }

}
