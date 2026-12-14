package org.openradioinspector.field

import java.io.File
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class GuardBandsTest {
    @Test fun clipsToTheDisplayAndSkipsEdgeOnlyNeighbours() {
        assertEquals(listOf(GuardBand(88_000_000, 108_000_000, "FM")), GuardBands.spans(88_000_000, 108_000_000))
        assertEquals(listOf("FM", "Авианавигация"), GuardBands.spans(108_000_000, 108_000_000).map { it.label })
        assertTrue("FM" in GuardBands.hint(108_000_000))
        assertTrue("радионавигация" in GuardBands.hint(108_000_000))
        assertTrue(GuardBands.spans(2, 1).isEmpty())
        assertTrue(GuardBands.spans(5_350_000_000, 5_470_000_000).isEmpty())
        assertTrue(GuardBands.spans(100_000, 500_000).isEmpty())
        assertTrue("неизвестен" in GuardBands.hint(6_000_000_000))
    }

    @Test fun hintsDescribeSharedUseRatherThanNamingAnEmitter() {
        val shared = GuardBands.hint(2_437_000_000)
        for (protocol in listOf("Wi-Fi", "Bluetooth", "Zigbee", "Thread")) assertTrue(protocol in shared)
        assertFalse("Matter" in shared)
        assertTrue("GNSS" in GuardBands.hint(1_575_420_000))
        assertTrue("PMR446" in GuardBands.hint(446_006_250))
        assertTrue("датчики" in GuardBands.hint(433_920_000))
        assertTrue("Wi-Fi" in GuardBands.hint(5_800_000_000))
        assertTrue("неизвестен" in GuardBands.hint(5_400_000_000))
        val high = GuardBands.spans(5_725_000_000, 5_875_000_000).single()
        assertEquals(5_725_000_000L, high.startHz)
        assertEquals(5_850_000_000L, high.stopHz)
    }

    @Test fun meshtasticIsOnlyAHypothesisWithinTheRuProfile() {
        for (hz in listOf(868_700_000L, 868_950_000L, 869_200_000L)) {
            val result = GuardBands.hint(hz)
            assertTrue("Возможные" in result && "LoRa" in result && "Meshtastic RU" in result)
        }
        for (hz in listOf(868_699_999L, 869_200_001L)) assertFalse("Meshtastic" in GuardBands.hint(hz))
    }

    @Test fun androidProjectionCoversExactlyTheSameRangesAsTheSharedRussianGuide() {
        val source = generateSequence(File(".").canonicalFile) { it.parentFile }
            .map { File(it, "crates/ori-guard/src/band-plan-ru-v1.json") }.first { it.isFile }
        val items = JSONObject(source.readText()).getJSONArray("items")
        val ranges = List(items.length()) { i ->
            items.getJSONObject(i).let { it.getLong("start_hz")..it.getLong("end_hz") }
        }
        val scale = GuardBands.spans(0, 6_000_000_000)
        assertTrue(scale.zipWithNext().all { (a, b) -> a.stopHz <= b.startHz })
        val projected = scale.map { it.startHz..it.stopHz }
        // A piecewise-constant lookup can only change at an interval boundary.
        for (range in ranges + projected) {
            for (hz in listOf(range.first - 1, range.first, range.last, range.last + 1)) {
                assertEquals("Hz=$hz", ranges.any { hz in it }, projected.any { hz in it })
            }
        }
    }
}
