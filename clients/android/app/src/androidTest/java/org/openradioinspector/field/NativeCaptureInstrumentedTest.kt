package org.openradioinspector.field

import android.os.ParcelFileDescriptor
import android.system.Os
import android.system.OsConstants
import android.system.StructTimeval
import androidx.test.ext.junit.runners.AndroidJUnit4
import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

@RunWith(AndroidJUnit4::class)
class NativeCaptureInstrumentedTest {
    @Test(timeout = 20_000)
    fun packagedNativeAdapterDecodesFixtureAcrossAndroidSocket() {
        val (client, peer) = ParcelFileDescriptor.createSocketPair()
        client.use {
            peer.use {
                val handle = NativeCapture.open(client.fd, """{"kind":"rf_explorer_sweep"}""")
                try {
                    val header = "RF Explorer 01.34 27-Apr-22 01.04.05\r\n" +
                        "#C2-M:003,005,01.34\r\n" +
                        "#C2-F:0100000,0010000,0000,-118,0112,1,000,0015000,2700000,0600000,00015,0000,004\r\n\$Sp"
                    val frame = header.toByteArray() + ByteArray(112) { 149.toByte() } + "\r\n".toByteArray()
                    // The adapter drains stale input before C0. Reply only to this session's query.
                    val reply = FutureTask<Unit> {
                        val fd = peer.fileDescriptor
                        Os.setsockoptTimeval(fd, OsConstants.SOL_SOCKET, OsConstants.SO_RCVTIMEO, StructTimeval.fromMillis(3000))
                        val query = ByteArray(4)
                        var offset = 0
                        while (offset < query.size) {
                            val count = Os.read(fd, query, offset, query.size - offset)
                            check(count > 0) { "EOF before RF Explorer C0" }
                            offset += count
                        }
                        assertArrayEquals("#\u0004C0".toByteArray(Charsets.US_ASCII), query)
                        offset = 0
                        while (offset < frame.size) {
                            val count = Os.write(fd, frame, offset, frame.size - offset)
                            check(count > 0)
                            offset += count
                        }
                    }
                    thread(name = "rf-explorer-fixture") { reply.run() }
                    val raw = try {
                        NativeCapture.next(handle)
                    } finally {
                        // Propagate peer assertions even if the native read timed out.
                        reply.get(5, TimeUnit.SECONDS)
                    }
                    val sweep = JSONObject(requireNotNull(raw))
                    val frequencies = sweep.getJSONArray("frequencies_hz")
                    assertEquals(112, frequencies.length())
                    assertEquals(100_000_000L, frequencies.getLong(0))
                    assertEquals(101_110_000L, frequencies.getLong(111))
                    assertEquals(-74.5, sweep.getJSONArray("levels").getDouble(111), 0.0)
                } finally {
                    NativeCapture.close(handle)
                }
            }
        }
    }

    @Test(timeout = 20_000)
    fun packagedZs407AdapterVerifiesIdentityAndReturnsOneWindow() {
        val config = FieldConfig(
            deviceId = 1, profile = "tinysa", kind = "tinysa_zs407_rx",
            startHz = 100_000_000, stopHz = 101_000_000, stepHz = 10_000,
            points = 3, rbwHz = 30_000,
        )
        val info = "tinySA ULTRA+ ZS407"
        val firmware = "tinySA4_v1.4-347-gb87432b\r\nHW Version:V0.5.4 max2871"
        val (client, peer) = ParcelFileDescriptor.createSocketPair()
        val raw = client.use {
            peer.use {
                val fd = peer.fileDescriptor
                val timeout = StructTimeval.fromMillis(3000)
                Os.setsockoptTimeval(fd, OsConstants.SOL_SOCKET, OsConstants.SO_RCVTIMEO, timeout)
                Os.setsockoptTimeval(fd, OsConstants.SOL_SOCKET, OsConstants.SO_SNDTIMEO, timeout)
                fun exchange(command: String, body: String = "") {
                    val expected = "$command\r".toByteArray(Charsets.US_ASCII)
                    val received = ByteArray(expected.size)
                    var offset = 0
                    while (offset < received.size) {
                        val count = Os.read(fd, received, offset, received.size - offset)
                        check(count > 0) { "EOF before $command" }
                        offset += count
                    }
                    assertArrayEquals(expected, received)
                    val reply = "$command\r\n${body}ch> ".toByteArray(Charsets.US_ASCII)
                    offset = 0
                    while (offset < reply.size) {
                        val count = Os.write(fd, reply, offset, reply.size - offset)
                        check(count > 0)
                        offset += count
                    }
                }

                val handle = NativeCapture.open(client.fd, config.nativePlan().toString())
                val capture = FutureTask<String> {
                    try {
                        requireNotNull(NativeCapture.next(handle))
                    } finally {
                        NativeCapture.close(handle)
                    }
                }
                val worker = thread(name = "zs407-native-capture") { capture.run() }
                try {
                    exchange("info", "$info\r\n")
                    exchange("version", "$firmware\r\n")
                    exchange("deviceid", "synthetic\r\n")
                    exchange("output off")
                    exchange("mode input")
                    exchange("lna off")
                    exchange("attenuate auto")
                    exchange("rbw 30")
                    exchange("calc off")
                    exchange("scan 100M 101M 3 3", "100000000 -90 0\r\n100500000 -42.5 0\r\n101000000 -80 0\r\n")
                    capture.get(5, TimeUnit.SECONDS)
                } finally {
                    // On a fixture failure unblock next() before waiting for the worker that owns close().
                    if (!capture.isDone) runCatching { Os.shutdown(fd, OsConstants.SHUT_RDWR) }
                    worker.join(3000)
                    check(!worker.isAlive) { "ZS407 capture worker failed to stop" }
                }
            }
        }
        val sweep = JSONObject(raw)
        val settings = sweep.getJSONObject("settings")
        assertEquals("tinysa-ultra-plus-zs407-receive-v1", settings.getString("receive_profile"))
        val identity = settings.getJSONObject("device_identity")
        assertEquals(info, identity.getString("info"))
        assertEquals(firmware.replace("\r\n", "\n"), identity.getString("firmware"))
        assertEquals("synthetic", identity.getString("deviceid"))
        assertEquals(30_000, settings.getInt("rbw_requested_hz"))
        assertEquals("dBm", sweep.getString("level_unit"))
        val frequencies = sweep.getJSONArray("frequencies_hz")
        val levels = sweep.getJSONArray("levels")
        assertEquals(
            listOf(100_000_000L, 100_500_000L, 101_000_000L),
            List(frequencies.length()) { frequencies.getLong(it) },
        )
        assertEquals(listOf(-90.0, -42.5, -80.0), List(levels.length()) { levels.getDouble(it) })
    }
}
