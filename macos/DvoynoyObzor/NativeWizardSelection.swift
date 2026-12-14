import Foundation
import SpektrKomandy

enum NativeWizardRoute: Equatable {
    case setup, monitor, console

    /// Other instrument bundles, automated acceptance and the supervised RC keep
    /// their normal launch flow. New ZS407 bundles use a private archive namespace.
    static func initial(namespace: String?, isRC: Bool, acceptance: Bool) -> Self {
        guard !isRC, !acceptance, namespace?.hasPrefix("ZS407") == true else { return .console }
        return .setup
    }
}

struct NativeWizardSelection {
    enum Range: Hashable {
        case full, fm
        var durations: [(passes: Int, label: String)] {
            switch self {
            case .full: [(12, "≈ 4 мин"), (30, "≈ 10 мин"), (90, "≈ 32 мин"), (170, "≈ 60 мин")]
            case .fm: [(12, "≈ 30 с"), (30, "≈ 1 мин"), (90, "≈ 4 мин"), (170, "≈ 7 мин")]
            }
        }

        // This describes the grid for matching archived visits. Only plan() below
        // accepts a live start and checks the physical review and Ultra opt-in.
        func grid(learn: Int) throws -> PlatformZS407Survey {
            switch self {
            case .full:
                return try .init(startHz: 100_000, stopHz: 6_000_000_000,
                                 stepHz: PlatformZS407Survey.fullRangeStepHz, rbwHz: 850_000,
                                 ultra: true, learn: learn)
            case .fm:
                return try .init(startHz: 88_000_000, stopHz: 108_000_000, stepHz: 100_000, learn: learn)
            }
        }
    }
    private(set) var ports: [NativeWizardPort] = []
    private(set) var selected: String?
    private(set) var range: Range = .full
    private(set) var choosingRange = false
    var ultra = false
    private var picked = false
    var port: NativeWizardPort? { ports.first { $0.path == selected } }
    var canStart: Bool { choosingRange && port != nil && (range == .fm || ultra) }

    /// A new device or an ambiguous automatic choice invalidates the review
    /// and its Ultra opt-in. Never transfer approval to a replacement port.
    mutating func refresh(_ next: [NativeWizardPort]) {
        let old = port
        ports = next
        if picked, old != nil, old == port { return }
        picked = false
        selected = NativeWizardPorts.suggested(next)
        if old != port { back() }
    }

    mutating func select(_ path: String?) {
        guard let path, ports.contains(where: { $0.path == path }) else {
            selected = nil; picked = false; back()
            return
        }
        if selected != path { back() }
        selected = path
        picked = true
    }

    mutating func review() {
        choosingRange = port != nil
        ultra = false
    }

    mutating func choose(_ value: Range) {
        if range != value { ultra = false }
        range = value
    }

    mutating func back() {
        ultra = false
        choosingRange = false
    }

    func plan(learn: Int = 12) throws -> PlatformZS407Survey {
        guard canStart else { throw PlatformError.invalidCommand("Проверьте прибор и подтвердите диапазон.") }
        return try range.grid(learn: learn)
    }
}

/// Only wizard training sessions can supply an earlier reference. Keep rules
/// with their site in the local core archive, never duplicate them in defaults.
struct NativeWizardVisit: Identifiable {
    let id, streamID: String
    let plan: PlatformZS407Survey
    let monitor: PlatformZS407Monitor
    let date: Date

    init?(_ session: PlatformSession, range: NativeWizardSelection.Range) {
        guard !session.id.isEmpty, session.streams.count == 1,
              session.metadata?["duty_plan"] == nil, session.metadata?["replay"]?.bool != true,
              session.name.hasPrefix("Охрана tinySA · мастер · "),
              let stream = session.streams.first, !stream.id.isEmpty, let plan = stream.zs407Survey,
              let monitor = stream.zs407Monitor, stream.matchesZS407(survey: plan),
              plan == (try? range.grid(learn: plan.learn)),
              let created = session.createdAt, let date = NativeSpectrumTimeline.date(created)
        else { return nil }
        self.id = session.id
        self.streamID = stream.id
        self.plan = plan
        self.monitor = monitor
        self.date = date
    }

    func phase(_ sweep: PlatformSweep?) -> String? {
        guard !monitor.reuse, let sweep, PlatformExactID.same(sweep.sessionId, id),
              PlatformExactID.same(sweep.streamId, streamID), sweep.levelUnit == "dBm",
              let settings = sweep.settings, settings["simulated"] == .boolean(false),
              case let .object(smart) = settings["smart_guard"],
              case let .string(value) = smart["phase"], ["armed", "partial"].contains(value) else { return nil }
        return value
    }
}

