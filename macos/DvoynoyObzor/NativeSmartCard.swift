import SwiftUI
import SpektrKomandy

extension PlatformZS407SmartChange {
    var title: String {
        switch kind {
        case .new: "Первое превышение"
        case .repeat: "Сигнал повторился"
        case .confirmed: "Повторяющийся сигнал"
        case .persistent: "Устойчивое превышение"
        case .ended: "Превышение закончилось"
        case .gone: "Привычный сигнал пропал"
        case .returned: "Сигнал вернулся"
        case .masked: "Сигнал скрыт шумом?"
        case .reception: "Проверьте антенну"
        case .rule: "Нарушено правило"
        case .resolved: "Уровень в окне снова в норме"
        case .changed: "Изменение в контрольной полосе"
        }
    }
    var tint: Color {
        switch priority {
        case .alarm: .red
        case .review: .orange
        case .info: kind == .resolved || kind == .returned ? .green : .blue
        }
    }
    var icon: String {
        switch priority {
        case .alarm: "exclamationmark.octagon.fill"
        case .review: "exclamationmark.triangle.fill"
        case .info: "waveform.path"
        }
    }
    var ruleEvent: Bool { kind == .rule || kind == .resolved }
    var comparison: String {
        let level = guardLevel(levelDbm) + " дБм"
        let label = ruleEvent ? "лимит" : "порог"
        let delta = levelDbm - thresholdDbm
        if abs(delta) < 0.05 || [.masked, .reception, .resolved, .ended, .returned].contains(kind) {
            return "\(level) · \(label) \(guardLevel(thresholdDbm)) дБм"
        }
        let relative = delta > 0 ? "выше" : "ниже"
        return "\(level) · на \(guardLevel(abs(delta))) дБ \(relative) \(ruleEvent ? "лимита" : "порога")"
    }
    var visitsLabel: String {
        switch kind {
        case .gone: return "Без пика · \(hits) из \(visits)"
        case .returned: return "Пик вернулся · \(hits) из \(visits)"
        case .masked, .reception: return "Проверьте условия приёма"
        default: return "Превышения · \(hits) из \(visits)"
        }
    }
}

extension PlatformZS407SmartChange.Detail {
    var summary: String {
        switch status {
        case .peak:
            guard let peakHz, let peakDbm else { return "Уточнение недоступно" }
            return "Пик при повторе · \(guardMHz(peakHz)) · \(guardLevel(peakDbm)) дБм"
        case .notSeen: return "При повторной проверке пик не виден"
        case .ambiguous: return "При повторе не удалось выделить один пик"
        case .unavailable: return "Повторный замер недоступен"
        }
    }

    var spanDescription: String? {
        guard status == .peak else { return nil }
        guard let widthHz, let shape else { return "Оценить ширину пика не удалось" }
        let form = switch shape {
        case .compact: "Узкий пик"
        case .band: "Полоса"
        case .broad: "Широкая полоса"
        }
        return "\(form) · видимая ширина ≈ \(widthHz / 1_000) кГц"
    }
}

/// Render the same supplementary evidence in the live card and saved journal.
/// Never substitute its timestamp, frequency or dBm for the original sweep.
struct NativeSmartDetail: View {
    let detail: PlatformZS407SmartChange.Detail
    let expanded: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Label(detail.summary, systemImage: "magnifyingglass").font(.callout)
            if expanded {
                if let span = detail.spanDescription { Text(span) }
                if detail.status != .unavailable {
                    let stamp = detail.endedAt.flatMap(NativeSpectrumTimeline.date)
                        .map { " · \(NativeSpectrumTimeline.utc($0)) UTC" } ?? ""
                    Text("Шаг \(detail.stepHz / 1_000) кГц\(stamp)").foregroundStyle(.secondary)
                }
            }
        }
        .font(.caption)
        .monospacedDigit()
        .fixedSize(horizontal: false, vertical: true)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("zs407.smart.detail")
    }
}

/// Keep the evidence of this transition fixed while the main window scans on.
private struct SmartComparison: View {
    let alert: NativeSmartAlert

