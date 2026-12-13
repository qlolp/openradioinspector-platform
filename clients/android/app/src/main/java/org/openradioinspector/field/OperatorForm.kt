package org.openradioinspector.field

import java.math.BigDecimal
import java.util.Locale

internal val scanLabels = mapOf(
    "tinysa_rx" to "Ultra ZS405",
    "tinysa_zs407_rx" to "ULTRA+ ZS407",
    "rf_explorer_sweep" to "Спектр",
    "rf_explorer_survey" to "Обзор диапазона",
    "ardv1_single" to "Одна частота",
    "ardv1_list" to "Список частот",
    "ardv1_range" to "Диапазон с шагом",
)

internal fun kindsFor(profile: String) = when (profile) {
    // USB IDs identify the transport, not the exact model. Keep ZS405 first.
    "tinysa" -> listOf("tinysa_rx", "tinysa_zs407_rx")
    "rfexplorer" -> listOf("rf_explorer_sweep", "rf_explorer_survey")
    "ardv1" -> listOf("ardv1_single", "ardv1_list", "ardv1_range")
    else -> emptyList()
}

internal fun profileName(profile: String) = when (profile) {
    "tinysa" -> "tinySA"
    "rfexplorer" -> "RF Explorer"
    "ardv1" -> "AR-DV1"
    else -> profile
}

// The same USB bridge is used by multiple instruments. Never infer a profile from list order.
internal fun FieldDevice.choiceLabel() = profiles.joinToString(" / ", transform = ::profileName) + " · " + label

// Decimal input is converted directly to integer Hz, including a Russian decimal comma.
internal fun parseMHz(text: String): Long? {
    val normalized = text.trim().replace(',', '.')
    if (normalized.length > 20 || !Regex("""\d+(\.\d+)?""").matches(normalized)) return null
    return try {
        BigDecimal(normalized).movePointRight(6).longValueExact().takeIf { it > 0 }
    } catch (_: ArithmeticException) {
        null
    }
}

internal fun showMHz(hz: Long): String = BigDecimal.valueOf(hz, 6).stripTrailingZeros()
    .toPlainString().replace('.', ',')

/** Inclusive 10 kHz grid. The final 112-point window may overlap the previous window. */
internal fun rfSurveyWindows(startMHz: String, stopMHz: String): Long? {
    val start = parseMHz(startMHz) ?: return null
    val stop = parseMHz(stopMHz) ?: return null
    if (start !in 15_000_000L..2_700_000_000L || stop !in 15_000_000L..2_700_000_000L) return null
    val span = stop - start
    if (start % 1_000 != 0L || span < 1_110_000 || span % 10_000 != 0L) return null
    return (span / 10_000 + 1 + 111) / 112
}

internal fun level(value: Double) = String.format(Locale.forLanguageTag("ru"), "%.1f", value)

internal const val ZS407_SURVEY = "tinysa_zs407_survey"
internal const val ZS407_LOW_LIMIT = 800_000_000L
internal val surveySteps = listOf(30_000L, 100_000L, 1_000_000L)

internal data class SurveySize(val points: Int) {
    val windows: Int get() = (points + 289) / 290
}

internal fun surveySize(startHz: Long, stopHz: Long, stepHz: Long): SurveySize {
    require(startHz >= 100_000 && stopHz <= 6_000_000_000L && stopHz > startHz) {
        "Укажите возрастающие границы в пределах 0,1–6000 МГц"
    }
    require(stepHz in surveySteps) { "Выберите шаг 30, 100 или 1000 кГц" }
    val span = stopHz - startHz
    require(span % stepHz == 0L) { "Ширина диапазона должна делиться на шаг без остатка" }
    val points = span / stepHz + 1
    require(points in 2L..200_000L) { "За проход допустимо от 2 до 200 000 точек" }
    return SurveySize(points.toInt())
}

// Keep the survey bounds separate so that returning to a single window restores the original settings.
// Consent to changing the instrument's Ultra mode is deliberately not stored in this saved state.
internal data class GuardForm(
    val survey: Boolean = false,
    val learn: String = "12",
    val marginDb: String = "15",
    val start: String = "88",
    val end: String = "108",
    val stepHz: Long = 100_000L,
) : java.io.Serializable {
    val requiresUltra: Boolean get() = survey && (parseMHz(end) ?: 0) > ZS407_LOW_LIMIT

    fun alignedEnd(): String? {
        val first = parseMHz(start) ?: return null
        val last = parseMHz(end) ?: return null
        if (first < 100_000 || last > 6_000_000_000L || first >= last || stepHz !in surveySteps) return null
        val aligned = last - (last - first) % stepHz
        return if (aligned > first && aligned < last) showMHz(aligned) else null
    }

    fun size(): SurveySize = surveySize(parseMHz(start) ?: 0L, parseMHz(end) ?: 0L, stepHz)
}