struct NativeWizardRule: Identifiable {
    typealias Rule = PlatformZS407Monitor.Rule
    let id = UUID()
    var name = ""
    var kind: Rule.Kind = .limit
    var start = "", stop = "", limit = "-60"

    init() {}
    init(_ saved: Rule) {
        name = saved.name
        kind = saved.kind
        start = NativeHistoryFrequencyInput.mhz(Int64(saved.startHz))
        stop = NativeHistoryFrequencyInput.mhz(Int64(saved.stopHz))
        limit = String(saved.limitDbm)
    }

    func value() throws -> Rule {
        let db = limit.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: ",", with: ".").replacingOccurrences(of: "−", with: "-")
        let limited = kind == .limit || kind == .immediate
        guard let level = limited ? Double(db) : -60 else {
            throw PlatformError.invalidCommand("Введите порог в дБм от −160 до 0.")
        }
        return try Rule(name: name.trimmingCharacters(in: .whitespacesAndNewlines), kind: kind,
                        startHz: Int(NativeHistoryFrequencyInput.hz(start)),
                        stopHz: Int(NativeHistoryFrequencyInput.hz(stop)), limitDbm: level)
    }
}

struct NativeWizardProfile {
    var site = "Моё место"
    var learn = 12
    var rules: [NativeWizardRule] = []
    var priority = ""
    var referenceID = ""
    private let trainingID = UUID().uuidString.lowercased()

    init(latest: NativeWizardVisit? = nil) {
        if let latest {
            site = latest.monitor.site
            rules = latest.monitor.rules.map(NativeWizardRule.init)
            if let hz = latest.monitor.priorityHz { priority = NativeHistoryFrequencyInput.mhz(Int64(hz)) }
        }
    }

    func monitor(plan: PlatformZS407Survey, prior: NativeWizardVisit?) throws -> PlatformZS407Monitor {
        let title = site.trimmingCharacters(in: .whitespacesAndNewlines)
        if let prior {
            guard prior.plan == plan, prior.id == referenceID, !prior.monitor.reuse,
                  PlatformExactID.same(prior.monitor.site, title) else {
                throw PlatformError.invalidCommand("Выберите фон для текущего места и диапазона.")
            }
        } else if !referenceID.isEmpty {
            throw PlatformError.invalidCommand("Сохранённый фон не найден. Выберите другой сеанс.")
        }
        let chosen = priority.trimmingCharacters(in: .whitespacesAndNewlines)
        let value = try PlatformZS407Monitor(site: title, reference: prior?.monitor.reference ?? trainingID,
            reuse: prior != nil, rules: rules.map { try $0.value() },
            priorityHz: chosen.isEmpty ? nil : Int(NativeHistoryFrequencyInput.hz(chosen)))
        try value.validate(for: plan)
        return value
    }
}

@MainActor
enum NativeWizardConnection {
    static func prepare(model: RemoteDualModel, core: NativeDevelopmentCore,
                        connection: NativeNodeConnectionModel) async throws {
        try Task.checkCancellation()
        guard !model.busy, !core.busy, !connection.isBusy else {
            throw PlatformError.invalidCommand("Дождитесь окончания текущей операции.")
        }
        if model.connected {
            guard core.ownsProcess, let url = core.endpoint, model.connectedServerURL == url,
                  model.serverURL == url, model.operatorClient?.baseURL.isLoopback == true else {
                throw PlatformError.invalidCommand("Открыто другое подключение. В разделе «Все функции» отключитесь от него и вернитесь в мастер.")
            }
        } else {
            if !core.ownsProcess { await core.start() }
            try Task.checkCancellation()
            guard let url = core.endpoint, core.ownsProcess else {
                throw PlatformError.invalidResponse(core.message)
            }
            guard !model.connected,
                  let node = await connection.preflight(server: url), connection.accepts(node),
                  node.client.baseURL.isLoopback, !model.connected, core.endpoint == url else {
                throw PlatformError.invalidResponse("Не удалось подключиться к программе на этом Mac. Проверьте, не открыта ли вторая копия.")
            }
            try Task.checkCancellation()
            model.serverURL = url
            model.connect(using: node.client)
        }
        guard let client = model.operatorClient else {
            throw PlatformError.invalidResponse("Нет доступа к приёмнику. Попробуйте подключиться снова.")
        }
        if !model.coreReachable { await model.reloadSessions() }
        try Task.checkCancellation()
        guard model.coreReachable, core.endpoint == model.connectedServerURL,
              model.client === client else {
            throw PlatformError.invalidResponse("Локальная служба недоступна. Повторите подключение.")
        }
    }
}