    var body: some View {
        let event = alert.event
        let hz = alert.evidence.grid
        let reference = alert.evidence.reference
        let center = hz.firstIndex(of: event.hz) ?? 0
        let left = max(0, min(center - 8, (hz.firstIndex(of: event.startHz) ?? center) - 3))
        let right = min(hz.count - 1, max(center + 8, (hz.firstIndex(of: event.stopHz) ?? center) + 3))
        let current = Array(alert.evidence.levels[left...right])
        let baseline = reference.isEmpty ? [] : Array(reference[left...right])
        if let scale = PlatformSpectrumScale.fit(current + baseline + [event.thresholdDbm]) {
            VStack(spacing: 4) {
                HStack {
                    Text("Замер \(guardLevel(event.levelDbm))").foregroundStyle(.teal)
                    if !baseline.isEmpty {
                        Text("Фон \(guardLevel(reference[center]))").foregroundStyle(.secondary)
                    }
                    Spacer()
                    Text("дБм")
                }
                Canvas { context, size in
                    func point(_ index: Int, _ value: Double) -> CGPoint {
                        .init(x: size.width * CGFloat(index) / CGFloat(right - left),
                              y: size.height * CGFloat(1 - scale.fraction(value)))
                    }
                    func trace(_ levels: [Double]) -> Path {
                        Path { path in
                            for (index, level) in levels.enumerated() {
                                if index == 0 { path.move(to: point(index, level)) }
                                else { path.addLine(to: point(index, level)) }
                            }
                        }
                    }
                    context.stroke(trace(baseline), with: .color(.secondary),
                                   style: StrokeStyle(lineWidth: 1.4, dash: [4, 3]))
                    context.stroke(trace(current), with: .color(.teal), lineWidth: 1.8)
                    let marker = point(center - left, event.levelDbm)
                    let limit = point(center - left, event.thresholdDbm)
                    // This threshold belongs only to the selected bin.
                    var bar = Path()
                    bar.move(to: CGPoint(x: limit.x - 10, y: limit.y))
                    bar.addLine(to: CGPoint(x: limit.x + 10, y: limit.y))
                    context.stroke(bar, with: .color(.orange), lineWidth: 2)
                    context.fill(Path(ellipseIn: CGRect(x: marker.x - 3.5, y: marker.y - 3.5, width: 7, height: 7)),
                                 with: .color(event.tint))
                }.frame(height: 66)
                HStack {
                    Text(guardMHz(hz[left]))
                    Spacer()
                    Text(guardMHz(hz[right]))
                }.foregroundStyle(.secondary)
            }
            .font(.caption.monospacedDigit())
            .accessibilityElement(children: .combine)
        }
    }
}

private struct SmartCard: View {
    let row: NativeSmartEpisodes.Row
    let acknowledge: (NativeSmartAlert) -> Void
    let original: (NativeSmartAlert) -> Void
    @State private var expanded = false

    var body: some View {
        let alert = row.presented
        let event = alert.event
        let decimals = alert.frame.sweep.settings?["rbw_requested_hz"]?.zsInt == 850_000 ? 1 : 2
        let frequency = (Double(event.hz) / 1_000_000).formatted(.number.precision(.fractionLength(decimals)))
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Label(event.title, systemImage: event.icon).font(.headline).foregroundStyle(event.tint)
                Spacer()
                Text(NativeSpectrumTimeline.utc(alert.evidence.time) + " UTC")
                    .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
            }
            if row.reviewPeak {
                Label("\(row.alert.event.title) · \(NativeSpectrumTimeline.utc(row.alert.evidence.time)) UTC",
                      systemImage: "clock.arrow.circlepath")
                    .font(.callout).foregroundStyle(.secondary)
            }
            if event.priorityScan {
                Label("Приоритетная проверка · окно \(alert.evidence.index + 1)", systemImage: "scope")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if !event.rule.isEmpty { Text("«\(event.rule)»").fontWeight(.semibold) }
            Text("≈ \(frequency) МГц").font(.title2.bold().monospacedDigit())
            Text(event.comparison).font(.callout.monospacedDigit())
            HStack(spacing: 4) {
                ForEach((0..<event.visits).reversed(), id: \.self) { bit in
                    Capsule().fill(event.mask & (1 << bit) == 0 ? Color.secondary.opacity(0.25) : event.tint)
                        .frame(width: 15, height: 7)
                }
                Text(event.visitsLabel).font(.caption)
            }.accessibilityElement(children: .combine)
            SmartComparison(alert: alert)
            if let detail = event.detail { NativeSmartDetail(detail: detail, expanded: expanded) }
            Text(verbatim: event.source).fontWeight(.medium)
            if expanded {
                Text(verbatim: event.reason).font(.callout)
                Text("\(event.ruleEvent ? "Лимит" : "Порог") \(guardLevel(event.thresholdDbm)) дБм · проход \(alert.frame.pass)")
                    .font(.caption).foregroundStyle(.secondary)
                HStack {
                    Button(row.reviewPeak ? "Замер тревоги" : "Исходное измерение") { original(alert) }
                    if row.reviewPeak {
                        Button("Последний замер") { original(row.alert) }
                    }
                }.controlSize(.small)
            }
            HStack {
                Button(expanded ? "Свернуть" : "Подробнее") { expanded.toggle() }
                Spacer()
                Button(row.accepted ? "Просмотрено" : "Принято") { acknowledge(row.alert) }
                    .disabled(row.accepted)
                    .help("Отметить просмотр. Порог и правила останутся прежними.")
                    .accessibilityIdentifier("zs407.smart.accept")
            }.controlSize(.small).padding(.top, 3)
        }
        .fixedSize(horizontal: false, vertical: true)
        .padding(12)
        .background(event.tint.opacity(0.08), in: RoundedRectangle(cornerRadius: 12))
        .accessibilityIdentifier("zs407.smart.card")
    }
}

