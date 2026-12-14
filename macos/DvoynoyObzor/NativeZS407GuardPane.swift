import AppKit
import Observation
import SwiftUI
import SpektrKomandy
@preconcurrency import UserNotifications

private typealias GuardValue = PlatformComparisonSetting

extension PlatformComparisonSetting {
    var zsNumber: Double? {
        guard case let .number(n) = self, n.isFinite else { return nil }
        return n
    }
    var zsInt: Int? { zsNumber.flatMap { Int(exactly: $0) } }
    var zsHz: Int64? { zsNumber.flatMap { Int64(exactly: $0) } }
}

extension PlatformZS407JournalPage.Change.Kind {
    var title: String {
        switch self {
        case .new: "Новое превышение"
        case .persistent: "Устойчивое превышение"
        case .gone: "Сигнал пропал"
        case .ended: "Превышение закончилось"
        case .returned: "Сигнал вернулся"
        }
    }
    var alerts: Bool { self == .new || self == .gone }
}

struct NativeZS407Change: Identifiable {
    typealias Kind = PlatformZS407JournalPage.Change.Kind

    struct ID: Hashable {
        let sweep: PlatformExactID
        let position: Int
    }

    let id: ID
    let time: Date
    let kind: Kind
    let hz, startHz, stopHz: Int64
    let level, reference, threshold: Double

    fileprivate init?(_ raw: GuardValue, id: ID, time: Date, frequencies: [Int64]) {
        guard case let .object(row) = raw, case let .string(label) = row["kind"],
              let kind = Kind(rawValue: label), let hz = row["hz"]?.zsHz,
              let start = row["start_hz"]?.zsHz, let stop = row["stop_hz"]?.zsHz,
              start <= hz, hz <= stop, frequencies.contains(start), frequencies.contains(stop),
              frequencies.contains(hz), let level = row["level_dbm"]?.zsNumber,
              let reference = row["reference_dbm"]?.zsNumber,
              let threshold = row["threshold_dbm"]?.zsNumber else { return nil }
        self.id = id
        self.time = time
        self.kind = kind
        self.hz = hz
        self.startHz = start
        self.stopHz = stop
        self.level = level
        self.reference = reference
        self.threshold = threshold
    }
}

/// The chart and its decisions must come from the same committed window.
/// Do not project a single scalar threshold over different windows or runs.
struct NativeZS407GuardFrame {
    let sweep: PlatformSweep
    let time: Date
    let index, windows, pass, completed, count: Int
    let armed: Bool
    let thresholds: [Double]
    let events: [NativeZS407Change]
    let smart: NativeSmartReport?
    var required: Int { smart?.required ?? scopeLearn }
    private let scopeLearn: Int

    struct Scope {
        let sessionID, streamID: String
        let plan: PlatformZS407Survey
        var monitor: PlatformZS407Monitor? = nil
    }

