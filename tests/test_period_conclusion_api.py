"""HTTP /api/v1/sessions/{id}/period-conclusion, service, client, and period_export CLI round-trip tests."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from radioinspector.period_export import FORMAT, from_archive, main as run_period_cli
from radioinspector.session_service import SessionNotFoundError, SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.web.server import create_server
from radioinspector.windows.client import PlatformClient, PlatformClientError
from radioinspector.windows.period_conclusion import period_text, save_period_file, validate_period


BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
FIRST_GRID = [100_000_000, 100_100_000, 100_200_000]
SECOND_GRID = [433_920_000, 433_930_000, 433_940_000]


def _seed_two_band_period(service: SessionService, *, session_id="session-p", stream_id="spectrum-p"):
    session = service.create_session({
        "id": session_id,
        "name": "Смена периода",
        "streams": [
            {
                "id": stream_id,
                "device": "Synthetic tinySA",
                "role": "spectrum_analyzer",
                "level_unit": "dBm",
            },
            {
                "id": "second-stream",
                "device": "Synthetic RFE",
                "role": "spectrum_analyzer",
                "level_unit": "dBm",
            },
        ],
    })
    service.start_session(session.id, at=BASE)
    for number in reversed(range(12)):
        start_sec = number if number < 6 else number + 20
        s_at = BASE + timedelta(seconds=start_sec)
        e_at = s_at + timedelta(milliseconds=500)
        grid = FIRST_GRID if number < 6 else SECOND_GRID
        levels = (
            [-95.0, -70.0 if number == 3 else -96.0, -97.0]
            if number < 6
            else [-90.0, -91.0, -92.0]
        )
        service.ingest_sweep({
            "id": f"sweep-{number:03d}",
            "session_id": session.id,
            "stream_id": stream_id,
            "interval": {"started_at": s_at.isoformat(), "ended_at": e_at.isoformat()},
            "frequencies_hz": grid,
            "levels": levels,
            "level_unit": "dBm",
            "settings": {"adapter": "simulator", "rbw_hz": 10_000, "sequence": number},
        })
    service.stop_session(session.id, at=BASE + timedelta(seconds=35))
    return session


class PeriodConclusionServiceTests(unittest.TestCase):
    def test_sqlite_and_memory_service_produce_read_only_cli_compatible_period_conclusion(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        database = Path(temporary.name) / "sessions.sqlite3"
        store = SQLiteSessionStore(str(database))
        self.addCleanup(store.close)
        service = SessionService(store=store)
        self.addCleanup(service.close)
        self.assertIs(service.capabilities()["features"]["period_conclusion"], True)

        session = _seed_two_band_period(service)
        before_events = copy.deepcopy(service.events())

        result = service.period_conclusion(
            session.id,
            {"threshold_dbm": -80, "durations_seconds": [1.0]},
        )
        self.assertEqual(set(result), {"source", "threshold_dbm", "durations_seconds", "conclusion"})
        self.assertEqual(result["threshold_dbm"], -80.0)
        self.assertEqual(result["durations_seconds"], [1.0])
        self.assertEqual(result["conclusion"]["method"], "archive_period_observation_conclusion")
        self.assertIsNone(result["conclusion"]["detection_probability"])
        self.assertEqual(result["source"]["sweeps"], 12)
        self.assertEqual(result["conclusion"]["conditions"]["runs"], 2)
        self.assertEqual(result["conclusion"]["registered"]["exceeding_samples"], 1)
        self.assertEqual(result["conclusion"]["registered"]["samples"], 36)

        expected = from_archive(
            str(database), session_id=session.id, threshold_dbm=-80, durations_seconds=[1.0],
        )
        self.assertEqual(result, expected)
        self.assertEqual(service.events(), before_events)

        # Scheduled bounds wider than recording add `period_edges`.
        scheduled = service.period_conclusion(
            session.id,
            {
                "stream_id": "spectrum-p",
                "from": "2026-12-07T08:00:00Z",
                "until": "2026-12-07T08:01:00Z",
                "threshold_dbm": -80,
                "durations_seconds": [2.0, 0.5],
            },
        )
        self.assertEqual(scheduled["durations_seconds"], [0.5, 2.0])
        self.assertEqual(scheduled["conclusion"]["conditions"]["after_seconds"], 28.5)
        self.assertTrue(
            any(e["code"] == "period_edges" for e in scheduled["conclusion"]["not_established"])
        )

        # Memory-only SessionService (`store=None`) parity.
        mem_service = SessionService()
        self.addCleanup(mem_service.close)
        _seed_two_band_period(mem_service)
        mem_result = mem_service.period_conclusion(
            session.id, {"stream_id": "spectrum-p", "threshold_dbm": -80, "durations_seconds": [1.0]},
        )
        self.assertEqual(mem_result["source"]["record_sha256"], result["source"]["record_sha256"])

        # `:memory:` SQLiteSessionStore parity.
        inmem_store = SQLiteSessionStore(":memory:")
        self.addCleanup(inmem_store.close)
        inmem_service = SessionService(store=inmem_store)
        self.addCleanup(inmem_service.close)
        _seed_two_band_period(inmem_service)
        inmem_result = inmem_service.period_conclusion(
            session.id, {"threshold_dbm": -80, "durations_seconds": [1.0]},
        )
        self.assertEqual(inmem_result["source"]["record_sha256"], result["source"]["record_sha256"])

    def test_rejects_invalid_requests_missing_session_and_ambiguous_streams(self):
        service = SessionService()
        self.addCleanup(service.close)
        with self.assertRaises(SessionNotFoundError):
            service.period_conclusion(
                "missing-session", {"threshold_dbm": -80, "durations_seconds": [1.0]}
            )
        for bad_payload in (
            [],
            {},
            {"threshold_dbm": None, "durations_seconds": [1.0]},
            {"threshold_dbm": True, "durations_seconds": [1.0]},
            {"threshold_dbm": float("nan"), "durations_seconds": [1.0]},
            {"threshold_dbm": -80, "durations_seconds": []},
            {"threshold_dbm": -80, "durations_seconds": [1.0, 1.0]},
            {"threshold_dbm": -80, "durations_seconds": [1.0], "unknown": 1},
            {"threshold_dbm": -80, "durations_seconds": [1.0], "stream_id": "  "},
            {"threshold_dbm": -80, "durations_seconds": [1.0], "from": "2026-12-07T08:00:00"},
            {
                "threshold_dbm": -80,
                "durations_seconds": [1.0],
                "from": "2026-12-07T08:00:10Z",
                "until": "2026-12-07T08:00:10Z",
            },
        ):
            with self.subTest(bad_payload=bad_payload), self.assertRaises(ValueError):
                service.period_conclusion("missing-session", bad_payload)


class PeriodConclusionHttpAndExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "http-period.sqlite3"
        self.store = SQLiteSessionStore(str(self.database))
        self.addCleanup(self.store.close)
        self.service = SessionService(store=self.store)
        self.addCleanup(self.service.close)
        self.session = _seed_two_band_period(self.service)
        self.server = create_server(host="127.0.0.1", port=0, sessions=self.service)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base_url = f"http://{self.server.server_address[0]}:{self.server.server_address[1]}"

    def _stop_server(self):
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

    def _raw_request(self, method: str, path: str, body: dict | None = None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            encoded = None if body is None else json.dumps(body).encode("utf-8")
            headers = {} if encoded is None else {"Content-Type": "application/json"}
            conn.request(method, path, encoded, headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_http_endpoint_client_export_and_cli_archive_verification_round_trip(self):
        client = PlatformClient(self.base_url)
        loaded = client.period_conclusion(
            self.session.id,
            -80.0,
            [2.0, 0.5],
            stream_id="spectrum-p",
        )
        validate_period(
            loaded,
            (self.session.id, "spectrum-p"),
            threshold_dbm=-80.0,
            durations_seconds=[0.5, 2.0],
        )
        rendered = period_text(loaded)
        self.assertIn("Заключение за период по архиву сеанса", rendered)
        self.assertIn("SHA-256 записи:", rendered)

        artifact_path = Path(self.temporary.name) / "period-conclusion.json"
        save_period_file(artifact_path, loaded, loaded.data_json)
        parsed = json.loads(artifact_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["format"], FORMAT)
        self.assertEqual(parsed["format_version"], 1)

        verified_txt = Path(self.temporary.name) / "verified-period.txt"
        exit_code = run_period_cli([str(self.database), str(artifact_path), "--output", str(verified_txt)])
        self.assertEqual(exit_code, 0)
        self.assertIn(loaded["source"]["record_sha256"], verified_txt.read_text(encoding="utf-8"))

        status, rejected = self._raw_request(
            "POST",
            f"/api/v1/sessions/{self.session.id}/period-conclusion?limit=1",
            {"threshold_dbm": -80, "durations_seconds": [1.0]},
        )
        self.assertEqual(status, 400)
        self.assertEqual(rejected["error"]["code"], "invalid_request")

        with self.assertRaises(PlatformClientError) as missing_err:
            client.period_conclusion("nonexistent-session", -80.0, [1.0])
        self.assertEqual(missing_err.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
