import SwiftUI
import SpektrKomandy

/// The wizard owns no serial connection. USB enumeration and user consent are
/// separate from the core's device verification and acquisition.
struct NativeZS407Wizard: View {
    let model: RemoteDualModel
    let core: NativeDevelopmentCore
    let connection: NativeNodeConnectionModel
    let finish: (NativeWizardRoute, NativeConsolePage) -> Void

    @State private var selection = NativeWizardSelection()
    @State private var profile = NativeWizardProfile()
    @State private var visits: [NativeWizardVisit] = []
    @State private var selectedSite = ""
    @State private var drafts: [NativeWizardSelection.Range: [String: NativeWizardProfile]] = [:]
    @State private var previousSites: [NativeWizardSelection.Range: String] = [:]
    @State private var loadedPlaces = false
    @State private var editingRules = false
    @State private var checkedID: String?
    @State private var phase: String?
    @State private var job: Job?
    @State private var problem: String?

    private enum Job: Equatable {
        case prepare, start, archive
        var title: String {
            switch self {
            case .prepare: "Готовим программу…"
            case .start: "Проверяем прибор…"
            case .archive: "Открываем архив…"
            }
        }
    }

    private var reviewing: Bool { selection.choosingRange }
    private var busy: Bool { job != nil }
    private var selected: Bool { selection.port != nil }
    private var accent: Color { .accentColor }
    private var sites: [String] { Set(visits.map { $0.monitor.site }).sorted() }
    private var candidates: [NativeWizardVisit] {
        visits.filter { !$0.monitor.reuse && $0.monitor.site == selectedSite }
    }
    private var prior: NativeWizardVisit? { candidates.first { $0.id == profile.referenceID } }
    private var reusing: Bool { !profile.referenceID.isEmpty }
    private var canReuse: Bool {
        !reusing || (prior != nil && checkedID == profile.referenceID && phase != nil)
    }
    private var passes: Int { prior?.plan.learn ?? profile.learn }

    private func parameters() throws -> PlatformZS407Monitor {
        let name = profile.site.trimmingCharacters(in: .whitespacesAndNewlines)
        if selectedSite.isEmpty, sites.contains(name) {
            throw PlatformError.invalidCommand("Это место уже есть в списке. Выберите его, чтобы загрузить правила.")
        }
        return try profile.monitor(plan: selection.range.grid(learn: passes), prior: prior)
    }

