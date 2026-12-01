"""Physical-study runner rejects replay and keeps independent exposure ledgers."""

import unittest

from tools.operator_duty_field import (
    MIN_SHIFT_SECONDS, analyze_archive, duty_session, qualified, require_live, shift_status,
)


NATIVE_TINY = {
    "adapter": "tinysa-serial", "simulated": False,
    "receive_profile": "tinysa-ultra-zs405-receive-v1",
    "settings_source": "command_acknowledged", "settings_readback": False,
    "generator_output": "off", "generator_output_source": "command_acknowledged",
    "generator_output_readback": False, "rbw_applied_state": "unknown",
    "device_identity": {"info": "tinySA Ultra", "firmware": "tinySA4_v1.4-192-gc46083a"},
    "measurement_qualification": {"status": "supported"},
}


NATIVE_RF = {
    "adapter": "rf-explorer-3g-serial", "receive_profile": "rf-explorer-3g-combo-standard-1.34",
    "device_identity": {"main_model": 3, "expansion_model": 5, "firmware": "01.34"},
    "device_mode": "spectrum_analyzer", "active_board": "expansion", "active_input": "right",
    "board_min_hz": 15_000_000, "board_max_hz": 2_700_000_000, "board_max_span_hz": 600_000_000,
    "start_hz": 101_120_000, "stop_hz": 102_230_000, "step_hz": 10_000, "points": 112,
    "rbw_hz": 15_000, "amplitude_top_dbm": -20, "amplitude_bottom_dbm": -120,
    "offset_db": 0, "level_encoding": "dBm = offset_db - u8 / 2",
    "detector": "normal", "detector_code": 0, "artifact_kind": "raw_spectrum",
    "settings_source": "device_readback", "settings_readback": True,
    "timing_source": "host_frame_read", "simulated": False,
}
NATIVE_AR = {
    "adapter": "ardv1-serial", "receiver_profile": "ardv1-monitor-v1", "receiver_firmware": "2504A",
    "frequency_source": "receiver_RX", "mode_source": "receiver_RX", "frequency_readback": True,
    "simulated": False, "requested_frequency_hz": 100_010_000, "observed_frequency_hz": 100_010_000,
    "requested_mode": "FM", "observed_mode": "FM",
    "raw_receiver_status": "RX VFA RF0100.01000 ST010.00 MD0F0 LM371",
    "raw_mode_status": "MD0F0", "raw_squelch_status": 1,
}


def original(role, **changes):
    row = {"id": role + "-original", "stream_id": "fixture-" + role, "session_id": "fixture",
           "interval": {"started_at": "2026-11-23T12:00:00Z", "ended_at": "2026-11-23T12:00:02Z"}}
    if role == "ar":
        row.update(level_unit="s_meter_count", frequency_hz=100_010_000, mode="FM", level=37,
                   squelch_open=True, metadata=NATIVE_AR)
    elif role == "rf":
        row.update(level_unit="dBm", frequencies_hz=list(range(101_120_000, 102_230_001, 10_000)),
                   levels=[-87.5] * 112, settings=NATIVE_RF)
    else:
        row.update(level_unit="dBm", frequencies_hz=[100_000_000, 100_010_000, 100_020_000],
                   levels=[-88.0, -80.0, -89.0], settings=NATIVE_TINY)
    return {**row, **changes}


class OperatorDutyFieldTests(unittest.TestCase):
    def test_ar_requires_original_rx_frame_to_match_finite_count_frequency_mode_and_squelch(self):
        row = original("ar")
        self.assertTrue(qualified("ar", "observation", row, 100_010_000))
        invalid = [
            original("ar", level=None), original("ar", level=float("nan")), original("ar", level=37.5),
            original("ar", id=" "), original("ar", session_id=1), original("ar", stream_id=""),
            original("ar", squelch_open=False),
        ]
        for patch in ({"raw_receiver_status": "LM371"},
                      {"raw_receiver_status": "RX VFA RF0100.00000 ST010.00 MD0F0 LM371"},
                      {"raw_receiver_status": "RX VFA RF0100.01000 ST010.00 MD0F0 LM991"},
                      {"raw_mode_status": "MD0F1"}, {"raw_squelch_status": 2},
                      {"raw_receiver_status": None}, {"receiver_firmware": ""}):
            invalid.append(original("ar", metadata={**NATIVE_AR, **patch}))
        for row in invalid:
            with self.subTest(row=row):
                self.assertFalse(qualified("ar", "observation", row, 100_010_000))

    def test_rf_checks_the_original_112_point_grid_calibration_and_device_readback(self):
        row = original("rf")
        self.assertTrue(qualified("rf", "sweep", row, 101_130_000))
        invalid = [
            original("rf", id=" "), original("rf", levels=[-87.5] * 111),
            original("rf", levels=[-87.3] * 112), original("rf", levels=[float("inf")] * 112),
            original("rf", levels=[-128.0] * 112),
            original("rf", frequencies_hz=row["frequencies_hz"][:-1] + [102_230_001]),
        ]
        for patch in ({"board_min_hz": 110_000_000}, {"active_input": "left"}, {"detector_code": 4},
                      {"settings_source": "command_acknowledged"}, {"rbw_hz": 2_000},
                      {"device_identity": {"main_model": 3, "expansion_model": 5, "firmware": "01.35"}}):
            invalid.append(original("rf", settings={**NATIVE_RF, **patch}))
        for row in invalid:
            with self.subTest(changed_id=row["id"], settings=row["settings"], count=len(row["levels"])):
                self.assertFalse(qualified("rf", "sweep", row, 101_130_000))

    def test_bad_originals_never_count_as_coverage_or_pass_an_eight_hour_shift(self):
        session = duty_session("fixture", "coverage_split", {"tiny": "COM1", "rf": "COM2", "ar": "COM3"})
        start, end = "2026-11-23T12:00:00Z", "2026-11-23T20:00:00Z"
        duration = {"started_at": start, "ended_at": end}

        def collect(rf, ar):
            return analyze_archive(iter([
                {"kind": "sweep", "measurement": original("tiny", interval=duration)},
                {"kind": "sweep", "measurement": {**rf, "interval": duration}},
                {"kind": "observation", "measurement": {**ar, "interval": duration}},
            ]), session, start, end, 10)

        report = {"requested_seconds": MIN_SHIFT_SECONDS, "observed_seconds": MIN_SHIFT_SECONDS,
                  "failures": [], "coverage": collect(original("rf"), original("ar"))}
        self.assertEqual(shift_status(report), "measured_full_duration")

        invalid_sources = [
            (original("rf", levels=[-87.3] * 112), original("ar"), "rf"),
            (original("rf"), original("ar", level=None), "ar"),
            (original("rf"), original("ar", id=" "), "ar"),
        ]
        for rf, ar, role in invalid_sources:
            with self.subTest(role=role):
                report["coverage"] = collect(rf, ar)
                self.assertEqual(report["coverage"]["sources"][role]["covered_seconds"], 0)
                self.assertEqual(report["coverage"]["sources"][role]["unqualified"], 1)
                self.assertEqual(shift_status(report), "measured_with_exceptions")

    def test_accepts_native_tiny_receive_projection_and_rejects_unverified_off(self):
        row = original("tiny")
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
                "levels": [-88.0, -80.0, -89.0], "settings": {**NATIVE_TINY, "simulated": simulated},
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
