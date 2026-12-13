import SwiftUI

struct NativeZS407Band: Hashable, Sendable {
    let startHz: Int64
    let stopHz: Int64
    let label: String
}

/// Offline display projection of ori-guard/band-plan-ru-v1.json, shared in meaning
/// with Android GuardBands. These labels never participate in event detection.
enum NativeZS407Bands {
    private typealias Entry = (start: Int64, end: Int64, title: String, uses: String)

    // Merge adjacent and nested allocations on the axis, keeping specific uses in hint().
    private static let plan: [Entry] = [
        (526_500, 1_606_500, "СВ", "средневолновое вещание"),
        (26_957_000, 27_283_000, "27 МГц", "устройства малого радиуса действия"),
        (40_660_000, 40_700_000, "40,68 МГц", "радиоуправление"),
        (87_500_000, 108_000_000, "FM", "FM-вещание, беспроводное аудио"),
        (108_000_000, 117_975_000, "Авианавигация", "авиационная радионавигация"),
        (117_975_000, 137_000_000, "Авиасвязь", "авиационная связь"),
        (144_000_000, 146_000_000, "2 м", "радиолюбительская связь"),
        (149_950_000, 150_062_500, "150 МГц", "радиосигнализация"),
        (156_012_500, 158_012_500, "Морская УКВ", "морская связь"),
        (160_612_500, 162_037_500, "Морская УКВ", "морская связь"),
        (163_200_000, 164_212_500, "Авиасвязь", "технологическая связь гражданской авиации"),
        (166_700_000, 166_850_000, "Связь", "производственная связь"),
        (167_150_000, 167_500_000, "Связь", "производственная связь"),
        (174_000_000, 230_000_000, "ОВЧ", "радиовещание"),
        (300_012_500, 300_512_500, "Речная УКВ", "связь на внутренних водных путях"),
        (336_012_500, 336_512_500, "Речная УКВ", "связь на внутренних водных путях"),
        (430_000_000, 440_000_000, "70 см", "радиолюбительская связь"),
        (446_000_000, 446_200_000, "PMR446", "портативные рации PMR446"),
        (457_400_000, 458_450_000, "Связь", "сухопутная подвижная связь"),
        (467_400_000, 468_450_000, "Связь", "сухопутная подвижная связь"),
        (470_000_000, 638_000_000, "УВЧ", "радиовещание"),
        (646_000_000, 686_000_000, "УВЧ", "радиовещание"),
        (694_000_000, 726_000_000, "УВЧ", "радиовещание"),
        (791_000_000, 821_000_000, "800 МГц", "широкополосный доступ"),
        (832_000_000, 862_000_000, "850 МГц", "широкополосный доступ"),
        (863_000_000, 870_000_000, "868 · телеметрия", "устройства малого радиуса действия, телеметрия"),
        (876_000_000, 880_000_000, "ЖД", "железнодорожная связь"),
        (880_000_000, 915_000_000, "Сотовая", "сотовая связь"),
        (921_000_000, 925_000_000, "ЖД", "железнодорожная связь"),
        (925_000_000, 960_000_000, "Сотовая", "сотовая связь"),
        (1_164_000_000, 1_260_000_000, "GNSS", "спутниковая навигация GNSS и другие службы"),
        (1_559_000_000, 1_610_000_000, "GNSS", "спутниковая навигация GNSS и другие службы"),
        (1_710_000_000, 1_785_000_000, "LTE B3", "сотовая связь, включая LTE B3"),
        (1_805_000_000, 1_880_000_000, "LTE B3", "сотовая связь, включая LTE B3"),
        (1_920_000_000, 1_980_000_000, "LTE B1", "сотовая связь, включая LTE B1"),
        (2_110_000_000, 2_170_000_000, "LTE B1", "сотовая связь, включая LTE B1"),
        (2_400_000_000, 2_483_500_000, "2,4 ГГц · Wi-Fi / BT / IoT", "Wi-Fi, Bluetooth, Zigbee, Thread и другие устройства"),
        (5_150_000_000, 5_350_000_000, "5,2 ГГц · WLAN", "Wi-Fi и другие беспроводные сети"),
        (5_470_000_000, 5_850_000_000, "5 ГГц · WLAN", "Wi-Fi и другие беспроводные сети"),
    ]