    init?(_ sweep: PlatformSweep, scope: Scope, since: Date?) {
        let frequencies = sweep.frequenciesHz, plan = scope.plan
        guard !sweep.id.isEmpty, sweep.levelUnit == "dBm",
              PlatformExactID.same(sweep.sessionId, scope.sessionID),
              PlatformExactID.same(sweep.streamId, scope.streamID),
              let begin = NativeSpectrumTimeline.date(sweep.interval.startedAt),
              let end = NativeSpectrumTimeline.date(sweep.interval.endedAt),
              begin >= (since ?? .distantPast), end >= begin,
              let settings = sweep.settings,
              settings["adapter"] == .string("tinysa-serial"),
              settings["receive_profile"] == .string(PlatformTinySAProfile.zs407.rawValue),
              settings["simulated"] == .boolean(false),
              settings["rbw_requested_hz"]?.zsInt == plan.rbwHz,
              settings["scan_step_hz"]?.zsInt == plan.stepHz,
              settings["scan_start_hz"]?.zsInt == plan.startHz,
              settings["scan_stop_hz"]?.zsInt == plan.stopHz,
              let index = settings["scan_index"]?.zsInt, (0..<plan.windows).contains(index),
              settings["scan_total"]?.zsInt == plan.windows,
              let pass = settings["scan_pass"]?.zsInt, pass > 0,
              case let .object(report) = settings["field_guard"],
              report["version"]?.zsInt == 1,
              report["margin_db"]?.zsInt == plan.marginDb,
              let completed = report["completed"]?.zsInt,
              case let .boolean(armed) = report["armed"],
              let count = report["count"]?.zsInt, count >= 0,
              case let .array(rawEvents) = report["events"],
              rawEvents.count <= 580, rawEvents.count <= count else { return nil }

        // The survey distributes the remainder over the first windows.
        let points = plan.points
        let base = points / plan.windows, extra = points % plan.windows
        let offset = index * base + min(index, extra)
        guard frequencies.count == base + (index < extra ? 1 : 0),
              (2...290).contains(frequencies.count),
              frequencies.enumerated().allSatisfy({ i, hz in
                  hz == Int64(plan.startHz + (offset + i) * plan.stepHz)
              }) else { return nil }

        let passes = index + 1 == plan.windows ? pass : pass - 1
        scopeLearn = plan.learn
        if let raw = settings["smart_guard"] {
            guard let parsed = NativeSmartReport(raw, sweep: sweep, scope: scope, pass: pass, passes: passes, since: since),
                  report["learn"]?.zsInt == plan.learn || report["learn"]?.zsInt == parsed.required,
                  completed == parsed.completed, armed == parsed.ready else { return nil }
            smart = parsed
        } else {
            guard scope.monitor == nil, report["learn"]?.zsInt == plan.learn,
                  completed == min(plan.learn, passes), armed == (completed == plan.learn),
                  armed || count == 0 else { return nil }
            smart = nil
        }
        if armed {
            guard case let .array(values) = report["thresholds_dbm"], values.count == frequencies.count else { return nil }
            thresholds = values.compactMap(\.zsNumber)
            guard thresholds.count == frequencies.count else { return nil }
        } else {
            thresholds = []
        }
        events = rawEvents.enumerated().compactMap { position, raw in
            NativeZS407Change(raw, id: .init(sweep: sweep.exactID, position: position),
                              time: end, frequencies: frequencies)
        }
        guard events.count == rawEvents.count else { return nil }
        self.sweep = sweep
        self.time = end
        self.index = index
        self.windows = plan.windows
        self.pass = pass
        self.completed = completed
        self.armed = armed
        self.count = count
    }
}

/// Retain a small live tail across snapshot rotations. Seed the first snapshot
/// silently and never play back recovered events after a reconnect.
struct NativeZS407GuardFeed {
    private(set) var rows: [NativeZS407Change] = []
    private(set) var frame: NativeZS407GuardFrame?
    private(set) var episodes = NativeSmartEpisodes()
    private(set) var audible: NativeSmartAlert?
    private(set) var priorityCheck: NativeSmartReport.Check?
    private(set) var referenceWindows = [Int: NativeSmartReferenceWindow]()
    mutating func acknowledge(_ alert: NativeSmartAlert) { episodes.acknowledge(alert) }
    private var cursor: PlatformExactID?
    private var through = Date.distantPast
    private var primed = false

    mutating func update(_ sweeps: [PlatformSweep], scope: NativeZS407GuardFrame.Scope,
                         since: Date?, live: Bool, now: Date, explicitStart: Bool = false) -> NativeZS407Change? {
        let first = cursor.flatMap { id in sweeps.lastIndex(where: { $0.exactID == id }).map { $0 + 1 } } ?? 0
        var notification: NativeZS407Change?
        audible = nil
        for sweep in sweeps[first...] {
            guard let next = NativeZS407GuardFrame(sweep, scope: scope, since: since),
                  next.time > through else { continue }
            frame = next
            through = next.time
            if let smart = next.smart {
                referenceWindows[next.index] = smart.summary
                if let check = smart.check { priorityCheck = check }
                let alerts = episodes.accept(smart.events, frame: next)
                if (primed || explicitStart) && live,
                   let latest = alerts.filter({ (-1...12).contains(now.timeIntervalSince($0.evidence.time)) })
                    .max(by: { $0.rank < $1.rank }),
                   latest.rank >= (audible?.rank ?? 0) { audible = latest }
            }
            if !next.events.isEmpty {
                rows = Array((next.events + rows).prefix(48))
                if next.smart == nil && primed && live && (-1...12).contains(now.timeIntervalSince(next.time)),
                   let alarm = next.events.first(where: { $0.kind.alerts }) {
                    notification = alarm
                }
            }
        }
        cursor = sweeps.last?.exactID
        primed = true
        return notification
    }
}

func guardMHz(_ hz: Int64) -> String {
    (Double(hz) / 1_000_000).formatted(.number.grouping(.never).precision(.fractionLength(0...6))) + " МГц"
}

func guardLevel(_ value: Double) -> String {
    value.formatted(.number.precision(.fractionLength(1)))
}

private struct NativeZS407WindowChart: View {
    let frame: NativeZS407GuardFrame

