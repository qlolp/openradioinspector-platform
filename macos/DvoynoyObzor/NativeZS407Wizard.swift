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
            Text("Сначала программа изучит обычный фон, затем сама включит охрану. Пока идёт обучение, оставьте антенну на месте.")
                .font(.system(size: 15)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            option(.full, icon: "waveform.path.ecg", title: "Весь диапазон", band: "100 кГц – 6 ГГц",
                   note: "Для поиска новых сигналов. Обучение займёт около 4 минут.")
            option(.fm, icon: "radio", title: "Быстрая проверка FM", band: "88–108 МГц",
                   note: "Для знакомства с программой. Обучение займёт около 30 секунд.")
            if selection.range == .full {
                Toggle("Разрешаю включить режим Ultra на tinySA", isOn: $selection.ultra)
                    .accessibilityIdentifier("wizard.ultra")
                Text("Ultra нужен для верхних частот. На графике возможны зеркальные пики.")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            } else {
                Text("В этом режиме программа проверяет только диапазон FM.").foregroundStyle(.secondary)
            }
        }.disabled(busy)
    }

    private func option(_ range: NativeWizardSelection.Range, icon: String, title: String,
                        band: String, note: String) -> some View {
        let checked = selection.range == range
        return Button {
            selection.choose(range)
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
                Text(reviewing ? "Начать обучение" : "Далее").frame(minWidth: 118)
            }
            .keyboardShortcut(.defaultAction)
            .controlSize(.large).buttonStyle(.borderedProminent)
            .disabled(reviewing ? !selection.canStart : !selected)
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
                try await model.operatorClient?.requireZS407Support(guardMode: true)
                try Task.checkCancellation()
                selection.review()
            } else {
                try await model.startWizardSurvey(port: port.path, plan: selection.plan())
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