    static func hint(_ hz: Int64) -> String {
        var uses = plan.filter { ($0.start...$0.end).contains(hz) }.map { $0.uses }
        switch hz {
        case 161_962_500...161_987_500: uses.append("канал AIS 1")
        case 162_012_500...162_037_500: uses.append("канал AIS 2")
        case 433_050_000...434_790_000: uses.append("датчики, сигнализация, радиометки")
        case 868_700_000...869_200_000: uses.append("LoRa, в том числе профиль Meshtastic RU")
        default: break
        }
        if uses.isEmpty { return "Полоса без подписи. Источник неизвестен" }
        return "Возможные применения — " + uses.joined(separator: ", ")
    }

    static func spans(_ startHz: Int64, _ stopHz: Int64) -> [NativeZS407Band] {
        guard startHz <= stopHz else { return [] }
        return plan.compactMap { entry in
            let left = max(startHz, entry.start)
            let right = min(stopHz, entry.end)
            // A shared endpoint matters for a point lookup but has no width on a chart.
            guard left < right || (left == right && startHz == stopHz) else { return nil }
            return NativeZS407Band(startHz: left, stopHz: right, label: entry.title)
        }
    }
}

struct NativeZS407Scale: View {
    let startHz: Int64
    let stopHz: Int64
    @State private var showingLegend = false

    private static let colors: [Color] = [.teal, .indigo, .orange, .pink]

    private func mhz(_ hz: Int64) -> String {
        (Double(hz) / 1_000_000).formatted(.number.grouping(.never).precision(.fractionLength(0...6)))
    }

    private func caption(_ band: NativeZS407Band) -> String {
        "\(mhz(band.startHz))–\(mhz(band.stopHz)) МГц · \(band.label)"
    }

    var body: some View {
        let bands = NativeZS407Bands.spans(startHz, stopHz)
        if startHz < stopHz {
            VStack(spacing: 4) {
                GeometryReader { geometry in
                    let scale = geometry.size.width / (Double(stopHz) - Double(startHz))
                    ZStack(alignment: .leading) {
                        Rectangle().fill(.secondary.opacity(0.1))
                        ForEach(bands.indices, id: \.self) { index in
                            let band = bands[index]
                            let width = Double(band.stopHz - band.startHz) * scale
                            Rectangle()
                                .fill(Self.colors[index % Self.colors.count].opacity(0.4))
                                .frame(width: width)
                                .overlay {
                                    ViewThatFits(in: .horizontal) {
                                        Text(band.label).fixedSize().padding(.horizontal, 3)
                                        Color.clear
                                    }
                                }
                                .clipped()
                                .help(caption(band))
                                .offset(x: (Double(band.startHz) - Double(startHz)) * scale)
                        }
                    }
                }
                .frame(height: 18)
                .accessibilityHidden(true)
                HStack {
                    Text("\(mhz(startHz)) МГц")
                    Spacer()
                    if bands.isEmpty {
                        Text("Нет подписей в справочнике").foregroundStyle(.secondary)
                    } else {
                        Button("Полосы РФ · \(bands.count)") { showingLegend.toggle() }
                            .controlSize(.small)
                            .popover(isPresented: $showingLegend) { legend(bands) }
                    }
                    Spacer()
                    Text("\(mhz(stopHz)) МГц")
                }.monospacedDigit()
            }.font(.caption)
        }
    }

    private func legend(_ bands: [NativeZS407Band]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Полосы в окне спектра").font(.headline)
            Text("Частота подсказывает возможное применение. Для определения источника нужны дополнительные данные.")
                .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(bands.indices, id: \.self) { index in
                        HStack {
                            Rectangle().fill(Self.colors[index % Self.colors.count]).frame(width: 10, height: 10)
                            Text(caption(bands[index])).monospacedDigit()
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.frame(maxHeight: 320)
        }.font(.callout).padding().frame(width: 420, alignment: .leading)
    }
}
