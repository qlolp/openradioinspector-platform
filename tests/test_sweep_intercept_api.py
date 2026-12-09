"""HTTP /api/v1/sessions/{id}/sweep-intercept, service, client, and artifact round-trip tests."""
from __future__ import annotations

import copy
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from radioinspector.conclusion_export import main as run_conclusion_cli
from radioinspector.intercept_export import load_window
from radioinspector.session_service import SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.sweep_intercept import summarize_intercept
from radioinspector.web.server import create_server
from tests.test_sweep_comparison import create_session, measurement


def request(durations=(2.5, 0.05, 0.5), *, sweep_id="sweep-2", before=1, after=1):
    return {
        "sweep_id": sweep_id,
        "before": before,
        "after": after,
        "durations_seconds": list(durations),
    }


class SweepInterceptServiceTests(unittest.TestCase):
    def test_capabilities_expose_sweep_intercept_and_service_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "sessions.sqlite3"
            store = SQLiteSessionStore(str(database))
            self.addCleanup(store.close)
            service = SessionService(store=store)
            self.addCleanup(service.close)
            self.assertIs(service.capabilities()["features"]["sweep_intercept"], True)
            session = create_session(service)
            stream_id = session.streams[0].id
            for index in (1, 2, 3):
                service.ingest_sweep(measurement(session.id, stream_id, index))
            before_events = copy.deepcopy(service.events())
            before_bytes = database.read_bytes()

            result = service.sweep_intercept(session.id, request())
            self.assertEqual(result["durations_seconds"], [0.05, 0.5, 2.5])
            expected = summarize_intercept(
                service.sweep_context(session.id, {"sweep_id": "sweep-2", "before": 1, "after": 1}),
                [0.05, 0.5, 2.5],
            )
            self.assertEqual(result["intercept"], expected)
            self.assertIsNone(result["intercept"]["detection_probability"])
            self.assertEqual(result["intercept"]["cycle_count"], 2)

            # Single-sweep window (0 cycles): bounds and guaranteed_seconds are None, never fabricated.
            zero_cycle = service.sweep_intercept(
                session.id, request([0.5, 2.0], sweep_id="sweep-2", before=0, after=0)
            )
            self.assertEqual(zero_cycle["intercept"]["cycle_count"], 0)
            self.assertIsNone(zero_cycle["intercept"]["covered_fraction"])
            self.assertEqual(
                zero_cycle["intercept"]["guaranteed_seconds"],
                {"lower": None, "sequential": None, "upper": None},
            )
            self.assertTrue(
                all(
                    row["lower"] is None and row["sequential"] is None and row["upper"] is None
                    for row in zero_cycle["intercept"]["intercept"]
                )
            )
            self.assertEqual(service.events(), before_events)
            self.assertEqual(database.read_bytes(), before_bytes)

    def test_rejects_invalid_requests_and_missing_targets(self):
        service = SessionService()
        self.addCleanup(service.close)
        session = create_session(service)
        service.ingest_sweep(measurement(session.id, session.streams[0].id, 1))
        for bad_durations in (
            [],
            [0],
            [-0.5],
            [86400.1],
            [True],
            ["0.5"],
            [0.5, 0.5],
            [float("nan")],
            [float("inf")],
            [0.1 * i for i in range(1, 18)],
        ):
            with self.subTest(durations=bad_durations), self.assertRaises(ValueError):
                service.sweep_intercept(session.id, request(bad_durations, sweep_id="sweep-1"))
        with self.assertRaises(KeyError):
            service.sweep_intercept("missing-session", request(sweep_id="sweep-1"))
        with self.assertRaises(KeyError):
            service.sweep_intercept(session.id, request(sweep_id="missing-sweep"))


class SweepInterceptHTTPAndClientTests(unittest.TestCase):
    def setUp(self):
        self.server = create_server(host="127.0.0.1", port=0)
        session = create_session(self.server.session_service)
        stream_id = session.streams[0].id
        for index in (1, 2, 3):
            self.server.session_service.ingest_sweep(measurement(session.id, stream_id, index))
        self.session_id = session.id
        self.path = f"/api/v1/sessions/{session.id}/sweep-intercept"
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
        self.assertEqual(envelope["data"]["durations_seconds"], [0.05, 0.5, 2.5])
        self.assertEqual(envelope["data"]["intercept"]["method"], "periodic_scan_bounds")
        self.assertIsNone(envelope["data"]["intercept"]["detection_probability"])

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

    def test_windows_client_export_roundtrips_through_intercept_and_conclusion_cli(self):
        from radioinspector.windows.client import PlatformClient
        from radioinspector.windows.sweep_intercept import (
            save_intercept_file,
            validate_intercept,
        )

        client = PlatformClient(f"http://127.0.0.1:{self.server.server_address[1]}")
        result = client.sweep_intercept(self.session_id, "sweep-2", 1, 1, [2.5, 0.05, 0.5])
        source = dict(
            result["items"][1],
            session_id=self.session_id,
            stream_id=result["stream_id"],
            frequencies_hz=result["frequencies_hz"],
        )
        validate_intercept(
            result,
            (self.session_id, result["stream_id"]),
            source,
            1,
            1,
            [2.5, 0.05, 0.5],
        )
        with tempfile.TemporaryDirectory() as directory:
            artifact_path = Path(directory) / "sweep-intercept.json"
            save_intercept_file(artifact_path, result, result.data_json)
            artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
            self.assertEqual(artifact["format"], "openradioinspector-sweep-intercept")
            self.assertEqual(artifact["format_version"], 1)
            self.assertEqual(artifact["data"], dict(result))

            # Portable artifact round-trip: intercept_export and conclusion_export both accept it directly!
            loaded = load_window(artifact_path.read_bytes())
            self.assertEqual(loaded["durations_seconds"], [0.05, 0.5, 2.5])
            self.assertEqual(loaded["anchor_id"], "sweep-2")

            conclusion_json = Path(directory) / "conclusion.json"
            rc = run_conclusion_cli(
                [
                    str(artifact_path),
                    "--threshold",
                    "-65",
                    "--output",
                    str(conclusion_json),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            conclusion = json.loads(conclusion_json.read_text(encoding="utf-8"))
            self.assertEqual(conclusion["format"], "openradioinspector-observation-conclusion")
            self.assertEqual(conclusion["format_version"], 1)


if __name__ == "__main__":
    unittest.main()
