package org.openradioinspector.field

import android.content.ContentValues
import android.database.sqlite.SQLiteDatabase
import org.json.JSONObject

data class GuardHit(
    val kind: String, val hz: Long, val low: Long, val high: Long,
    val dbm: Double, val reference: Double, val threshold: Double,
    val utc: String, val source: String,
) {
    val title: String get() = when (kind) {
        "new" -> "Новое превышение"
        "persistent" -> "Устойчивое превышение"
        "gone" -> "Сигнал пропал"
        "returned" -> "Сигнал вернулся"
        "ended" -> "Превышение закончилось"
        else -> "Изменение"
    }

    companion object {
        fun read(json: JSONObject, utc: String, id: String) = GuardHit(
            json.getString("kind"), json.getLong("hz"), json.getLong("start_hz"),
            json.getLong("stop_hz"), json.getDouble("level_dbm"),
            json.getDouble("reference_dbm"), json.getDouble("threshold_dbm"), utc, id,
        )
    }
}

data class GuardFrame(
    val completed: Long, val target: Int, val margin: Int,
    val thresholds: List<Double>, val hits: List<GuardHit>, val count: Long,
) {
    val armed get() = completed >= target
}

internal data class GuardPage(val total: Long, val entries: List<GuardHit>, val older: Boolean)

/** Per-capture SQLite, used only by the ordered archive writer.
 * Store the compact detector state once per window. Raw spectra stay in sweeps.
 */
internal object GuardStore {
    fun create(db: SQLiteDatabase) {
        db.execSQL("CREATE TABLE guard_windows(tile INTEGER PRIMARY KEY, pass INTEGER NOT NULL, state TEXT NOT NULL)")
        db.execSQL("CREATE TABLE guard_events(seq INTEGER PRIMARY KEY, sweep_id TEXT NOT NULL, utc TEXT NOT NULL, event TEXT NOT NULL)")
    }

    fun record(
        db: SQLiteDatabase, config: FieldConfig, source: JSONObject, frequencies: List<Long>,
        window: Long, total: Long, pass: Long, id: String, utc: String,
    ): GuardFrame {
        check(db.inTransaction())
        val settings = source.getJSONObject("settings")
        val survey = config.kind == ZS407_SURVEY
        val size = if (survey) surveySize(config.startHz, config.stopHz, config.stepHz) else null
        require(window in 1..total && total == (size?.windows ?: 1).toLong() && pass > 0)
        val expected = Math.addExact(Math.multiplyExact(pass - 1, total), window)
        require(settings.getString("receive_profile") == "tinysa-ultra-plus-zs407-receive-v1" &&
            settings.getLong("sequence") == expected && settings.getInt("rbw_requested_hz") == config.rbwHz &&
            !settings.getBoolean("simulated") && source.getString("level_unit") == "dBm") {
            "Охрана прервана. Изменился профиль или порядок измерений"
        }
        // Independent checks at the persistence boundary prevent a relabelled or repeated
        // window from being treated as a missing signal in some other part of the spectrum.
        if (size != null) {
            val base = size.points / total
            val extra = size.points % total
            val first = (window - 1) * base + minOf(extra, window - 1)
            require(frequencies.size.toLong() == base + (if (window <= extra) 1L else 0L) &&
                frequencies.indices.all { frequencies[it] == config.startHz + (first + it) * config.stepHz }) {
                "Окно охраны не совпало с частотной сеткой"
            }
        } else {
            require(frequencies.size == config.points && frequencies.first() == config.startHz &&
                frequencies.last() == config.stopHz) { "Изменились границы окна охраны" }
        }
        val last = db.rawQuery("SELECT ifnull(max(seq),0) FROM sweeps", null).use {
            it.moveToFirst()
            it.getLong(0)
        }
        require(last + 1 == expected) { "Пропущен проход охраны" }
        val previous = db.rawQuery("SELECT pass,state FROM guard_windows WHERE tile=?",
            arrayOf(window.toString())).use {
            if (it.moveToFirst()) {
                check(it.getLong(0) == pass - 1)
                it.getString(1)
            } else {
                check(pass == 1L)
                ""
            }
        }
        val result = JSONObject(NativeCapture.guardStep(previous, source.toString(),
            config.guardLearn, config.guardMarginDb))
        val completed = if (window == total) pass else pass - 1
        val armed = completed >= config.guardLearn
        check(result.getLong("learned") == minOf(pass, config.guardLearn.toLong()))
        val events = result.getJSONArray("events")
        check(events.length() == 0 || (armed && pass > config.guardLearn))
        val thresholds = result.getJSONArray("thresholds_dbm")
        check(!armed || thresholds.length() == frequencies.size)
        val frame = ContentValues().apply {
            put("tile", window)
            put("pass", pass)
            put("state", result.getJSONObject("state").toString())
        }
        db.replaceOrThrow("guard_windows", null, frame)
        val hits = List(events.length()) { index ->
            val event = events.getJSONObject(index)
            db.insertOrThrow("guard_events", null, ContentValues().apply {
                put("sweep_id", id)
                put("utc", utc)
                put("event", event.toString())
            })
            GuardHit.read(event, utc, id)
        }
        val count = db.rawQuery("SELECT ifnull(max(seq),0) FROM guard_events", null).use {
            it.moveToFirst()
            it.getLong(0)
        }
        // V1 preserves opaque settings. Include derived events only on the source sweep,
        // never as operator notes or missing-data markers.
        settings.put("field_guard", JSONObject().put("version", 1).put("completed", completed)
            .put("armed", armed).put("events", events))
        return GuardFrame(completed, config.guardLearn, config.guardMarginDb,
            if (armed) List(thresholds.length()) { thresholds.getDouble(it) } else emptyList(), hits, count)
    }

    fun page(db: SQLiteDatabase, page: Int): GuardPage? {
        val present = db.rawQuery(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='guard_events'", null
        ).use { it.moveToFirst() }
        if (!present) return null
        val count = db.rawQuery("SELECT ifnull(max(seq),0) FROM guard_events", null).use {
            it.moveToFirst()
            it.getLong(0)
        }
        val start = count - page * 20L
        val hits = db.rawQuery("SELECT event, utc, sweep_id FROM guard_events WHERE seq<=? ORDER BY seq DESC LIMIT 20",
            arrayOf(start.toString())).use {
            buildList {
                while (it.moveToNext()) add(GuardHit.read(JSONObject(it.getString(0)), it.getString(1), it.getString(2)))
            }
        }
        return GuardPage(count, hits, start > hits.size)
    }
}
