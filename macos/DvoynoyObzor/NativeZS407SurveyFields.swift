import Foundation
import SpektrKomandy
import SwiftUI

/// Guard settings are independent of the existing single-window receive fields.
struct NativeZS407SurveyDraft {
    var startMHz = "88" { didSet { boundsChanged() } }
    var stopMHz = "108" { didSet { boundsChanged() } }
    var stepHz = 100_000 {
        didSet {
            rbwHz = stepHz == PlatformZS407Survey.fullRangeStepHz ? 850_000 : 30_000
            ultra = false
        }
    }
    var rbwHz = 30_000 { didSet { ultra = false } }
    var learn = 12
    var marginDb = 15
    var ultra = false

    var fullRange: Bool {
        (try? NativeHistoryFrequencyInput.hz(startMHz)) == 100_000 &&
            (try? NativeHistoryFrequencyInput.hz(stopMHz)) == 6_000_000_000
    }

    private mutating func boundsChanged() {
        ultra = false
        if stepHz == PlatformZS407Survey.fullRangeStepHz && !fullRange { stepHz = 100_000 }
    }

    var needsUltra: Bool {
        ((try? NativeHistoryFrequencyInput.hz(stopMHz)) ?? 0) > 800_000_000
    }

    var alignedEnd: String? {
        guard let start = try? NativeHistoryFrequencyInput.hz(startMHz),
              let stop = try? NativeHistoryFrequencyInput.hz(stopMHz),
              start >= 100_000, start < stop, stop <= 6_000_000_000, stepHz > 0 else { return nil }
        let aligned = stop - (stop - start) % Int64(stepHz)
        guard aligned > start, aligned < stop else { return nil }
        return NativeHistoryFrequencyInput.mhz(aligned).replacingOccurrences(of: ".", with: ",")
    }

    func configuration() throws -> PlatformZS407Survey {
        try PlatformZS407Survey(startHz: Int(NativeHistoryFrequencyInput.hz(startMHz)),
                                stopHz: Int(NativeHistoryFrequencyInput.hz(stopMHz)),
                                stepHz: stepHz, rbwHz: rbwHz, ultra: ultra, learn: learn, marginDb: marginDb)
    }
}

struct NativeZS407SurveyFields: View {
    @Binding var draft: NativeZS407SurveyDraft

    private func preset(_ start: String, _ stop: String, wide: Bool = false) -> some View {
        Button {
            draft.startMHz = start
            draft.stopMHz = stop
            draft.stepHz = wide ? 1_000_000 : 100_000
            draft.rbwHz = wide ? 850_000 : 30_000
        } label: {
            Text(wide ? "1–6000 · RBW 850" : "\(start)–\(stop) МГц").frame(maxWidth: .infinity)
        }
        .help(wide ? "1–6000 МГц с шагом 1 МГц и полосой 850 кГц. Соседние сигналы могут сливаться."
                   : "Шаг 100 кГц, полоса 30 кГц")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Grid(verticalSpacing: 6) {
                GridRow {
                    Button {
                        draft.startMHz = "0,1"
                        draft.stopMHz = "6000"
                        draft.stepHz = PlatformZS407Survey.fullRangeStepHz
                    } label: {
                        Text("Весь диапазон · 10 001 точка").frame(maxWidth: .infinity)
                    }
                    .gridCellColumns(2)
                    .help("От 0,1 до 6000 МГц включительно, шаг 599,99 кГц, полоса 850 кГц")
                    .accessibilityIdentifier("zs407.guard.full-range")
                }
                GridRow {
                    preset("88", "108")
                    preset("88", "800")
                }
                GridRow {
                    preset("0,1", "6000")
                    preset("1", "6000", wide: true).accessibilityIdentifier("zs407.guard.wide")
                }
            }
            HStack {
                Text("От, МГц")
                TextField("88", text: $draft.startMHz).accessibilityIdentifier("zs407.guard.start")
                Text("До, МГц")
                TextField("108", text: $draft.stopMHz).accessibilityIdentifier("zs407.guard.stop")
            }.textFieldStyle(.roundedBorder)
            Picker("Шаг, кГц", selection: $draft.stepHz) {
                Text("30").tag(30_000)
                Text("100").tag(100_000)
                if draft.fullRange { Text("599,99").tag(PlatformZS407Survey.fullRangeStepHz) }
                Text("1000").tag(1_000_000)
            }.pickerStyle(.segmented).accessibilityIdentifier("zs407.guard.step")
            if draft.stepHz == 1_000_000 {
                Picker("RBW, кГц", selection: $draft.rbwHz) {
                    Text("30").tag(30_000)
                    Text("850").tag(850_000)
                }.pickerStyle(.segmented).accessibilityIdentifier("zs407.guard.rbw")
            }
            if draft.rbwHz == 850_000 {
                Text("При RBW 850 кГц частотное разрешение ниже. Близкие по частоте сигналы могут сливаться.")
                    .font(.callout).foregroundStyle(.orange)
            }
            if let end = draft.alignedEnd {
                Button("Сдвинуть конец вниз до \(end) МГц") { draft.stopMHz = end }
            }
            HStack {
                Stepper("Проходы фона · \(draft.learn)", value: $draft.learn, in: 4...30)
                    .accessibilityIdentifier("zs407.guard.learn")
                Spacer()
                Stepper("Превышение · \(draft.marginDb) дБ", value: $draft.marginDb, in: 3...30)
                    .accessibilityIdentifier("zs407.guard.margin")
            }
            if draft.needsUltra {
                Text("Выше 800 МГц прибор перейдёт в экспериментальный режим Ultra. Возможны зеркальные пики.")
                    .foregroundStyle(.orange).font(.callout)
                Toggle("Разрешаю включить Ultra для этого сеанса", isOn: $draft.ultra)
                    .accessibilityIdentifier("zs407.guard.ultra")
            }
            if let plan = try? draft.configuration() {
                Text("За проход · \(plan.points) точек · окон \(plan.windows) · RBW \(plan.rbwHz / 1000) кГц")
                    .monospacedDigit().font(.callout)
            }
            Text("Прибор обходит окна по очереди. Короткий сигнал может закончиться между проходами." +
                 (draft.stepHz > draft.rbwHz ? " Шаг шире полосы RBW. Узкий сигнал между точками можно пропустить." : ""))
                .font(.caption).foregroundStyle(.secondary)
            Text("После заданного числа полных проходов фон фиксируется и охрана включается автоматически.")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
}