internal data class ScanForm(
    val deviceId: Int?, val profile: String, val kind: String,
    val start: String, val end: String, val step: String, val list: String,
    val points: String, val rbw: String, val settle: String, val mode: String,
    val continuous: Boolean, val gps: Boolean, val followWindow: Boolean = true,
    val guard: GuardForm? = null, val ultraApproved: Boolean = false,
) {
    fun config(): FieldConfig {
        require(deviceId != null && kind in kindsFor(profile)) { "Выберите USB-прибор и профиль" }
        require(!ultraApproved || guard?.requiresUltra == true) { "Проверьте выбор режима Ultra" }
        if (guard != null) {
            require(kind == "tinysa_zs407_rx") { "Для охраны выберите ULTRA+ ZS407" }
            val learn = requireNotNull(guard.learn.toIntOrNull()?.takeIf { it in 4..30 }) {
                "Для обучения задайте от 4 до 30 проходов"
            }
            val margin = requireNotNull(guard.marginDb.toIntOrNull()?.takeIf { it in 3..30 }) {
                "Задайте превышение от 3 до 30 дБ"
            }
            val input = if (guard.survey) {
                val size = guard.size()
                FieldConfig(deviceId, profile, requireNotNull(parseMHz(guard.start)), requireNotNull(parseMHz(guard.end)),
                    guard.stepHz, gps = gps, points = size.points, kind = ZS407_SURVEY,
                    rbwHz = 30_000, ultra = ultraApproved)
            } else plainConfig(deviceId)
            return input.copy(continuous = true, guardLearn = learn, guardMarginDb = margin)
                .also { it.checkedBaud() }
        }
        return plainConfig(deviceId)
    }

    private fun plainConfig(deviceId: Int): FieldConfig {
        if (kind == "rf_explorer_sweep" && followWindow) {
            // The native RF Explorer adapter reads both endpoints from the active board.
            return FieldConfig(deviceId, profile, 0, 0, 10_000, gps = gps, kind = kind, continuous = continuous)
        }
        val listScan = kind == "ardv1_list"
        val single = kind == "ardv1_single"
        val frequencies = if (listScan) {
            val tokens = list.trim().split(Regex("""[;\s]+"""))
            tokens.map { requireNotNull(parseMHz(it)) { "Проверьте список частот в МГц" } }
        } else emptyList()
        val first = frequencies.firstOrNull() ?: requireNotNull(parseMHz(start)) { "Укажите частоту в МГц" }
        val last = when {
            listScan -> frequencies.last()
            single -> first
            else -> requireNotNull(parseMHz(end)?.takeIf { it > first }) { "Конец диапазона должен превышать начало" }
        }
        val spacing = if (kind == "ardv1_range") {
            requireNotNull(step.toLongOrNull()?.takeIf { it > 0 }) { "Укажите положительный шаг в Гц" }
        } else 10000L
        val count = if (profile == "tinysa") {
            require(first >= 100_000L && last <= 800_000_000L) { "Укажите диапазон в пределах 0,1–800 МГц" }
            requireNotNull(points.toIntOrNull()?.takeIf { it in 2..290 }) { "Допустимо от 2 до 290 точек спектра" }
        } else 101
        val bandwidth = if (profile == "tinysa") {
            requireNotNull(rbw.toIntOrNull()?.takeIf { it == 10_000 || it == 30_000 }) {
                "Выберите полосу разрешения 10 или 30 кГц"
            }
        } else 10000
        val settling = if (profile == "ardv1") {
            requireNotNull(settle.toIntOrNull()?.takeIf { it in 0..1000 }) { "Время установления — от 0 до 1000 мс" }
        } else 200
        return FieldConfig(deviceId = deviceId, profile = profile, startHz = first, stopHz = last,
            stepHz = spacing, gps = gps, points = count, kind = kind, frequenciesHz = frequencies,
            mode = if (kind == "ardv1_range") "FM" else mode, settleMs = settling, rbwHz = bandwidth, continuous = continuous)
    }
}

// The Compose click handler captures the frame used to draw the graph. New samples can
// already be committed by the time the operator taps, or the executor writes the note.
internal fun FieldState.submitDisplayedNote(text: String, enqueue: (String, String, String?, String?) -> Boolean): Boolean {
    val origin = sessionId ?: return false
    if (!running || text.isBlank() || text.length > 4096) return false
    return enqueue(text.trim(), origin, measurementKind, measurementId)
}
