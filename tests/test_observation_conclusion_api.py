"""HTTP /api/v1/sessions/{id}/observation-conclusion, service, client, and shift/conclusion CLI round-trip tests."""
from __future__ import annotations

import copy
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from radioinspector.conclusion_export import load_conclusion, main as run_conclusion_cli
from radioinspector.observation_conclusion import build_conclusion
from radioinspector.session_service import SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.shift_export import main as run_shift_cli
from radioinspector.web.server import create_server
from tests.test_sweep_comparison import create_session, measurement


def request(durations=(2.5, 0.05, 0.5), *, sweep_id="sweep-2", before=1, after=1, threshold_dbm=-75.0, include_threshold=True):
    body = {
        "sweep_id": sweep_id,
        "before": before,
        "after": after,
        "durations_seconds": list(durations),
    }
    if include_threshold:
        body["threshold_dbm"] = threshold_dbm
    return body


class ObservationConclusionServiceTests(unittest.TestCase):
    def test_capabilities_expose_observation_conclusion_and_service_is_read_only(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        database = Path(temporary.name) / "sessions.sqlite3"
        store = SQLiteSessionStore(str(database))
        self.addCleanup(store.close)
        service = SessionService(store=store)
        self.addCleanup(service.close)
        self.assertIs(service.capabilities()["features"]["observation_conclusion"], True)
        session = create_session(service)
        stream_id = session.streams[0].id
        for index in (1, 2, 3):
            service.ingest_sweep(measurement(session.id, stream_id, index))
        before_events = copy.deepcopy(service.events())
        before_bytes = database.read_bytes()

        result = service.observation_conclusion(session.id, request(threshold_dbm=-75))
        self.assertEqual(set(result), {"window", "threshold_dbm", "conclusion"})
        self.assertIs(type(result["threshold_dbm"]), float)
        self.assertEqual(result["threshold_dbm"], -75.0)
        self.assertEqual(result["window"]["durations_seconds"], [0.05, 0.5, 2.5])
        expected_window = service.sweep_intercept(
            session.id,
            {"sweep_id": "sweep-2", "before": 1, "after": 1, "durations_seconds": [0.05, 0.5, 2.5]},
        )
        self.assertEqual(result["window"], expected_window)
        self.assertEqual(result["conclusion"], build_conclusion(expected_window, -75.0))
        self.assertEqual(result["conclusion"]["method"], "window_observation_conclusion")
        self.assertIsNone(result["conclusion"]["detection_probability"])

        for no_threshold in (
            request(threshold_dbm=None),
            request(include_threshold=False),
        ):
            without_threshold = service.observation_conclusion(session.id, no_threshold)
            self.assertIsNone(without_threshold["threshold_dbm"])
            self.assertIsNone(without_threshold["conclusion"]["registered"])
            self.assertIsNone(without_threshold["conclusion"]["detection_probability"])

        # Single-sweep window (0 cycles): bounds and shortest_covering_seconds remain None, never fabricated.
        zero_cycle = service.observation_conclusion(
            session.id, request([0.5, 2.0], sweep_id="sweep-2", before=0, after=0, threshold_dbm=-75.0)
        )
        self.assertEqual(zero_cycle["conclusion"]["timing"]["cycle_count"], 0)
        self.assertIsNone(zero_cycle["conclusion"]["timing"]["shortest_covering_seconds"])
        self.assertTrue(
            all(
                row["at_least"] is None and row["sequential"] is None and row["at_most"] is None
                for row in zero_cycle["conclusion"]["timing"]["bounds"]
            )
        )
        self.assertEqual(service.events(), before_events)
        self.assertEqual(database.read_bytes(), before_bytes)

    def test_rejects_invalid_requests_and_missing_targets(self):
        service = SessionService()
        self.addCleanup(service.close)
        session = create_session(service)
        service.ingest_sweep(measurement(session.id, session.streams[0].id, 1))
        for bad_durations in ([], [0], [-0.5], [86400.1], [True], ["0.5"], [0.5, 0.5], [float("nan")]):
            with self.subTest(durations=bad_durations), self.assertRaises(ValueError):
                service.observation_conclusion(session.id, request(bad_durations, sweep_id="sweep-1"))
        for bad_threshold in (True, False, "-75", float("nan"), float("inf"), float("-inf")):
            with self.subTest(threshold=bad_threshold), self.assertRaises(ValueError):
                service.observation_conclusion(
                    session.id, request(sweep_id="sweep-1", threshold_dbm=bad_threshold)
                )
        with self.assertRaises(ValueError):
            service.observation_conclusion(
                session.id, {**request(sweep_id="sweep-1"), "extra": 1}
            )
        with self.assertRaises(KeyError):
            service.observation_conclusion("missing-session", request(sweep_id="sweep-1"))
        with self.assertRaises(KeyError):
            service.observation_conclusion(session.id, request(sweep_id="missing-sweep"))


class ObservationConclusionHTTPAndClientTests(unittest.TestCase):
    def setUp(self):
        self.server = create_server(host="127.0.0.1", port=0)
        session = create_session(self.server.session_service)
        stream_id = session.streams[0].id
        for index in (1, 2, 3, 4, 5, 6):
            self.server.session_service.ingest_sweep(measurement(session.id, stream_id, index))
        self.session_id = session.id
        self.path = f"/api/v1/sessions/{session.id}/observation-conclusion"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        for name in (
            "automatic_completion",
            "automatic_detection",
            "automatic_handoff",
            "control_scheduler",
            "worker_manager",
            "session_service",
        ):
            getattr(self.server, name).close()
        self.server.server_close()

    def raw_request(self, method: str, body: bytes | str | None, suffix: str = ""):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            connection.request(method, self.path + suffix, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_http_contract_errors_and_budget_enforcement(self):
        service = self.server.session_service
        before = copy.deepcopy((service.health(), service.events()))
        status, envelope = self.raw_request("POST", json.dumps(request()))
        self.assertEqual(status, 200, envelope)
        self.assertEqual(envelope["contract_version"], 1)
        self.assertEqual(envelope["data"]["threshold_dbm"], -75.0)
        self.assertEqual(envelope["data"]["window"]["durations_seconds"], [0.05, 0.5, 2.5])
        self.assertEqual(envelope["data"]["conclusion"]["method"], "window_observation_conclusion")
        self.assertIsNone(envelope["data"]["conclusion"]["detection_probability"])

        status_none, envelope_none = self.raw_request("POST", json.dumps(request(threshold_dbm=None)))
        self.assertEqual(status_none, 200, envelope_none)
        self.assertIsNone(envelope_none["data"]["threshold_dbm"])
        self.assertIsNone(envelope_none["data"]["conclusion"]["registered"])

        self.assertEqual(self.raw_request("POST", json.dumps(request()), "?")[0], 400)
        self.assertEqual(self.raw_request("POST", json.dumps(request()), "?limit=1")[0], 400)
        self.assertEqual(self.raw_request("POST", json.dumps(request([0.5, 0.5])))[0], 400)
        self.assertEqual(
            self.raw_request("POST", json.dumps(request())[:-1] + ',"before":1}')[0], 400
        )
        self.assertEqual(
            self.raw_request("POST", json.dumps(request())[:-1] + ',"bad":NaN}')[0], 400
        )
        self.assertEqual(
            self.raw_request("POST", json.dumps(request(sweep_id="missing")))[0], 404
        )
        self.assertEqual(self.raw_request("POST", b" " * 8193)[0], 413)
        self.assertEqual(self.raw_request("GET", None)[0], 404)
        self.assertEqual((service.health(), service.events()), before)

    def test_windows_client_export_roundtrips_through_conclusion_and_shift_cli(self):
        from radioinspector.windows.client import PlatformClient
        from radioinspector.windows.observation_conclusion import (
            conclusion_text,
            save_conclusion_file,
            validate_conclusion,
        )

        client = PlatformClient(f"http://127.0.0.1:{self.server.server_address[1]}")
        first = client.observation_conclusion(
            self.session_id, "sweep-2", 1, 1, [2.5, 0.05, 0.5], threshold_dbm=-75.0
        )
        second = client.observation_conclusion(
            self.session_id, "sweep-5", 1, 1, [2.5, 0.05, 0.5], threshold_dbm=-75.0
        )
        for index, item in ((1, first), (1, second)):
            window = item["window"]
            anchor_source = dict(
                window["items"][index],
                session_id=self.session_id,
                stream_id=window["stream_id"],
                frequencies_hz=window["frequencies_hz"],
            )
            validate_conclusion(
                item,
                (self.session_id, window["stream_id"]),
                anchor_source,
                1,
                1,
                [2.5, 0.05, 0.5],
                -75.0,
            )
        rendered = conclusion_text(first)
        self.assertIn("Не обнаружено", rendered)

        with tempfile.TemporaryDirectory() as directory:
            first_path = Path(directory) / "window-1-conclusion.json"
            second_path = Path(directory) / "window-2-conclusion.json"
            save_conclusion_file(first_path, first, first.data_json)
            save_conclusion_file(second_path, second, second.data_json)

            parsed = json.loads(first_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["format"], "openradioinspector-observation-conclusion")
            self.assertEqual(parsed["format_version"], 1)
            self.assertEqual(parsed["data"], dict(first))

            # 1) Direct round-trip through radioinspector.conclusion_export (no options needed!)
            loaded = load_conclusion(first_path.read_bytes())
            self.assertEqual(loaded["anchor_id"], "sweep-2")
            self.assertEqual(loaded["threshold_dbm"], -75.0)
            self.assertEqual(loaded["durations_seconds"], [0.05, 0.5, 2.5])

            text_report = Path(directory) / "window-1-conclusion.txt"
            self.assertEqual(
                run_conclusion_cli([str(first_path), "--output", str(text_report)]),
                0,
            )
            self.assertIn("openradioinspector-observation-conclusion", text_report.read_text(encoding="utf-8"))

            # 2) Direct round-trip of two non-overlapping window artifacts through radioinspector.shift_export!
            shift_json = Path(directory) / "shift-conclusion.json"
            self.assertEqual(
                run_shift_cli([str(first_path), str(second_path), "--output", str(shift_json), "--json"]),
                0,
            )
            shift = json.loads(shift_json.read_text(encoding="utf-8"))
            self.assertEqual(shift["format"], "openradioinspector-shift-conclusion")
            self.assertEqual(shift["format_version"], 1)
            self.assertEqual(shift["data"]["conclusion"]["conditions"]["windows"], 2)


if __name__ == "__main__":
    unittest.main()