    var body: some View {
        let levels = frame.sweep.levels, hz = frame.sweep.frequenciesHz
        let reference = frame.smart?.reference ?? []
        if let scale = PlatformSpectrumScale.fit(levels + frame.thresholds + reference), let start = hz.first, let stop = hz.last {
            VStack(spacing: 6) {
                HStack {
                    Label("Спектр", systemImage: "waveform.path").foregroundStyle(.cyan)
                    if !reference.isEmpty { Label("Фон", systemImage: "minus").foregroundStyle(.secondary) }
                    if frame.smart?.windowUnstable == true {
                        Label("Фон нестабилен", systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                    } else if !frame.thresholds.isEmpty {
                        Label("Порог роста", systemImage: "line.diagonal").foregroundStyle(.orange)
                    }
                    Spacer()
                    Text(NativeSpectrumTimeline.utc(frame.time) + " UTC").monospacedDigit()
                }.font(.caption)
                HStack(spacing: 6) {
                    VStack(alignment: .trailing) {
                        Text(guardLevel(scale.upper))
                        Spacer()
                        Text("дБм")
                        Spacer()
                        Text(guardLevel(scale.lower))
                    }.frame(width: 50, alignment: .trailing).font(.caption.monospacedDigit())
                    Canvas { context, size in
                        func point(_ frequency: Int64, _ level: Double) -> CGPoint {
                            let x = CGFloat(frequency - start) / CGFloat(stop - start)
                            return CGPoint(x: x * size.width, y: size.height * CGFloat(1 - scale.fraction(level)))
                        }
                        for index in 1...3 {
                            let fraction = CGFloat(index) / 4
                            var line = Path()
                            line.move(to: CGPoint(x: 0, y: fraction * size.height))
                            line.addLine(to: CGPoint(x: size.width, y: fraction * size.height))
                            line.move(to: CGPoint(x: fraction * size.width, y: 0))
                            line.addLine(to: CGPoint(x: fraction * size.width, y: size.height))
                            context.stroke(line, with: .color(.white.opacity(0.16)))
                        }
                        func trace(_ samples: [Double]) -> Path {
                            var path = Path()
                            for (i, level) in samples.enumerated() {
                                let value = point(hz[i], level)
                                if i == 0 { path.move(to: value) } else { path.addLine(to: value) }
                            }
                            return path
                        }
                        context.stroke(trace(reference), with: .color(.white.opacity(0.65)),
                                       style: StrokeStyle(lineWidth: 1.3, dash: [2, 3]))
                        context.stroke(trace(levels), with: .color(.cyan), lineWidth: 1.6)
                        if frame.smart?.windowUnstable != true {
                            context.stroke(trace(frame.thresholds), with: .color(.orange),
                                           style: StrokeStyle(lineWidth: 1.5, dash: [5, 3]))
                        }
                        for event in frame.smart?.events ?? [] where !event.priorityScan {
                            let center = point(event.hz, event.levelDbm)
                            let mark = Path(ellipseIn: CGRect(x: center.x - 4, y: center.y - 4, width: 8, height: 8))
                            context.fill(mark, with: .color(event.tint))
                        }
                        for event in frame.events where frame.smart == nil && event.kind.alerts {
                            let center = point(event.hz, event.level)
                            let mark = Path(ellipseIn: CGRect(x: center.x - 4, y: center.y - 4, width: 8, height: 8))
                            context.fill(mark, with: .color(.red))
                        }
                    }
                    .background(Color(red: 0.04, green: 0.09, blue: 0.14))
                    .clipShape(RoundedRectangle(cornerRadius: 6))
                    .accessibilityLabel("Уровни в текущем окне, дБм")
                }
                NativeZS407Scale(startHz: start, stopHz: stop).padding(.leading, 56)
            }
        }
    }
}

/// The observer stays mounted while the operator changes tabs. A different node,
/// session, stream, run or survey always starts with an unannounced snapshot.
struct NativeZS407GuardRun: Equatable {
    let server, session, stream: PlatformExactID
    let connection: Int
    let startedAt: String?
    let plan: PlatformZS407Survey
    var monitor: PlatformZS407Monitor? = nil

    var scope: NativeZS407GuardFrame.Scope {
        .init(sessionID: session.rawValue, streamID: stream.rawValue, plan: plan, monitor: monitor)
    }
}

private extension RemoteDualModel {
    var zs407Run: NativeZS407GuardRun? {
        guard connected, PlatformExactID.same(connectedServerURL, serverURL),
              let session, PlatformExactID.same(selectedSessionID, session.id), session.streams.count == 1,
              let stream = analyzer, stream.isZS407, let plan = stream.zs407Survey else { return nil }
        return .init(server: PlatformExactID(serverURL), session: session.exactID, stream: stream.exactID,
                     connection: connectionGeneration, startedAt: worker(for: stream.id)?.startedAt,
                     plan: plan, monitor: stream.zs407Monitor)
    }