    private var validationIssue: String? {
        do { _ = try parameters(); return nil } catch { return error.localizedDescription }
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 10) {
                Image(systemName: "waveform.path.ecg").font(.system(size: 17, weight: .semibold))
                    .foregroundStyle(.white).frame(width: 32, height: 32)
                    .background(.teal.gradient, in: RoundedRectangle(cornerRadius: 9))
                Text("OpenRadioInspector").font(.system(size: 16, weight: .semibold))
                Divider().frame(height: 18)
                Text("Мастер запуска").foregroundStyle(.secondary)
                Spacer()
                Button("Все функции", systemImage: "slider.horizontal.3") { finish(.console, .observation) }
                    .accessibilityIdentifier("wizard.advanced")
            }
            .padding(.horizontal, 26).frame(height: 66)
            .disabled(busy)
            Divider()
            GeometryReader { proxy in
                ScrollView {
                    VStack(spacing: 22) {
                        progress
                        VStack(alignment: .leading, spacing: 0) {
                            if reviewing { rangeStep } else { deviceStep }
                            if let problem {
                                Label(problem, systemImage: "exclamationmark.triangle.fill")
                                    .foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                                    .padding(.top, 14).accessibilityIdentifier("wizard.problem")
                            }
                            Divider().padding(.vertical, 22)
                            actions
                        }
                        .padding(30)
                        .frame(width: 700)
                        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 20))
                        .overlay(RoundedRectangle(cornerRadius: 20).stroke(.primary.opacity(0.09)))
                        .shadow(color: .black.opacity(0.055), radius: 16, y: 6)
                    }
                    .frame(maxWidth: .infinity, minHeight: max(0, proxy.size.height - 52))
                    .padding(.vertical, 26)
                }
            }
            .background(LinearGradient(colors: [.teal.opacity(0.065), .clear], startPoint: .topLeading, endPoint: .bottomTrailing))
        }
        .task {
            while !Task.isCancelled {
                if !busy { scan() }
                do { try await Task.sleep(for: .seconds(1.4)) } catch { return }
            }
        }
        .task(id: job) { if let job { await perform(job) } }
        .task(id: reviewing ? profile.referenceID : "") { await checkReference() }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("wizard")
    }

    private var progress: some View {
        HStack(spacing: 12) {
            step("1", "Прибор", current: !reviewing, complete: reviewing)
            Capsule().fill(reviewing ? accent : .secondary.opacity(0.3)).frame(width: 64, height: 2)
            step("2", "Диапазон", current: reviewing, complete: false)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(reviewing ? "Шаг 2 из 2. Диапазон" : "Шаг 1 из 2. Прибор")
    }

    private func step(_ number: String, _ title: String, current: Bool, complete: Bool) -> some View {
        HStack(spacing: 8) {
            ZStack {
                Circle().fill(complete ? Color.green : current ? accent : Color.secondary.opacity(0.18))
                if complete { Image(systemName: "checkmark").foregroundStyle(.white) }
                else { Text(number).foregroundStyle(current ? Color.white : Color.secondary) }
            }.frame(width: 24, height: 24)
            Text(title).foregroundStyle(current || complete ? .primary : .secondary)
        }.font(.system(size: 13, weight: .semibold))
    }

    private var deviceStep: some View {
        Group {
            Text(selected ? "Проверьте подключение" : "Подключите tinySA к Mac")
                .font(.system(size: 26, weight: .bold))
            Text("Подключите антенну к входу приёмника. Включите tinySA ULTRA+ ZS407 и соедините его с Mac кабелем USB для передачи данных.")
                .font(.system(size: 15)).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true).padding(.top, 8)
            HStack(spacing: 0) {
                endpoint(icon: "waveform.path", name: "tinySA", active: selected)
                VStack(spacing: 7) {
                    Text("USB").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                    HStack(spacing: 0) {
                        Circle().frame(width: 6, height: 6)
                        Rectangle().frame(height: 2)
                        Circle().frame(width: 6, height: 6)
                    }.foregroundStyle(selected ? Color.teal : Color.secondary.opacity(0.3))
                }.frame(width: 176).offset(y: -19)
                endpoint(icon: "laptopcomputer", name: "Этот Mac", active: true)
            }
            .frame(maxWidth: .infinity).padding(.vertical, 22).accessibilityHidden(true)
            HStack(spacing: 12) {
                if selected {
                    Image(systemName: "checkmark.circle.fill").font(.title2).foregroundStyle(.green)
                } else if selection.ports.isEmpty {
                    ProgressView().controlSize(.small)
                } else {
                    Image(systemName: "cable.connector").font(.title2).foregroundStyle(.secondary)
                }
                VStack(alignment: .leading, spacing: 3) {
                    Text(portTitle).font(.headline).accessibilityIdentifier("wizard.usb.status")
                    Text(portHint).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 6)
                if selection.ports.count > 1 || selection.ports.first?.likelyTinySA == false {
                    Picker("USB-порт", selection: Binding(get: { selection.selected }, set: { value in
                        selection.select(value); problem = nil
                    })) {
                        Text("Выберите порт").tag(String?.none)
                        ForEach(selection.ports) { port in
                            Text((port.likelyTinySA ? "tinySA · " : "") + (port.path as NSString).lastPathComponent)
                                .tag(Optional(port.path))
                        }
                    }.labelsHidden().frame(width: 212).accessibilityIdentifier("wizard.usb.port")
                } else if !selected {
                    Button("Проверить ещё раз") { scan() }
                }
            }
            .padding(16).background(.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 12))
        }.disabled(busy)
    }

    private func endpoint(icon: String, name: String, active: Bool) -> some View {
        VStack(spacing: 7) {
            Image(systemName: icon).font(.system(size: 34, weight: .medium))
                .foregroundStyle(active ? Color.teal : Color.secondary)
                .frame(width: 88, height: 62)
                .background((active ? Color.teal : Color.secondary).opacity(0.1), in: RoundedRectangle(cornerRadius: 14))
            Text(name).font(.subheadline.weight(.medium))
        }
    }

    private var portTitle: String {
        if let port = selection.port { return port.likelyTinySA ? "Mac видит tinySA" : "USB-порт выбран" }
        return selection.ports.isEmpty ? "Ищем прибор…" : "Выберите порт tinySA"
    }

    private var portHint: String {
        if selected { return "Программа проверит модель перед началом приёма." }
        if !selection.ports.isEmpty { return "Выберите свой прибор в списке справа." }
        return "Поиск идёт автоматически. Если прибор не появляется, проверьте кабель и питание."
    }

    private var rangeStep: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Что будем наблюдать?").font(.system(size: 26, weight: .bold))
            Text(reusing ? "Оставьте прежнюю антенну в том же положении. Проверим, что изменилось с прошлого визита."
                           : "Сначала изучим обычный фон, затем включим охрану. Оставьте антенну на месте.")
                .font(.system(size: 15)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            option(.full, icon: "waveform.path.ecg", title: "Весь диапазон", band: "100 кГц – 6 ГГц",
                   note: "Ищем новые и пропавшие сигналы. Прибор сам перепроверит пики. Обзор может занять чуть дольше.")
            option(.fm, icon: "radio", title: "Быстрая проверка FM", band: "88–108 МГц",
                   note: "Для знакомства с программой.")
            placeFields
            if selection.range == .full {
                Toggle("Разрешаю включить режим Ultra на tinySA", isOn: $selection.ultra)
                    .accessibilityIdentifier("wizard.ultra")
                Text("Ultra нужен для верхних частот. На графике возможны зеркальные пики.")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            if let validationIssue {
                Label(validationIssue, systemImage: "exclamationmark.circle")
                    .foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
            }
        }.disabled(busy)
    }

    private var placeFields: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                if sites.isEmpty { Text("Место") }
                else {
                    Picker("Место", selection: Binding(get: { selectedSite }, set: { next in
                        guard selectedSite != next else { return }
                        rememberDraft()
                        chooseSite(next)
                    })) {
                        ForEach(sites, id: \.self) { Text($0).tag($0) }
                        Divider()
                        Text("Новое место…").tag("")
                    }.accessibilityIdentifier("wizard.site")
                }
                if selectedSite.isEmpty {
                    TextField("Например, Офис", text: $profile.site)
                        .accessibilityLabel("Название места").accessibilityIdentifier("wizard.site.name")
                }
                if !reusing {
                    Picker("Обучение", selection: $profile.learn) {
                        ForEach(selection.range.durations, id: \.passes) { duration in
                            Text("\(duration.label) · \(duration.passes) обх.").tag(duration.passes)
                        }
                    }.frame(width: 232).accessibilityIdentifier("wizard.duration")
                }
            }
            if !candidates.isEmpty {
                Picker("Фон", selection: $profile.referenceID) {
                    Text("Изучить заново · прежние версии сохранятся").tag("")
                    ForEach(candidates) { visit in
                        Text("\(visit.date.formatted(date: .abbreviated, time: .standard)) · \(visit.plan.learn) проходов")
                            .tag(visit.id)
                    }
                }.accessibilityIdentifier("wizard.reference")
                if reusing {
                    if checkedID != profile.referenceID {
                        Text("Проверяем предыдущий сеанс…").foregroundStyle(.secondary)
                    } else if phase == "partial" {
                        Text("Фон сохранён частично. Некоторые участки могут остаться без охраны.").foregroundStyle(.orange)
                    } else if !canReuse {
                        Text("Завершённое обучение не найдено. Выберите другой сеанс или изучите фон заново.")
                            .foregroundStyle(.orange)
                    } else {
                        Text("Проверка по сохранённому фону · 3 обхода").foregroundStyle(.secondary)
                    }
                }
            }
            DisclosureGroup(isExpanded: $editingRules) {
                ruleFields
            } label: {
                Text("Правила для места · \(profile.rules.count)" +
                     (selection.range == .full ? (profile.priority.isEmpty ? "    Приоритетная частота" : "    Приоритет \(profile.priority) МГц") : ""))
            }
            .accessibilityIdentifier("wizard.rules")
        }.textFieldStyle(.roundedBorder)
    }

    private var ruleFields: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Правила сохраняются для этого места и диапазона при запуске. Ограничения уровня действуют и во время обучения.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            ForEach($profile.rules) { $rule in
                NativeWizardRuleEditor(rule: $rule) {
                    let id = rule.id
                    profile.rules.removeAll { $0.id == id }
                }
            }
            Button("Добавить правило", systemImage: "plus") {
                profile.rules.append(NativeWizardRule())
            }.disabled(profile.rules.count >= 32).accessibilityIdentifier("wizard.rule.add")
            if selection.range == .full {
                HStack {
                    Text("Чаще проверять участок около")
                    TextField("Необязательно", text: $profile.priority)
                        .frame(maxWidth: 145).accessibilityLabel("Приоритетная частота, МГц")
                        .accessibilityIdentifier("wizard.priority")
                    Text("МГц")
                }
                Text("Дополнительные проверки увеличат время общего обхода.").font(.callout).foregroundStyle(.secondary)
            }
        }.padding(.top, 8)
    }

    private func rememberDraft() {
        drafts[selection.range, default: [:]][selectedSite] = profile
        previousSites[selection.range] = selectedSite
    }

    private func chooseSite(_ site: String) {
        selectedSite = site
        if let draft = drafts[selection.range]?[site] { profile = draft }
        else {
            profile = NativeWizardProfile(latest: visits.first { $0.monitor.site == site })
            if site.isEmpty, !visits.isEmpty { profile.site = "" }
        }
        checkedID = nil
        phase = nil
        problem = nil
    }

    private func loadPlaces(_ sessions: [PlatformSession]) {
        visits = sessions.compactMap { NativeWizardVisit($0, range: selection.range) }.sorted { $0.date > $1.date }
        chooseSite(previousSites[selection.range] ?? visits.first?.monitor.site ?? "")
        loadedPlaces = true
    }

    private func checkReference() async {
        checkedID = nil
        phase = nil
        guard reviewing, let prior else { return }
        guard let client = model.operatorClient, client.baseURL.isLoopback,
              core.ownsProcess, core.endpoint == model.connectedServerURL else {
            checkedID = prior.id
            return
        }
        let frame = try? await client.latestZS407Sweep(sessionID: prior.id, streamID: prior.streamID)
        guard !Task.isCancelled, model.operatorClient === client, profile.referenceID == prior.id else { return }
        phase = prior.phase(frame)
        checkedID = prior.id
    }

    private func option(_ range: NativeWizardSelection.Range, icon: String, title: String,
                        band: String, note: String) -> some View {
        let checked = selection.range == range
        return Button {
            guard !checked else { return }
            rememberDraft()
            selection.choose(range)
            loadPlaces(model.sessions)
            problem = nil
        } label: {
            HStack(spacing: 14) {
                Image(systemName: icon).font(.title2).frame(width: 26).foregroundStyle(checked ? accent : .secondary)
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Text(title).font(.system(size: 15, weight: .semibold))
                        Spacer()
                        Text(band).foregroundStyle(.secondary).monospacedDigit()
                    }
                    Text(note).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                Image(systemName: checked ? "checkmark.circle.fill" : "circle")
                    .font(.title3).foregroundStyle(checked ? accent : .secondary)
            }
            .padding(15)
            .background(checked ? accent.opacity(0.055) : Color.clear, in: RoundedRectangle(cornerRadius: 12))
            .overlay(RoundedRectangle(cornerRadius: 12).stroke(checked ? accent : .primary.opacity(0.15), lineWidth: checked ? 2 : 1))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(checked ? .isSelected : [])
        .accessibilityIdentifier(range == .full ? "wizard.full" : "wizard.fm")
    }

    private var actions: some View {
        HStack {
            if reviewing {
                Button("Назад", systemImage: "chevron.left") { selection.back(); problem = nil }
                    .accessibilityIdentifier("wizard.back")
            } else {
                Button("Открыть архив", systemImage: "clock.arrow.circlepath") { job = .archive }
                    .buttonStyle(.link).accessibilityIdentifier("wizard.archive")
            }
            Spacer()
            if let job { ProgressView().controlSize(.small); Text(job.title).foregroundStyle(.secondary) }
            Button {
                job = reviewing ? .start : .prepare
            } label: {
                Text(reviewing ? (reusing ? "Проверить фон" : "Начать обучение") : "Далее").frame(minWidth: 118)
            }
            .keyboardShortcut(.defaultAction)
            .controlSize(.large).buttonStyle(.borderedProminent)
            .disabled(reviewing ? (!selection.canStart || !canReuse || validationIssue != nil) : !selected)
            .accessibilityIdentifier(reviewing ? "wizard.start" : "wizard.next")
        }.disabled(busy)
    }

    private func scan() {
        let previous = selection.port
        let wasReviewing = reviewing
        selection.refresh(NativeWizardPorts.available())
        if wasReviewing && !reviewing { problem = "Подключение изменилось. Проверьте прибор ещё раз." }
        else if previous != selection.port { problem = nil }
    }

    private func perform(_ action: Job) async {
        problem = nil
        defer { job = nil }
        do {
            let previous = selection.port
            try await NativeWizardConnection.prepare(model: model, core: core, connection: connection)
            try Task.checkCancellation()
            if action == .archive {
                if model.sessions.isEmpty { problem = "Архив пока пуст. Начните обучение, чтобы сохранить первые измерения." }
                else { finish(.console, .archive) }
                return
            }
            scan()
            guard let port = selection.port, previous == port else {
                problem = "Прибор отключён или изменился. Проверьте подключение."
                return
            }
            if action == .prepare {
                try await model.operatorClient?.requireZS407Support(guardMode: true, monitor: true)
                try Task.checkCancellation()
                if !loadedPlaces { loadPlaces(model.sessions) }
                selection.review()
            } else {
                guard canReuse else { return }
                try await model.startWizardSurvey(port: port.path, plan: selection.plan(learn: passes),
                                                  monitor: parameters())
                try Task.checkCancellation()
                finish(.monitor, .observation)
            }
        } catch is CancellationError {
            problem = "Подключение изменилось. Проверьте прибор и повторите попытку."
        } catch {
            if action == .start {
                selection.back()
                problem = "Не удалось начать приём. Проверьте, что подключён ZS407 и порт свободен. " + error.localizedDescription
            } else { problem = error.localizedDescription }
        }
    }
}

