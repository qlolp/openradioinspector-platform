package org.openradioinspector.field

import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import java.io.File
import java.nio.file.Files
import java.time.Instant
import java.util.UUID
import java.util.zip.ZipFile

/** Synthetic adapter output in a disposable DB. No USB, notification or location permissions. */
@RunWith(AndroidJUnit4::class)
class FieldGuardInstrumentedTest {
    private val single = FieldConfig(1, "tinysa", 100_000_000L, 100_800_000L, 100_000L,
        points = 9, kind = "tinysa_zs407_rx", continuous = true, rbwHz = 30_000, guardLearn = 4, guardMarginDb = 10)

    internal fun fixture(config: FieldConfig, seq: Int, changed: Boolean, tile: Int = 0): String {
        val timestamp = Instant.now().toString()
        val settings = JSONObject().put("adapter", "synthetic-serial-fixture")
            .put("device_identity", JSONObject().put("deviceid", "synthetic"))
            .put("receive_profile", "tinysa-ultra-plus-zs407-receive-v1")
            .put("rbw_requested_hz", config.rbwHz).put("sequence", seq).put("simulated", false)
        val n = if (config.kind == ZS407_SURVEY) {
            settings.put("scan_index", tile).put("scan_total", 2).put("scan_pass", (seq + 1) / 2)
            150
        } else config.points
        return JSONObject().put("interval", JSONObject().put("started_at", timestamp).put("ended_at", timestamp))
            .put("settings", settings).put("level_unit", "dBm")
            .put("frequencies_hz", JSONArray(List(n) { config.startHz + (it + tile * n) * config.stepHz }))
            .put("levels", JSONArray(List(n) {
                when {
                    it == 2 && !changed -> -55.25
                    it == 7 && changed -> -62.5
                    else -> -100.0
                }
            })).toString()
    }

    private fun capture(config: FieldConfig, check: (FieldArchive) -> Unit, review: (File, String) -> Unit) {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val temp = Files.createTempDirectory(context.cacheDir.toPath(), "guard-test-").toFile()
        try {
            val id = UUID.randomUUID().toString()
            FieldArchive.create(File(temp, "field"), id, FieldDevice(1, "Synthetic", listOf("tinysa")), config).use {
                check(it)
                it.finish(null)
            }
            review(temp, id)
        } finally {
            temp.deleteRecursively()
        }
    }

    @Test
    fun alertsSurviveCloseAndTravelWithTheSourceSweep() {
        capture(single, { store ->
            for (seq in 1..8) {
                val frame = requireNotNull(store.measurement(fixture(single, seq, seq in 5..7), single).guard)
                assertEquals(seq >= 4, frame.armed)
                assertEquals(if (seq < 4) 0 else 9, frame.thresholds.size)
                assertEquals(when (seq) {
                    5 -> setOf("new")
                    7 -> setOf("gone", "persistent")
                    8 -> setOf("returned", "ended")
                    else -> emptySet()
                }, frame.hits.map { it.kind }.toSet())
            }
        }) { root, id ->
            val reader = SessionReview(root, id)
            val page = requireNotNull(reader.guardPage(0))
            assertEquals(5L, page.total)
            assertFalse(page.older)
            val source = page.entries.single { it.kind == "gone" }
            assertEquals(100_200_000L, source.hz)
            val sweep = requireNotNull(reader.source("tinysa", source.source, false))
            assertEquals(7, sweep.getJSONObject("settings").getInt("sequence"))
            val output = FieldExporter.build(FieldArchive.database(File(root, "field"), id),
                File(root, "export").apply { mkdir() })
            ZipFile(output).use { zip ->
                val events = zip.getInputStream(zip.getEntry("measurements.ndjson")).bufferedReader().useLines { rows ->
                    val iterator = rows.iterator()
                    assertEquals("openradioinspector-archive-ndjson", JSONObject(iterator.next()).getString("format"))
                    val records = iterator.asSequence().toList()
                    assertEquals(8, records.size)
                    records.sumOf { JSONObject(it).getJSONObject("measurement").getJSONObject("settings")
                        .getJSONObject("field_guard").getJSONArray("events").length() }
                }
                assertEquals(5, events)
            }
        }
    }

    @Test
    fun allWindowsMustFinishAndOnlyTheChangedWindowRaisesAnAlarm() {
        val plan = single.copy(kind = ZS407_SURVEY, points = 300, startHz = 5_970_100_000L,
            stopHz = 6_000_000_000L, ultra = true)
        capture(plan, { store ->
            for (seq in 1..10) {
                val tile = (seq - 1) % 2
                if (seq == 9) assertThrows(IllegalArgumentException::class.java) {
                    store.measurement(fixture(plan, 10, true, 1), plan)
                }
                val frame = requireNotNull(store.measurement(fixture(plan, seq, seq == 10, tile), plan).guard)
                assertEquals(seq >= 8, frame.armed)
                assertEquals(if (seq == 10) 1L else 0L, frame.count)
                if (seq == 10) assertEquals(5_985_800_000L, frame.hits.single().hz)
            }
        }) { root, id ->
            val reader = SessionReview(root, id)
            assertEquals(1L, requireNotNull(reader.guardPage(0)).total)
            assertEquals(10L, reader.exportContents().measurements)
        }
    }

    @Test
    fun journalIsPagedAndOptional() {
        capture(single, { store ->
            for (seq in 1..27) store.measurement(fixture(single, seq, seq > 4 && seq % 2 == 1), single)
        }) { root, id ->
            val reader = SessionReview(root, id)
            val first = requireNotNull(reader.guardPage(0))
            val last = requireNotNull(reader.guardPage(1))
            assertTrue(first.older)
            assertFalse(last.older)
            assertEquals(20, first.entries.size)
            assertEquals(3, last.entries.size)
            assertEquals(23, (first.entries + last.entries).map { it.source }.toSet().size)
        }
        capture(single.copy(guardLearn = 0), {}) { root, id ->
            assertNull(SessionReview(root, id).guardPage(0))
        }
    }
}