    var zs407Sweeps: [PlatformSweep] {
        client?.readsMeasurementsOnly == true ? displayInspectorSweeps : comparisonSweeps
    }

    func zs407Receiving(_ now: Date) -> Bool {
        guard let worker = worker(for: analyzer?.id) else { return false }
        return worker.alive && worker.stopping != true && workerStatusCurrent(at: now)
    }
}

@MainActor
@Observable
final class NativeZS407GuardDisplay {
    private(set) var run: NativeZS407GuardRun?
    private(set) var feed = NativeZS407GuardFeed()
    private(set) var banner: NativeZS407Change?
    private(set) var smartBanner: NativeSmartAlert?
    private var liveSince: Date?
    private var consumedStart: String?

    func acknowledge(_ alert: NativeSmartAlert) {
        feed.acknowledge(alert)
        if alert.id == smartBanner?.id { smartBanner = nil }
    }

    /// Returns true once per new batch of genuine alarm transitions. No sound
    /// is generated by reading the chart or opening the event history.
    func update(run next: NativeZS407GuardRun?, sweeps: [PlatformSweep], live: Bool,
                now: Date, wizardStartedAt: String? = nil) -> Bool {
        if next != run {
            run = next
            feed = NativeZS407GuardFeed()
            liveSince = nil
            banner = nil
            smartBanner = nil
        }
        guard let run else { return false }
        let start = run.startedAt.flatMap(NativeSpectrumTimeline.date)
        let receiving = live && start != nil
        if !receiving { banner = nil; smartBanner = nil; liveSince = nil }
        // A fresh wizard start may already contain the first committed rule alarm.
        // Consume this exception once. A reopened tab or reconnect cannot use it again.
        var explicitStart = false
        if receiving && liveSince == nil {
            if let start, let wizardStartedAt, run.startedAt == wizardStartedAt,
               consumedStart != wizardStartedAt, run.monitor != nil,
               (-1...12).contains(now.timeIntervalSince(start)) {
                consumedStart = wizardStartedAt
                liveSince = start
                explicitStart = true
            } else { liveSince = now }
        }
        let change = feed.update(sweeps, scope: run.scope, since: start, live: receiving, now: now,
                                 explicitStart: explicitStart)
        guard let liveSince else { return false }
        if feed.frame?.smart != nil {
            banner = nil
            guard let fresh = feed.audible, fresh.evidence.time >= liveSince else { return false }
            smartBanner = fresh
            return true
        }
        guard let alarm = change, alarm.time >= liveSince else { return false }
        banner = alarm
        return true
    }
}

struct NativeZS407GuardAlerts: View {
    let model: RemoteDualModel
    let display: NativeZS407GuardDisplay
    @AppStorage("native.zs407.guard.sound") private var sound = true
    @AppStorage("native.zs407.guard.notifications") private var notifications = false

    private struct Update: Equatable {
        let run: NativeZS407GuardRun?
        let newest: PlatformExactID?
        let live: Bool
    }

