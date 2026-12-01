"""Physical-study runner rejects replay and keeps independent exposure ledgers."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from radioinspector.archive_ingest import ArchiveIngestError
from radioinspector.contracts import CONTRACT_NAME, CONTRACT_VERSION
from tools.operator_duty_field import (
    FieldClient, MIN_SHIFT_SECONDS, analyze_archive, duty_session, export_with_retry, qualified,
    recover, require_live, shift_status,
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


@contextmanager
def field_archive_server(session, responses):
    calls = []
    responses = iter(responses)

    class ArchiveHandler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            calls.append(("POST", self.path))
            self.send_error(405)

        def do_GET(self):
            calls.append(("GET", self.path))
            if not self.path.endswith("/archive/export.ndjson"):
                payload = {"contract": CONTRACT_NAME, "contract_version": CONTRACT_VERSION, "data": session}
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            else:
                reply = next(responses, "unexpected")
                if reply not in ("complete", "truncated"):
                    code, status = reply if isinstance(reply, tuple) else ("unexpected_attempt", 500)
                    body = json.dumps({"error": {"code": code, "message": "test archive relay"}}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                else:
                    rows = [{"format": "openradioinspector-archive-ndjson", "format_version": 1,
                             "session_id": session["id"]}]
                    rows.extend({"kind": "observation" if role == "ar" else "sweep", "measurement": original(role)}
                                for role in ("tiny", "rf", "ar"))
                    body = ("".join(json.dumps(row) + "\n"
                                    for row in (rows if reply == "complete" else rows[:-1]))).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("X-Archive-Sweeps", "2")
                    self.send_header("X-Archive-Observations", "1")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), ArchiveHandler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield FieldClient(f"http://127.0.0.1:{server.server_port}"), calls
        finally:
            server.shutdown()
            thread.join()


class OperatorDutyRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.saved = self.root / "saved"
        self.saved.mkdir()
        self.session = duty_session("fixture", "coverage_split", {"tiny": "COM1", "rf": "COM2", "ar": "COM3"})
        self.started_at = "2026-11-23T12:00:00Z"
        self.ended_at = "2026-11-23T12:00:02Z"
        self.stopped = {**self.session, "state": "stopped", "started_at": self.started_at,
                        "ended_at": self.ended_at}
        capture = {
            "id": self.session["id"], "plan": "coverage_split", "physical": True,
            "requested_seconds": 2, "observed_seconds": 2, "session": self.stopped,
            "measured_started_at": self.started_at, "measured_ended_at": self.ended_at,
            "failures": ["export or analysis: old temporary failure"],
        }
        (self.saved / "session-request.json").write_text(json.dumps(self.session), encoding="utf-8")
        (self.saved / "report.json").write_text(json.dumps(capture), encoding="utf-8")

    def test_recovery_retries_a_503_with_backoff_and_never_posts(self):
        old = (self.saved / "report.json").read_bytes()
        waits = []
        with field_archive_server(self.stopped, [("archive_export_busy", 503), "complete"]) as (client, calls):
            report = recover(client, self.saved, self.root / "recovered", wait=waits.append)
        self.assertEqual(report["status"], "smoke_measured")
        self.assertEqual((report["archive"]["sweeps"], report["archive"]["observations"]), (2, 1))
        coverage = report["coverage"]
        self.assertEqual(coverage["sources"]["rf"]["coverage_time_basis"], "host_frame_read")
        self.assertEqual(coverage["sources"]["rf"]["covered_seconds"], 2)
        self.assertIsNone(coverage["rf_acquisition_dwell_seconds"])
        self.assertIsNone(coverage["false_per_covered_hour"])
        self.assertEqual(report["previous_export_errors"], ["export or analysis: old temporary failure"])
        self.assertTrue(waits and all(wait > 0 for wait in waits))
        self.assertTrue(all(method == "GET" for method, _ in calls))
        self.assertEqual(sum(path.endswith(".ndjson") for _, path in calls), 2)
        self.assertEqual((self.saved / "report.json").read_bytes(), old)

    def test_permanent_or_truncated_export_is_not_retried_or_installed(self):
        output = self.root / "existing.ndjson"
        output.write_text("keep\n", encoding="utf-8")
        for reply, code in ((("archive_export_failed", 503), "archive_export_failed"),
                            ("truncated", "incomplete_stream")):
            with self.subTest(reply=reply):
                waits = []
                with field_archive_server(self.stopped, [reply, "complete"]) as (client, calls):
                    with self.assertRaises(ArchiveIngestError) as caught:
                        export_with_retry(client, self.session["id"], output, wait=waits.append)
                self.assertEqual(caught.exception.code, code)
                self.assertFalse(waits)
                self.assertEqual(calls[0][0], "GET")
                self.assertEqual(sum(path.endswith(".ndjson") for _, path in calls), 1)
                self.assertEqual(output.read_text(encoding="utf-8"), "keep\n")

    def test_retry_budget_is_bounded_and_recovery_keeps_capture_pending(self):
        waits = []
        busy = ("archive_queue_full", 503)
        with field_archive_server(self.stopped, [busy] * 5 + ["complete"]) as (client, calls):
            original_report = (self.saved / "report.json").read_text(encoding="utf-8")
            output = self.root / "recovered"
            report = recover(client, self.saved, output, wait=waits.append)
        self.assertEqual(report["status"], "postprocessing_pending")
        self.assertEqual(report["export_error"]["code"], "archive_queue_full")
        self.assertEqual(waits, [1, 2, 4, 8])
        self.assertEqual(sum(path.endswith(".ndjson") for _, path in calls), 5)
        self.assertTrue(all(method == "GET" for method, _ in calls))
        self.assertFalse((output / "originals.ndjson").exists())
        self.assertEqual((self.saved / "report.json").read_text(encoding="utf-8"), original_report)

    def test_recovery_refuses_running_session_before_export(self):
        with field_archive_server({**self.stopped, "state": "running"}, ["complete"]) as (client, calls):
            with self.assertRaisesRegex(ValueError, "already stopped"):
                recover(client, self.saved, self.root / "recovered")
        self.assertEqual(calls, [("GET", "/api/v1/sessions/fixture")])
        self.assertFalse((self.root / "recovered").exists())
