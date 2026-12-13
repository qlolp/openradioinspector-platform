package org.openradioinspector.field

internal data class GuardBand(val startHz: Long, val stopHz: Long, val label: String)

/** Offline display projection of ori-guard/band-plan-ru-v1.json. Never an input to detection. */
internal object GuardBands {
    private data class Entry(val start: Long, val end: Long, val title: String, val uses: String)

    // Merge adjacent or nested allocations for a readable scale. Keep narrower hints below.
    private val plan = listOf(
        Entry(526_500, 1_606_500, "СВ", "средневолновое вещание"),
        Entry(26_957_000, 27_283_000, "27 МГц", "устройства малого радиуса действия"),
        Entry(40_660_000, 40_700_000, "40,68 МГц", "радиоуправление"),
        Entry(87_500_000, 108_000_000, "FM", "FM-вещание, беспроводное аудио"),
        Entry(108_000_000, 117_975_000, "Авианавигация", "авиационная радионавигация"),
        Entry(117_975_000, 137_000_000, "Авиасвязь", "авиационная связь"),
        Entry(144_000_000, 146_000_000, "2 м", "радиолюбительская связь"),
        Entry(149_950_000, 150_062_500, "150 МГц", "радиосигнализация"),
        Entry(156_012_500, 158_012_500, "Морская УКВ", "морская связь"),
        Entry(160_612_500, 162_037_500, "Морская УКВ", "морская связь"),
        Entry(163_200_000, 164_212_500, "Авиасвязь", "технологическая связь гражданской авиации"),
        Entry(166_700_000, 166_850_000, "Связь", "производственная связь"),
        Entry(167_150_000, 167_500_000, "Связь", "производственная связь"),
        Entry(174_000_000, 230_000_000, "ОВЧ", "радиовещание"),
        Entry(300_012_500, 300_512_500, "Речная УКВ", "связь на внутренних водных путях"),
        Entry(336_012_500, 336_512_500, "Речная УКВ", "связь на внутренних водных путях"),
        Entry(430_000_000, 440_000_000, "70 см", "радиолюбительская связь"),
        Entry(446_000_000, 446_200_000, "PMR446", "портативные рации PMR446"),
        Entry(457_400_000, 458_450_000, "Связь", "сухопутная подвижная связь"),
        Entry(467_400_000, 468_450_000, "Связь", "сухопутная подвижная связь"),
        Entry(470_000_000, 638_000_000, "УВЧ", "радиовещание"),
        Entry(646_000_000, 686_000_000, "УВЧ", "радиовещание"),
        Entry(694_000_000, 726_000_000, "УВЧ", "радиовещание"),
        Entry(791_000_000, 821_000_000, "800 МГц", "широкополосный доступ"),
        Entry(832_000_000, 862_000_000, "850 МГц", "широкополосный доступ"),
        Entry(863_000_000, 870_000_000, "868 · телеметрия", "устройства малого радиуса действия, телеметрия"),
        Entry(876_000_000, 880_000_000, "ЖД", "железнодорожная связь"),
        Entry(880_000_000, 915_000_000, "Сотовая", "сотовая связь"),
        Entry(921_000_000, 925_000_000, "ЖД", "железнодорожная связь"),
        Entry(925_000_000, 960_000_000, "Сотовая", "сотовая связь"),
        Entry(1_164_000_000, 1_260_000_000, "GNSS", "спутниковая навигация GNSS и другие службы"),
        Entry(1_559_000_000, 1_610_000_000, "GNSS", "спутниковая навигация GNSS и другие службы"),
        Entry(1_710_000_000, 1_785_000_000, "LTE B3", "сотовая связь, включая LTE B3"),
        Entry(1_805_000_000, 1_880_000_000, "LTE B3", "сотовая связь, включая LTE B3"),
        Entry(1_920_000_000, 1_980_000_000, "LTE B1", "сотовая связь, включая LTE B1"),
        Entry(2_110_000_000, 2_170_000_000, "LTE B1", "сотовая связь, включая LTE B1"),
        Entry(2_400_000_000, 2_483_500_000, "2,4 ГГц · Wi-Fi / BT / IoT", "Wi-Fi, Bluetooth, Zigbee, Thread и другие устройства"),
        Entry(5_150_000_000, 5_350_000_000, "5,2 ГГц · WLAN", "Wi-Fi и другие беспроводные сети"),
        Entry(5_470_000_000, 5_850_000_000, "5 ГГц · WLAN", "Wi-Fi и другие беспроводные сети"),
    )

    /** Both ends are inclusive, matching the Rust lookup at a single frequency. */
    fun hint(hz: Long): String {
        val uses = plan.filter { hz in it.start..it.end }.map { it.uses }.toMutableList()
        when (hz) {
            in 161_962_500L..161_987_500L -> uses.add("канал AIS 1")
            in 162_012_500L..162_037_500L -> uses.add("канал AIS 2")
            in 433_050_000L..434_790_000L -> uses.add("датчики, сигнализация, радиометки")
            in 868_700_000L..869_200_000L -> uses.add("LoRa, в том числе профиль Meshtastic RU")
        }
        if (uses.isEmpty()) return "Полоса без подписи. Источник неизвестен"
        return "Возможные применения — " + uses.joinToString(", ")
    }

    /** Clip to the viewport. A label that only touches the outer edge has no width to draw. */
    fun spans(startHz: Long, stopHz: Long): List<GuardBand> {
        if (startHz > stopHz) return emptyList()
        return plan.mapNotNull {
            val left = maxOf(startHz, it.start)
            val right = minOf(stopHz, it.end)
            if (left < right || (left == right && startHz == stopHz)) GuardBand(left, right, it.title)
            else null
        }
    }
}