    var body: some View {
        let run = model.zs407Run
        let latest = run == nil ? nil : model.zs407Sweeps.last?.exactID
        let live = run != nil && model.zs407Receiving(Date()) && !model.measurementsStale
        VStack(spacing: 0) {
            if live, run == display.run, let alert = display.smartBanner {
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    if model.zs407Receiving(context.date),
                       (-1...12).contains(context.date.timeIntervalSince(alert.evidence.time)) {
                        HStack(spacing: 12) {
                            Label(alert.event.title, systemImage: alert.event.icon).font(.headline)
                            Text("\(guardMHz(alert.event.hz)) · \(alert.event.comparison)").monospacedDigit()
                            Spacer()
                            if alert.event.priorityScan { Text("Приоритет") }
                            Text(NativeSpectrumTimeline.utc(alert.evidence.time) + " UTC").monospacedDigit()
                        }
                        .padding(.horizontal, 12).padding(.vertical, 5)
                        .background(alert.event.tint.opacity(0.16))
                        .accessibilityElement(children: .combine)
                        .accessibilityIdentifier("zs407.smart.alert")
                    }
                }
            }
            if live, run == display.run, let alarm = display.banner {
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    if model.zs407Receiving(context.date), (-1...12).contains(context.date.timeIntervalSince(alarm.time)) {
                        HStack(spacing: 12) {
                            Label("ZS407 · \(alarm.kind.title)", systemImage: "bell.fill").font(.headline)
                            Text("\(guardMHz(alarm.hz)) · \(guardLevel(alarm.level)) дБм").monospacedDigit()
                            Spacer()
                            Text(NativeSpectrumTimeline.utc(alarm.time) + " UTC").monospacedDigit()
                        }
                        .padding(.horizontal, 12).padding(.vertical, 5)
                        .background(.orange.opacity(0.16))
                        .accessibilityElement(children: .combine)
                        .accessibilityIdentifier("zs407.guard.alert")
                    }
                }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
        .onChange(of: Update(run: run, newest: latest, live: live), initial: true) { _, update in
            let alarm = display.update(run: update.run, sweeps: update.run == nil ? [] : model.zs407Sweeps,
                                       live: update.live, now: Date(), wizardStartedAt: model.wizardStartedAt)
            if alarm && sound { NSSound.beep() }
            if alarm && notifications, !NSApp.isActive, let event = display.feed.audible?.event,
               Bundle.main.bundleURL.pathExtension == "app" {
                // Keep site names, rule text and measurements off the lock screen.
                let content = UNMutableNotificationContent()
                content.title = event.title
                content.body = "Откройте OpenRadioInspector, чтобы проверить событие."
                let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
                UNUserNotificationCenter.current().add(request, withCompletionHandler: nil)
            }
        }
    }
}

/// Request permission only after an explicit action. Closing the app stops monitoring.
private struct SmartNotificationsSwitch: View {
    @AppStorage("native.zs407.guard.notifications") private var enabled = false
    @State private var pending = false
    @State private var denied = false

    var body: some View {
        Button {
            if enabled { enabled = false; return }
            pending = true
            Task { @MainActor in
                defer { pending = false }
                let center = UNUserNotificationCenter.current()
                enabled = (try? await center.requestAuthorization(options: [.alert])) == true
                denied = !enabled
            }
        } label: {
            Label("Уведомления", systemImage: enabled ? "bell.fill" : "bell.slash")
        }
        .disabled(pending)
        .accessibilityValue(enabled ? "Включены" : "Выключены")
        .accessibilityIdentifier("zs407.smart.notifications")
        .help("Показывать уведомления macOS о важных событиях, пока приложение свёрнуто")
        .alert("Уведомления недоступны", isPresented: $denied) {
            Button("Закрыть", role: .cancel) {}
        } message: {
            Text("Проверьте разрешение для приложения в настройках уведомлений macOS.")
        }
    }
}

/// Use the same validated window as the chart. A previous run or an unverified
/// worker must never make the guided screen claim that the guard is active.
enum NativeZS407GuidedStatus: Equatable {
    case unconfirmed, waiting, delayed, failed, stopping, stopped
    case learning(pass: Int, progress: Double), armed, partial(Int)

    @MainActor
    init(worker: PlatformWorker?, verified: Bool, frame: NativeZS407GuardFrame?,
         latest: PlatformExactID?, stale: Bool, learn: Int, now: Date) {
        guard verified, let worker else { self = .unconfirmed; return }
        if worker.alive && worker.stopping == true { self = .stopping; return }
        if worker.lastError != nil || worker.state == "error" || worker.state == "degraded" ||
            worker.current?.restartRequired == true || (worker.consecutiveErrors ?? 0) > 0 {
            self = .failed
            return
        }
        guard worker.alive else { self = .stopped; return }
        guard worker.state == "running", worker.current?.closed != true,
              let started = worker.startedAt.flatMap(NativeSpectrumTimeline.date) else {
            self = .unconfirmed
            return
        }
        let freshness = RemoteDualModel.measurementFreshnessInterval
        guard let frame else {
            self = (-1...freshness).contains(now.timeIntervalSince(started)) ? .waiting : .delayed
            return
        }
        guard !stale, latest == frame.sweep.exactID, frame.time >= started,
              (-1...freshness).contains(now.timeIntervalSince(frame.time)) else {
            self = .delayed
            return
        }
        if let smart = frame.smart, smart.phase == .partial {
            self = .partial(smart.unstable)
        } else if frame.armed {
            self = .armed
        } else {
            let done = (frame.pass - 1) * frame.windows + frame.index + 1
            self = .learning(pass: frame.pass, progress: Double(done) / Double((frame.smart?.required ?? learn) * frame.windows))
        }
    }

    var title: String {
        switch self {
        case .unconfirmed: "Проверяем связь с прибором"
        case .waiting: "Ждём первого измерения"
        case .delayed: "Нет свежих измерений"
        case .failed: "Охрана прервана · ошибка приёма"
        case .stopping: "Завершаем приём"
        case .stopped: "Приём остановлен"
        case .learning: "Изучаем эфир"
        case .armed: "Охрана активна"
        case .partial: "Охрана ограничена"
        }
    }