private struct NativeWizardRuleEditor: View {
    @Binding var rule: NativeWizardRule
    let remove: () -> Void
    private typealias Kind = PlatformZS407Monitor.Rule.Kind

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                TextField("Название правила", text: $rule.name).accessibilityLabel("Название правила")
                Picker("Действие", selection: $rule.kind) {
                    Text("Знакомый сигнал").tag(Kind.allowed)
                    Text("Следить за изменениями").tag(Kind.watch)
                    Text("Лимит · 3 из 4").tag(Kind.limit)
                    Text("Лимит · сразу").tag(Kind.immediate)
                }.labelsHidden().frame(width: 220)
                Button("Убрать правило", systemImage: "minus.circle", action: remove)
                    .labelStyle(.iconOnly).help("Убрать из следующего сеанса")
            }
            HStack {
                Text("От")
                TextField("МГц", text: $rule.start).accessibilityLabel("Начало, МГц")
                Text("до")
                TextField("МГц", text: $rule.stop).accessibilityLabel("Конец, МГц")
                Text("МГц")
                if rule.kind == .immediate || rule.kind == .limit {
                    Text("Лимит")
                    TextField("−60", text: $rule.limit).frame(width: 70).accessibilityLabel("Лимит, дБм")
                    Text("дБм")
                }
            }
            if rule.kind == .allowed {
                Text("Совпадение частоты не отключает предупреждения.").font(.callout).foregroundStyle(.secondary)
            }
        }
        .padding(10).background(.primary.opacity(0.045), in: RoundedRectangle(cornerRadius: 10))
    }
}
