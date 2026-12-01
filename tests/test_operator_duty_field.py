"""Physical-study runner rejects replay and keeps independent exposure ledgers."""

import unittest

from tools.operator_duty_field import analyze_archive, duty_session, qualified, require_live


NATIVE_TINY = {
    "adapter": "tinysa-serial", "simulated": False,
    "receive_profile": "tinysa-ultra-zs405-receive-v1",
    "settings_source": "command_acknowledged", "settings_readback": False,
    "generator_output": "off", "generator_output_source": "command_acknowledged",
    "generator_output_readback": False, "rbw_applied_state": "unknown",
    "device_identity": {"info": "tinySA Ultra", "firmware": "tinySA4_v1.4-192-gc46083a"},
    "measurement_qualification": {"status": "supported"},
}


class OperatorDutyFieldTests(unittest.TestCase):
    def test_accepts_native_tiny_receive_projection_and_rejects_unverified_off(self):
        row = {"level_unit": "dBm", "frequencies_hz": [100_010_000], "settings": NATIVE_TINY}
        self.assertTrue(qualified("tiny", "sweep", row, 100_010_000))
        for change in ({"generator_output_source": "unknown"}, {"generator_output": "on"},
                       {"generator_output_readback": True}, {"simulated": 0}, {"device_mode": "output"}):
            with self.subTest(change=change):
                item = {**row, "settings": {**NATIVE_TINY, **change}}
                self.assertFalse(qualified("tiny", "sweep", item, 100_010_000))

    def test_overlap_and_split_keep_only_native_independent_receive_profiles(self):
        ports = {"tiny": "/dev/cu.tiny", "rf": "/dev/cu.rf", "ar": "/dev/cu.ar"}
        overlap, split = [duty_session("fixture", plan, ports)
                          for plan in ("crosscheck", "coverage_split")]
        self.assertEqual(overlap["metadata"], {"receive_only": True, "duty_plan": "crosscheck"})
        self.assertEqual([item["port"] for item in overlap["streams"]], list(ports.values()))
        tiny, rf, ar = [item["settings"] for item in split["streams"]]
        self.assertLess(tiny["stop_hz"], rf["start_hz"])
        self.assertEqual(overlap["streams"][1]["settings"]["detector"], "normal")
        self.assertEqual(rf["detector"], "normal")
        self.assertEqual(ar["adapter"], "ardv1-serial")
        self.assertTrue(ar["monitoring_rx_readback"])
        self.assertTrue(all(not {"generator", "replay", "simulated"} & item.keys()
                            for item in (tiny, rf, ar)))
        with self.assertRaisesRegex(ValueError, "distinct"):
            duty_session("fixture", "crosscheck", {role: "COM1" for role in ports})

    def test_requires_live_native_core_before_any_writes(self):
        flags = dict(duty_evidence=True, explicit_serial_adapters=True, serial_port_candidates=True,
                     session_archive_export_ndjson=True, rf_explorer_normal_selection=True)
        live = {"features": flags, "candidate": {"mode": "live", "native_connector_enabled": True}}
        require_live(live)
        flags["rf_explorer_normal_selection"] = False
        with self.assertRaisesRegex(ValueError, "rf_explorer_normal_selection"):
            require_live(live)
        live["candidate"]["mode"] = "replay"
        with self.assertRaisesRegex(ValueError, "live"):
            require_live(live)

    def test_archive_counts_false_provenance_duplicates_and_coverage(self):
        session = duty_session("fixture", "crosscheck", {"tiny": "COM1", "rf": "COM2", "ar": "COM3"})
        tiny_id = session["streams"][0]["id"]

        def record(identifier, start, end, simulated=False):
            return {"kind": "sweep", "measurement": {
                "id": identifier, "session_id": "fixture", "stream_id": tiny_id, "level_unit": "dBm",
                "interval": {"started_at": f"2026-11-23T12:00:{start:02d}Z",
                             "ended_at": f"2026-11-23T12:00:{end:02d}Z"},
                "frequencies_hz": [100_000_000, 100_010_000, 100_020_000],
                "settings": {**NATIVE_TINY, "simulated": simulated},
            }}
        result = analyze_archive(iter([record("a", 0, 2), record("b", 1, 3), record("b", 1, 3),
                                       record("c", 3, 5, True), record("d", 17, 19)]),
                                 session, "2026-11-23T12:00:00Z", "2026-11-23T12:00:20Z", 10)
        tiny = result["sources"]["tiny"]
        self.assertEqual((tiny["records"], tiny["duplicates"], tiny["unqualified"]), (5, 1, 1))
        self.assertEqual(tiny["covered_seconds"], 5)
        self.assertEqual(tiny["long_gap_count"], 1)
        self.assertEqual(tiny["max_gap_seconds"], 14)
        self.assertEqual(tiny["watch_hz"], 100_010_000)
        self.assertEqual(result["study_coverage_seconds"], 5)
