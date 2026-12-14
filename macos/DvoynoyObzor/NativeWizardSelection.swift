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
    enum Range: Equatable { case full, fm }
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

    func plan() throws -> PlatformZS407Survey {
        guard canStart else { throw PlatformError.invalidCommand("Проверьте прибор и подтвердите диапазон.") }
        switch range {
        case .full:
            return try PlatformZS407Survey(startHz: 100_000, stopHz: 6_000_000_000,
                stepHz: PlatformZS407Survey.fullRangeStepHz, rbwHz: 850_000, ultra: ultra)
        case .fm:
            return try PlatformZS407Survey(startHz: 88_000_000, stopHz: 108_000_000, stepHz: 100_000)
        }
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
