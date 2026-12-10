"""HTTP /api/v1/sessions/{id}/archive-baseline, service, client, and baseline_export CLI round-trip tests."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from radioinspector.baseline_export import FORMAT, from_archive, main as run_baseline_cli
from radioinspector.session_service import SessionNotFoundError, SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.web.server import create_server
from radioinspector.windows.archive_baseline import baseline_text, save_baseline_file, validate_baseline
from radioinspector.windows.client import PlatformClient, PlatformClientError


BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
GRID = [100_000_000, 100_100_000, 100_200_000]
OTHER_GRID = [433_920_000, 433_930_000, 433_940_000]
SIGNALS = {
    14: [-45.0, -91.0, -92.0],
    15: [-44.0, -91.0, -92.0],
    16: [-46.0, -91.0, -92.0],
    17: [-45.0, -91.0, -92.0],
    20: [-90.0, -60.0, -92.0],
    25: [-90.0, -62.0, -92.0],
}


def _seed_baseline_archive(service: SessionService, *, session_id="session-b", stream_id="spectrum-b"):
    session = service.create_session({
        "id": session_id,
        "name": "Смена эталона",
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
    for number in reversed(range(30)):
        s_at = BASE + timedelta(seconds=number)
        e_at = s_at + timedelta(milliseconds=500)
        levels = SIGNALS.get(number, [-90.0, -91.0, -92.0])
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
    service.stop_session(session.id, at=BASE + timedelta(seconds=35))
    return session


class ArchiveBaselineServiceTests(unittest.TestCase):
    def test_sqlite_and_memory_service_produce_read_only_cli_compatible_baseline(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        database = Path(temporary.name) / "sessions.sqlite3"
        store = SQLiteSessionStore(str(database))
        self.addCleanup(store.close)
        service = SessionService(store=store)
        self.addCleanup(service.close)
        self.assertIs(service.capabilities()["features"]["archive_baseline"], True)

        session = _seed_baseline_archive(service)
        before_events = copy.deepcopy(service.events())

        result = service.archive_baseline(
            session.id,
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": 6},
        )
        self.assertEqual(set(result), {"source", "increase_db", "difference"})
        self.assertEqual(result["increase_db"], 6.0)
        self.assertEqual(result["difference"]["method"], "archive_baseline_difference")
        self.assertEqual(result["source"]["baseline_sweeps"], 12)
        self.assertEqual(result["source"]["sweeps"], 18)
        self.assertEqual(result["difference"]["registered"]["exceeding_samples"], 6)
        self.assertEqual(result["difference"]["peak"]["increase_db"], 46.0)
        self.assertEqual(result["difference"]["peak"]["sweep_id"], "sweep-015")

        expected = from_archive(
            str(database),
            session_id=session.id,
            baseline_until="2026-12-07T08:00:12Z",
            increase_db=6,
        )
        self.assertEqual(result, expected)
        self.assertEqual(service.events(), before_events)

        # Memory-only SessionService (`store=None`) parity.
        mem_service = SessionService()
        self.addCleanup(mem_service.close)
        _seed_baseline_archive(mem_service)
        mem_result = mem_service.archive_baseline(
            session.id,
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": 6},
        )
        self.assertEqual(mem_result["source"]["record_sha256"], result["source"]["record_sha256"])
        self.assertEqual(mem_result["source"]["baseline_sha256"], result["source"]["baseline_sha256"])
        self.assertEqual(mem_result["difference"], result["difference"])

        # `:memory:` SQLiteSessionStore parity.
        inmem_store = SQLiteSessionStore(":memory:")
        self.addCleanup(inmem_store.close)
        inmem_service = SessionService(store=inmem_store)
        self.addCleanup(inmem_service.close)
        _seed_baseline_archive(inmem_service)
        inmem_result = inmem_service.archive_baseline(
            session.id,
            {"from": "2026-12-07T08:00:12+00:00", "increase_db": 6.0},
        )
        self.assertEqual(inmem_result["source"]["record_sha256"], result["source"]["record_sha256"])
        self.assertEqual(inmem_result["source"]["baseline_sha256"], result["source"]["baseline_sha256"])

    def test_rejects_invalid_requests_and_missing_session(self):
        service = SessionService()
        self.addCleanup(service.close)
        with self.assertRaises(SessionNotFoundError):
            service.archive_baseline(
                "missing-session",
                {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": 6},
            )
        for bad_payload in (
            [],
            {},
            {"increase_db": 6},  # neither baseline_until nor from
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": None},
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": True},
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": -0.1},
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": 120.1},
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": float("nan")},
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": 6, "unknown": 1},
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": 6, "stream_id": "  "},
            {
                "baseline_until": "2026-12-07T08:00:15Z",
                "from": "2026-12-07T08:00:12Z",
                "increase_db": 6,
            },
            {
                "baseline_from": "2026-12-07T08:00:12Z",
                "baseline_until": "2026-12-07T08:00:12Z",
                "increase_db": 6,
            },
        ):
            with self.subTest(bad_payload=bad_payload), self.assertRaises(ValueError):
                service.archive_baseline("missing-session", bad_payload)


class ArchiveBaselineHttpAndExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "http-baseline.sqlite3"
        self.store = SQLiteSessionStore(str(self.database))
        self.addCleanup(self.store.close)
        self.service = SessionService(store=self.store)
        self.addCleanup(self.service.close)
        self.session = _seed_baseline_archive(self.service)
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
        loaded = client.archive_baseline(
            self.session.id,
            6.0,
            stream_id="spectrum-b",
            baseline_until="2026-12-07T08:00:12Z",
        )
        validate_baseline(
            loaded,
            (self.session.id, "spectrum-b"),
            increase_db=6.0,
            baseline_until="2026-12-07T08:00:12Z",
        )
        rendered = baseline_text(loaded)
        self.assertIn("Отличия от эталона по архиву сеанса", rendered)
        self.assertIn("SHA-256 записи эталона:", rendered)

        artifact_path = Path(self.temporary.name) / "archive-baseline.json"
        save_baseline_file(artifact_path, loaded, loaded.data_json)
        parsed = json.loads(artifact_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["format"], FORMAT)
        self.assertEqual(parsed["format_version"], 1)

        verified_txt = Path(self.temporary.name) / "verified-baseline.txt"
        exit_code = run_baseline_cli([str(self.database), str(artifact_path), "--output", str(verified_txt)])
        self.assertEqual(exit_code, 0)
        verified_content = verified_txt.read_text(encoding="utf-8")
        self.assertIn(loaded["source"]["baseline_sha256"], verified_content)
        self.assertIn(loaded["source"]["record_sha256"], verified_content)

        status, rejected = self._raw_request(
            "POST",
            f"/api/v1/sessions/{self.session.id}/archive-baseline?limit=1",
            {"baseline_until": "2026-12-07T08:00:12Z", "increase_db": 6.0},
        )
        self.assertEqual(status, 400)
        self.assertEqual(rejected["error"]["code"], "invalid_request")

        with self.assertRaises(PlatformClientError) as missing_err:
            client.archive_baseline(
                "nonexistent-session", 6.0, baseline_until="2026-12-07T08:00:12Z"
            )
        self.assertEqual(missing_err.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
