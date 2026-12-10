"""HTTP /api/v1/sessions/{id}/candidate-dossier, service, client, and dossier_export CLI round-trip tests."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from radioinspector.dossier_export import FORMAT, from_archive, main as run_dossier_cli
from radioinspector.session_service import SessionNotFoundError, SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.web.server import create_server
from radioinspector.windows.candidate_dossier import dossier_text, save_dossier_file, validate_dossier
from radioinspector.windows.client import PlatformClient, PlatformClientError


BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
GRID = [99_980_000, 99_990_000, 100_000_000, 100_010_000, 100_020_000]
SIGNALS = {
    3: [-90.0, -90.0, -50.0, -90.0, -90.0],
    4: [-90.0, -90.0, -45.0, -58.0, -90.0],
    5: [-90.0, -55.0, -40.0, -52.0, -90.0],
    15: [-90.0, -90.0, -55.0, -90.0, -90.0],
    29: [-90.0, -90.0, -58.0, -90.0, -90.0],
    30: [-90.0, -90.0, -44.0, -57.0, -90.0],
}


def _seed_dossier_archive(service: SessionService, *, session_id="session-d", stream_id="spectrum-d"):
    session = service.create_session({
        "id": session_id,
        "name": "Смена кандидата",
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
    for number in reversed(range(35)):
        start_sec = number if number < 30 else number + 10
        s_at = BASE + timedelta(seconds=start_sec)
        e_at = s_at + timedelta(milliseconds=200)
        levels = SIGNALS.get(number, [-90.0] * 5)
        service.ingest_sweep({
            "id": f"sweep-{number:03d}",
            "session_id": session.id,
            "stream_id": stream_id,
            "interval": {"started_at": s_at.isoformat(), "ended_at": e_at.isoformat()},
            "frequencies_hz": GRID,
            "levels": levels,
            "level_unit": "dBm",
            "settings": {"adapter": "simulator", "rbw_hz": 10_000, "sequence": number},
        })
    service.stop_session(session.id, at=BASE + timedelta(seconds=50))
    return session


class CandidateDossierServiceTests(unittest.TestCase):
    def test_sqlite_and_memory_service_produce_read_only_cli_compatible_dossier(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        database = Path(temporary.name) / "sessions.sqlite3"
        store = SQLiteSessionStore(str(database))
        self.addCleanup(store.close)
        service = SessionService(store=store)
        self.addCleanup(service.close)
        self.assertIs(service.capabilities()["features"]["candidate_dossier"], True)

        session = _seed_dossier_archive(service)
        before_events = copy.deepcopy(service.events())

        result = service.candidate_dossier(
            session.id,
            {"frequency_hz": 100_000_000, "threshold_dbm": -60},
        )
        self.assertEqual(
            set(result),
            {"source", "frequency_hz", "threshold_dbm", "max_gap_seconds", "dossier"},
        )
        self.assertEqual(result["frequency_hz"], 100_000_000)
        self.assertEqual(result["threshold_dbm"], -60.0)
        self.assertIsNone(result["max_gap_seconds"])
        self.assertEqual(result["dossier"]["method"], "archive_candidate_dossier")
        self.assertEqual(result["source"]["sweeps"], 35)
        self.assertEqual(result["dossier"]["levels"]["exceeding_sweeps"], 6)
        self.assertEqual(result["dossier"]["episodes"]["count"], 4)
        self.assertEqual(result["dossier"]["conditions"]["breaks"], 1)

        expected = from_archive(
            str(database),
            session_id=session.id,
            frequency_hz=100_000_000,
            threshold_dbm=-60,
        )
        self.assertEqual(result, expected)
        self.assertEqual(service.events(), before_events)

        # Explicit `max_gap_seconds` merges sweep-029 and sweep-030 across the 10.8 s gap.
        merged = service.candidate_dossier(
            session.id,
            {
                "stream_id": "spectrum-d",
                "from": "2026-12-07T08:00:00Z",
                "until": "2026-12-07T08:01:00Z",
                "frequency_hz": 100_000_000,
                "threshold_dbm": -60,
                "max_gap_seconds": 15.0,
            },
        )
        self.assertEqual(merged["max_gap_seconds"], 15.0)
        self.assertEqual(merged["dossier"]["conditions"]["breaks"], 0)
        self.assertEqual(merged["dossier"]["episodes"]["count"], 3)
        self.assertTrue(
            any(e["code"] == "period_edges" for e in merged["dossier"]["not_established"])
        )

        # Memory-only SessionService (`store=None`) parity.
        mem_service = SessionService()
        self.addCleanup(mem_service.close)
        _seed_dossier_archive(mem_service)
        mem_result = mem_service.candidate_dossier(
            session.id,
            {"stream_id": "spectrum-d", "frequency_hz": 100_000_000, "threshold_dbm": -60},
        )
        self.assertEqual(mem_result["source"]["record_sha256"], result["source"]["record_sha256"])
        self.assertEqual(mem_result["dossier"]["episodes"], result["dossier"]["episodes"])

        # `:memory:` SQLiteSessionStore parity.
        inmem_store = SQLiteSessionStore(":memory:")
        self.addCleanup(inmem_store.close)
        inmem_service = SessionService(store=inmem_store)
        self.addCleanup(inmem_service.close)
        _seed_dossier_archive(inmem_service)
        inmem_result = inmem_service.candidate_dossier(
            session.id, {"frequency_hz": 100_000_000, "threshold_dbm": -60}
        )
        self.assertEqual(inmem_result["source"]["record_sha256"], result["source"]["record_sha256"])

        # Uncovered frequency fails closed with ValueError -> HTTP 400.
        with self.assertRaises(ValueError):
            service.candidate_dossier(
                session.id, {"frequency_hz": 100_005_000, "threshold_dbm": -60}
            )

    def test_rejects_invalid_requests_and_missing_session(self):
        service = SessionService()
        self.addCleanup(service.close)
        with self.assertRaises(SessionNotFoundError):
            service.candidate_dossier(
                "missing-session", {"frequency_hz": 100_000_000, "threshold_dbm": -60}
            )
        for bad_payload in (
            [],
            {},
            {"frequency_hz": None, "threshold_dbm": -60},
            {"frequency_hz": True, "threshold_dbm": -60},
            {"frequency_hz": 100_000_000.0, "threshold_dbm": -60},
            {"frequency_hz": -1, "threshold_dbm": -60},
            {"frequency_hz": 9_007_199_254_740_992, "threshold_dbm": -60},
            {"frequency_hz": 100_000_000, "threshold_dbm": None},
            {"frequency_hz": 100_000_000, "threshold_dbm": True},
            {"frequency_hz": 100_000_000, "threshold_dbm": float("nan")},
            {"frequency_hz": 100_000_000, "threshold_dbm": -60, "max_gap_seconds": 0},
            {"frequency_hz": 100_000_000, "threshold_dbm": -60, "max_gap_seconds": True},
            {"frequency_hz": 100_000_000, "threshold_dbm": -60, "unknown": 1},
            {"frequency_hz": 100_000_000, "threshold_dbm": -60, "stream_id": "  "},
            {"frequency_hz": 100_000_000, "threshold_dbm": -60, "from": "2026-12-07T08:00:00"},
            {
                "frequency_hz": 100_000_000,
                "threshold_dbm": -60,
                "from": "2026-12-07T08:00:10Z",
                "until": "2026-12-07T08:00:10Z",
            },
        ):
            with self.subTest(bad_payload=bad_payload), self.assertRaises(ValueError):
                service.candidate_dossier("missing-session", bad_payload)


class CandidateDossierHttpAndExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "http-dossier.sqlite3"
        self.store = SQLiteSessionStore(str(self.database))
        self.addCleanup(self.store.close)
        self.service = SessionService(store=self.store)
        self.addCleanup(self.service.close)
        self.session = _seed_dossier_archive(self.service)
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
        loaded = client.candidate_dossier(
            self.session.id,
            100_000_000,
            -60.0,
            stream_id="spectrum-d",
        )
        validate_dossier(
            loaded,
            (self.session.id, "spectrum-d"),
            frequency_hz=100_000_000,
            threshold_dbm=-60.0,
        )
        rendered = dossier_text(loaded)
        self.assertIn("Карточка кандидата по архиву сеанса", rendered)
        self.assertIn("SHA-256 записи:", rendered)

        artifact_path = Path(self.temporary.name) / "candidate-dossier.json"
        save_dossier_file(artifact_path, loaded, loaded.data_json)
        parsed = json.loads(artifact_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["format"], FORMAT)
        self.assertEqual(parsed["format_version"], 1)

        verified_txt = Path(self.temporary.name) / "verified-dossier.txt"
        exit_code = run_dossier_cli([str(self.database), str(artifact_path), "--output", str(verified_txt)])
        self.assertEqual(exit_code, 0)
        self.assertIn(loaded["source"]["record_sha256"], verified_txt.read_text(encoding="utf-8"))

        status, rejected = self._raw_request(
            "POST",
            f"/api/v1/sessions/{self.session.id}/candidate-dossier?limit=1",
            {"frequency_hz": 100_000_000, "threshold_dbm": -60},
        )
        self.assertEqual(status, 400)
        self.assertEqual(rejected["error"]["code"], "invalid_request")

        status, uncovered = self._raw_request(
            "POST",
            f"/api/v1/sessions/{self.session.id}/candidate-dossier",
            {"frequency_hz": 100_005_000, "threshold_dbm": -60},
        )
        self.assertEqual(status, 400)
        self.assertEqual(uncovered["error"]["code"], "invalid_request")

        with self.assertRaises(PlatformClientError) as missing_err:
            client.candidate_dossier("nonexistent-session", 100_000_000, -60.0)
        self.assertEqual(missing_err.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