struct NativeSmartPanel: View {
    let episodes: NativeSmartEpisodes
    let acknowledge: (NativeSmartAlert) -> Void
    let journal: () -> Void
    @State private var selected: PlatformExactID?
    @State private var source: NativeSmartAlert?

    var body: some View {
        let row = episodes.rows.first { $0.id == selected }
        let top = episodes.first
        let current = row ?? top
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(episodes.pending == 0 ? "Последние события" : "Проверить · \(episodes.pending)")
                    .font(.headline)
                Spacer()
                Button("Журнал", action: journal).controlSize(.small)
            }
            if episodes.rows.isEmpty {
                Text("Изменения появятся здесь. Первое превышение записывается без звука, если нет срочного правила.")
                    .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            ScrollViewReader { proxy in
              ScrollView {
                LazyVStack(alignment: .leading, spacing: 8) {
                    if let current {
                        SmartCard(row: current, acknowledge: { alert in
                            acknowledge(alert)
                            selected = nil
                        }, original: { source = $0 })
                        .id(current.id)
                    }
                    ForEach(episodes.rows.filter { $0.id != current?.id }) { item in
                        let event = item.presented.event
                        Button {
                            selected = item.id
                        } label: {
                            HStack {
                                Image(systemName: item.accepted ? "checkmark.circle" : event.icon)
                                    .foregroundStyle(item.accepted ? Color.secondary : event.tint)
                                Text(item.reviewPeak ? "Было · \(event.title)" : event.title).lineLimit(1)
                                Spacer()
                                Text(guardMHz(event.hz)).font(.caption.monospacedDigit())
                            }.contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .help("Открыть карточку события")
                        Divider()
                    }
                }
              }
              .onChange(of: top?.alert.frame.sweep.exactID) { _, _ in
                  if let top, top.importance >= 2 { selected = nil }
              }
              .onChange(of: current?.id) { _, id in
                  if let id, selected != nil || (current?.importance ?? 0) >= 2 {
                      proxy.scrollTo(id, anchor: .top)
                  }
              }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .sheet(item: $source) { item in
            SmartOriginal(alert: item)
        }
    }
}

private struct SmartOriginal: View {
    let alert: NativeSmartAlert
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        let measurement = alert.evidence
        VStack(alignment: .leading) {
            HStack {
                Text(measurement.priority ? "Приоритетная проверка" : "Исходное измерение").font(.headline)
                Spacer()
                Button("Закрыть") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            Text(verbatim: measurement.endedAt).textSelection(.enabled)
            Text("Окно \(measurement.index + 1) · \(guardMHz(alert.event.hz)) · \(alert.event.comparison)")
                .font(.callout)
            if let detail = alert.event.detail { NativeSmartDetail(detail: detail, expanded: true) }
            SmartComparison(alert: alert)
            List(measurement.grid.indices, id: \.self) { i in
                HStack {
                    Text("\(measurement.grid[i]) Гц")
                    Spacer()
                    Text(verbatim: "\(measurement.levels[i]) дБм")
                }.monospacedDigit().textSelection(.enabled)
            }
        }.padding().frame(width: 470, height: 430)
    }
}