    var isLearning: Bool {
        if case .learning = self { return true }
        return false
    }

    var hint: String {
        switch self {
        case .waiting, .learning: "Оставьте антенну на месте. Когда фон будет записан, охрана включится автоматически."
        case .armed: "Программа сообщит, если появится новый сигнал или пропадёт постоянный."
        case .partial(let count): "Нестабильных участков — \(count). Проверьте антенну и условия приёма."
        case .unconfirmed, .delayed: "Проверьте питание tinySA и USB-кабель. Пока нет подтверждения, на охрану полагаться нельзя."
        case .failed: "Проверьте подключение tinySA. Для повторного запуска откройте «Мастер»."
        case .stopping: "Дождитесь сохранения последнего измерения."
        case .stopped: "Для нового измерения откройте «Мастер»."
        }
    }
}

struct NativeZS407GuardPane: View {
    let model: RemoteDualModel
    let stream: PlatformStream
    let survey: PlatformZS407Survey
    let display: NativeZS407GuardDisplay
    var guided = false
    @State private var showJournal = false
    @State private var showSpectrum = false
    @AppStorage("native.zs407.guard.sound") private var sound = true

    private var worker: PlatformWorker? { model.worker(for: stream.id) }

    private var feed: NativeZS407GuardFeed {
        display.run == model.zs407Run ? display.feed : NativeZS407GuardFeed()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if guided {
                guidedControls
            } else {
                controls
                ErrorLine(text: worker?.lastError ?? model.errorText).lineLimit(2)
            }
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .top, spacing: 14) {
                    chart.frame(minWidth: 520)
                    Divider()
                    eventsPane.frame(minWidth: 310, idealWidth: 345, maxWidth: 430)
                }
                VStack(alignment: .leading, spacing: 8) {
                    chart.frame(minHeight: 220)
                    Divider()
                    eventsPane.frame(minHeight: 130)
                }
            }
        }
        .padding(guided ? 22 : 12)
        .onChange(of: model.reviewedSweepRequest, initial: true) { _, _ in
            guard let sweep = model.reviewedSweep, PlatformExactID.same(sweep.streamId, stream.id),
                  PlatformExactID.same(sweep.sessionId, model.selectedSessionID) else { return }
            showSpectrum = true
        }
        .sheet(isPresented: $showJournal) {
            if let client = model.client {
                NativeZS407Journal(client: client, sessionID: model.selectedSessionID, streamID: stream.id,
                                   smart: stream.zs407Monitor != nil)
            }
        }
        .sheet(isPresented: $showSpectrum, onDismiss: { model.reviewedSweep = nil }) {
            VStack(alignment: .trailing) {
                Button("Закрыть") { showSpectrum = false }.keyboardShortcut(.cancelAction)
                RemoteUltraPane(model: model, compact: true)
            }.padding().frame(minWidth: 850, minHeight: 560)
        }
        .accessibilityIdentifier("zs407.guard")
    }

    @ViewBuilder
    private var guidedControls: some View {
        HStack(spacing: 16) {
            VStack(alignment: .leading, spacing: 4) {
                Text(stream.zs407Monitor.map { "\($0.site) · tinySA ULTRA+ ZS407" } ?? "tinySA ULTRA+ ZS407")
                    .lineLimit(1).font(.headline)
                Text("\(guardMHz(Int64(survey.startHz))) – \(guardMHz(Int64(survey.stopHz)))")
                    .foregroundStyle(.secondary)
            }
            Spacer()
            if stream.zs407Monitor != nil, Bundle.main.bundleURL.pathExtension == "app" {
                SmartNotificationsSwitch()
            }
            Toggle("Звук", isOn: $sound).toggleStyle(.switch)
                .help("Звуковые тревоги. Журнал ведётся и без звука.")
                .accessibilityIdentifier("zs407.guard.sound")
            if model.operatorClient != nil, worker?.alive == true {
                Button("Остановить", systemImage: "stop.fill") { model.stopStream(stream) }
                    .controlSize(.large)
                    .disabled(!model.coreReachable || model.busy || worker?.stopping == true)
                    .accessibilityIdentifier("zs407.guided.stop")
            }
        }
        if let error = worker?.lastError ?? model.errorText {
            DisclosureGroup("Подробности ошибки") {
                ErrorLine(text: error)
            }.foregroundStyle(.red)
        }
        Divider()
    }

    private var referenceList: some View {
        let windows = feed.referenceWindows.values.sorted { $0.lower < $1.lower }
        let peaks = windows.flatMap(\.peaks)
        return DisclosureGroup {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 6) {
                    Text("Показаны частота пика, обычный уровень и число появлений при обучении. Проверьте источники. Наличие в фоне не означает разрешение.")
                        .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    ForEach(windows.filter(\.unstable), id: \.lower) { w in
                        Label("\(guardMHz(w.lower)) – \(guardMHz(w.upper)) · фон нестабилен",
                              systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                    }
                    ForEach(peaks) { peak in
                        HStack {
                            Text(guardMHz(peak.id))
                            Spacer()
                            Text("\(guardLevel(peak.level)) дБм")
                            Text("\(peak.hits) из \(survey.learn)").frame(minWidth: 80, alignment: .trailing)
                        }.monospacedDigit()
                    }
                }.padding(.trailing, 10)
            }.frame(maxHeight: 130)
        } label: {
            HStack {
                Text("Устойчивые пики фона · \(peaks.count)").fontWeight(.medium)
                Spacer()
                if windows.count < survey.windows {
                    Text("Проверено окон \(windows.count) из \(survey.windows)").foregroundStyle(.secondary)
                }
            }
        }.accessibilityIdentifier("zs407.smart.reference")
    }

    private var guidedChart: some View {
        let frame = feed.frame
        return VStack(alignment: .leading, spacing: 14) {
            TimelineView(.periodic(from: .now, by: 1)) { context in
                let phase = NativeZS407GuidedStatus(worker: worker, verified: model.workerStatusCurrent(at: context.date),
                    frame: frame, latest: model.zs407Sweeps.last?.exactID, stale: model.measurementsStale,
                    learn: survey.learn, now: context.date)
                VStack(alignment: .leading, spacing: 8) {
                    Group {
                        if case let .learning(pass, progress) = phase {
                            HStack {
                                Text("\(frame?.smart?.reuse == true ? "Проверяем фон" : "Изучаем эфир") · \(pass) из \(frame?.required ?? survey.learn)")
                                Spacer()
                                Text("\(Int(progress * 100)) %")
                                    .monospacedDigit().foregroundStyle(.secondary)
                            }
                            ProgressView(value: progress)
                                .accessibilityLabel("Обучение")
                        } else if phase == .armed {
                            Label(phase.title, systemImage: "checkmark.shield.fill").foregroundStyle(.green)
                        } else if case .partial = phase {
                            Label(phase.title, systemImage: "exclamationmark.shield").foregroundStyle(.orange)
                        } else if phase == .failed || phase == .delayed || phase == .unconfirmed {
                            Label(phase.title, systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                        } else {
                            Text(phase.title)
                        }
                    }
                    .font(.title2.weight(.semibold))
                    if case let .learning(_, progress) = phase, let frame,
                       let start = worker?.startedAt.flatMap(NativeSpectrumTimeline.date),
                       let estimate = frame.estimate(from: start, progress: progress) {
                        Text("Осталось около \(estimate)").font(.callout.monospacedDigit())
                    }
                    Text(frame?.smart?.phase == .checking && phase.isLearning
                         ? "Сравниваем с сохранённым фоном. Не перемещайте антенну."
                         : phase.hint)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }.accessibilityIdentifier("zs407.guided.status")
            }
            if frame?.smart?.ready == true, !feed.referenceWindows.isEmpty {
                referenceList
            }
            if let check = feed.priorityCheck {
                Label("\(check.unstable ? "Фон нестабилен" : "Приоритет") · \(guardMHz(check.hz)) · \(guardLevel(check.level)) дБм · \(NativeSpectrumTimeline.utc(check.time)) UTC",
                      systemImage: check.exceeded || check.unstable ? "exclamationmark.triangle" : "scope")
                    .foregroundStyle(check.exceeded || check.unstable ? Color.orange : Color.secondary)
                    .font(.caption.monospacedDigit())
                    .help(check.unstable ? "Эталон для этой проверки ненадёжен." : "Порог \(guardLevel(check.threshold)) дБм")
            }
            if let frame {
                NativeZS407WindowChart(frame: frame)
            } else {
                Image(systemName: "waveform.path")
                    .font(.system(size: 48)).foregroundStyle(.tertiary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity).accessibilityHidden(true)
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var controls: some View {
        HStack(spacing: 10) {
            Label("Охрана ZS407", systemImage: "waveform.path").font(.headline)
            NativeAnalyzerReceptionLabel(model: model).font(.caption).lineLimit(1)
            Spacer(minLength: 0)
            Toggle("Звук", isOn: $sound).toggleStyle(.switch)
                .help("Оповещать о тревогах на всех вкладках")
                .accessibilityIdentifier("zs407.guard.sound")
            Button("Спектр и анализ") { showSpectrum = true }
            if model.operatorClient != nil {
                Button("Начать приём") { model.startStream(stream) }
                    .buttonStyle(.borderedProminent)
                    .disabled(!model.coreReachable || model.busy || worker?.alive == true)
                Button("Завершить приём") { model.stopStream(stream) }
                    .disabled(!model.coreReachable || model.busy || worker?.alive != true || worker?.stopping == true)
            }
        }.controlSize(.small)
    }

    @ViewBuilder private var chart: some View {
        if guided { guidedChart } else { detailedChart }
    }

    private var detailedChart: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("\(guardMHz(Int64(survey.startHz))) – \(guardMHz(Int64(survey.stopHz)))   ·   шаг \(FrequencyText.formatKHzRussian(fromHertz: Int64(survey.stepHz))) кГц   ·   RBW \(survey.rbwHz / 1000) кГц")
                .font(.callout).monospacedDigit()
            if let frame = feed.frame {
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    let live = model.zs407Receiving(context.date) && !model.measurementsStale &&
                        (-1...RemoteDualModel.measurementFreshnessInterval).contains(context.date.timeIntervalSince(frame.time))
                    HStack {
                        if !live || frame.sweep.exactID != model.zs407Sweeps.last?.exactID {
                            Label("Последнее окно · нет подтверждения приёма", systemImage: "clock").foregroundStyle(.secondary)
                        } else if frame.smart?.phase == .partial {
                            Label("Охрана ограничена", systemImage: "exclamationmark.shield").foregroundStyle(.orange)
                        } else if frame.armed {
                            Label("Охрана активна", systemImage: "checkmark.shield").foregroundStyle(.green)
                        } else {
                            Label(frame.smart?.reuse == true ? "Проверка фона" : "Обучение", systemImage: "chart.xyaxis.line")
                        }
                        Spacer()
                        Text("Проход \(frame.pass) · окно \(frame.index + 1) из \(frame.windows)")
                    }.font(.callout).monospacedDigit()
                }
                ProgressView(value: Double(frame.index + 1), total: Double(frame.windows))
                    .accessibilityLabel("Окна текущего прохода")
                Text("Фон · \(frame.completed) из \(frame.required) полных проходов   ·   запас \(survey.marginDb) дБ")
                    .font(.caption).foregroundStyle(.secondary)
                NativeZS407WindowChart(frame: frame)
            } else {
                Text("Проходов для обучения · \(survey.learn)    Окон · \(survey.windows)    Запас · \(survey.marginDb) дБ").foregroundStyle(.secondary)
                ContentUnavailableView("Нет окна охраны", systemImage: "waveform.path",
                    description: Text("Начните приём и дождитесь первого полного окна ZS407."))
                NativeZS407Scale(startHz: Int64(survey.startHz), stopHz: Int64(survey.stopHz))
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    @ViewBuilder private var eventsPane: some View {
        if stream.zs407Monitor != nil {
            NativeSmartPanel(episodes: feed.episodes, acknowledge: { display.acknowledge($0) },
                             journal: { showJournal = true })
                .id(stream.exactID)
        } else { recent }
    }

    private var recent: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("События · \(feed.frame?.count ?? 0)").font(.headline)
                Spacer()
                Button(guided ? "Журнал" : "Весь журнал…") { showJournal = true }
                    .controlSize(.small).disabled(model.client == nil)
            }
            if feed.rows.isEmpty {
                Text(guided ? "Здесь появятся изменения в эфире." : "В последних окнах событий нет.").foregroundStyle(.secondary)
            }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 8) {
                    ForEach(feed.rows) { event in
                        HStack {
                            Text(event.kind.title).fontWeight(.medium)
                                .foregroundStyle(event.kind.alerts ? Color.orange : Color.primary)
                            Spacer()
                            Text(NativeSpectrumTimeline.utc(event.time) + " UTC").font(.caption).foregroundStyle(.secondary)
                        }
                        Text("\(guardMHz(event.hz)) · \(guardLevel(event.level)) дБм").monospacedDigit()
                            .help("\(guardMHz(event.startHz)) – \(guardMHz(event.stopHz))")
                        Text("Фон \(guardLevel(event.reference)) · порог \(guardLevel(event.threshold)) дБм")
                            .font(.caption).foregroundStyle(.secondary)
                        Text(NativeZS407Bands.hint(event.hz)).font(.caption).fixedSize(horizontal: false, vertical: true)
                        Divider()
                    }
                }.textSelection(.enabled)
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}
