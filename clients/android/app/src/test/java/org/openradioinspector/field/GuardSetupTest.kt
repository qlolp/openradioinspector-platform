package org.openradioinspector.field

import org.junit.Assert.*
import org.junit.Test

class GuardSetupTest {
    private val form = ScanForm(7, "tinysa", "tinysa_zs407_rx", "100", "102", "10000", "",
        "101", "10000", "200", "FM", false, false)
    private val full = GuardForm(survey = true, start = "0,1", end = "6000")

    @Test fun guardIsOptInAndSingleWindowKeepsTheSerialPlan() {
        val ordinary = form.config()
        assertFalse(ordinary.continuous)
        assertEquals(0, ordinary.guardLearn)
        assertFalse(ordinary.ultra)
        val config = form.copy(guard = GuardForm()).config()
        assertEquals(ordinary.copy(continuous = true, guardLearn = 12, guardMarginDb = 15), config)
        assertEquals("tinysa_zs407_rx", config.nativePlan().getString("kind"))
        val plan = config.nativePlan()
        assertEquals(5, plan.length())
        for (key in listOf("kind", "start_hz", "stop_hz", "rbw_hz", "points")) {
            assertEquals(ordinary.nativePlan().get(key), plan.get(key))
        }
        assertFalse(ZS407_SURVEY in kindsFor("tinysa"))
    }

    @Test fun fullSurveyUsesLongHzAndKeepsDetectorOptionsOutOfTheUsbPlan() {
        val config = form.copy(guard = full, ultraApproved = true, gps = true).config()
        assertTrue(config.continuous && config.gps && config.ultra)
        assertEquals(9600, config.checkedBaud())
        assertEquals(60_000, config.points)
        assertEquals(207, full.size().windows)
        val plan = config.nativePlan()
        assertEquals(6, plan.length())
        assertEquals("tinysa_zs407_survey", plan.getString("kind"))
        assertEquals(100_000L, plan.getLong("start_hz"))
        assertEquals(6_000_000_000L, plan.getLong("stop_hz"))
        assertEquals(100_000L, plan.getLong("step_hz"))
        assertEquals(30_000, plan.getInt("rbw_hz"))
        assertTrue(plan.getBoolean("ultra"))
    }

    @Test fun presetsCoverOnlyTheirRequestedBoundsAndRequireUltraOnlyAbove800MHz() {
        for ((from, to, points) in listOf(Triple("0,1", "800", 8000), Triple("88", "108", 201),
            Triple("2400", "2500", 1001), Triple("5725", "5875", 1501))) {
            val band = full.copy(start = from, end = to)
            val wide = requireNotNull(parseMHz(to)) > 800_000_000L
            assertEquals(wide, band.requiresUltra)
            val config = form.copy(guard = band, ultraApproved = wide).config()
            assertEquals(points, config.points)
            assertEquals(parseMHz(from), config.startHz)
            assertEquals(parseMHz(to), config.stopHz)
            assertEquals(wide, config.nativePlan().getBoolean("ultra"))
            assertThrows(IllegalArgumentException::class.java) {
                form.copy(guard = band, ultraApproved = !wide).config()
            }
        }
    }

    @Test fun onlyAnExplicitlyAlignedEndCanChangeTheRequestedBand() {
        val band = full.copy(stepHz = 30_000)
        assertEquals("5999,98", band.alignedEnd())
        assertThrows(IllegalArgumentException::class.java) { band.size() }
        val aligned = band.copy(end = requireNotNull(band.alignedEnd()))
        assertEquals(199_997, aligned.size().points)
        assertEquals(690, aligned.size().windows)
        assertNull(aligned.alignedEnd())
        assertNull(full.copy(start = "88", end = "88,001").alignedEnd())
        assertEquals(1, surveySize(100_000, 29_000_000, 100_000).windows)
        assertEquals(2, surveySize(100_000, 29_100_000, 100_000).windows)
        assertEquals(2, surveySize(100_000, 1_100_000, 1_000_000).points)
    }

    @Test fun invalidGeometryAndIncompatibleModesCannotReachTheUsbDriver() {
        for (invalid in listOf(full.copy(start = "0,001"), full.copy(end = "6000,1"),
            full.copy(start = "6000"), full.copy(start = "6001"), full.copy(end = "1e3"),
            full.copy(start = "0,1000001"), full.copy(stepHz = 0), full.copy(stepHz = 10_000),
            full.copy(stepHz = 1_000_000))) {
            assertThrows(IllegalArgumentException::class.java) {
                form.copy(guard = invalid, ultraApproved = invalid.requiresUltra).config()
            }
        }
        val config = form.copy(guard = full, ultraApproved = true).config()
        for (bad in listOf(config.copy(ultra = false), config.copy(rbwHz = 10_000),
            config.copy(continuous = false), config.copy(guardLearn = 0), config.copy(guardMarginDb = 31),
            config.copy(stopHz = 6_000_100_000), config.copy(kind = "tinysa_rx"),
            config.copy(profile = "rfexplorer"), form.config().copy(ultra = true))) {
            assertThrows(IllegalArgumentException::class.java) { bad.checkedBaud() }
        }
        assertThrows(IllegalArgumentException::class.java) { form.copy(kind = "tinysa_rx", guard = GuardForm()).config() }
        assertThrows(IllegalArgumentException::class.java) { form.copy(guard = full).config() }
    }

    @Test fun trainingCountAndMarginAreBounded() {
        for (invalid in listOf(GuardForm(learn = "0"), GuardForm(learn = "3"), GuardForm(learn = "31"),
            GuardForm(learn = ""), GuardForm(marginDb = "2"), GuardForm(marginDb = "31"),
            GuardForm(marginDb = "5,5"))) {
            assertThrows(IllegalArgumentException::class.java) { form.copy(guard = invalid).config() }
        }
        for ((n, db) in listOf(4 to 3, 30 to 30)) {
            val config = form.copy(guard = GuardForm(learn = n.toString(), marginDb = db.toString())).config()
            assertEquals(n, config.guardLearn)
            assertEquals(db, config.guardMarginDb)
        }
    }
}
