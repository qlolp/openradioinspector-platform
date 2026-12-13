package org.openradioinspector.field

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class UsbProfilesTest {
    @Test fun bothTinySaTransportsOfferExplicitModelSelection() {
        // Galaxy S22 Ultra reported tinySA4 as a composite CDC ACM and mass storage device.
        for ((vendor, product) in listOf(0x0483 to 0x5740, 6017 to 2628)) {
            val profiles = usbProfiles(vendor, product)
            assertEquals(listOf("tinysa"), profiles)
            assertEquals(listOf("tinysa_rx", "tinysa_zs407_rx"), kindsFor(profiles.single()))
        }
    }

    @Test fun exactPairsOnlyAndCp210xRemainsIndependent() {
        assertEquals(listOf("rfexplorer", "ardv1"), usbProfiles(0x10c4, 0xea60))
        assertTrue(usbProfiles(0x1781, 0x5740).isEmpty())
        assertTrue(usbProfiles(0x0483, 0x0a44).isEmpty())
        assertTrue(usbProfiles(0x1781, 0x0a45).isEmpty())
    }
}
