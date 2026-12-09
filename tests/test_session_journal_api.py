"""HTTP /api/v1/sessions/{id}/session-journal, service, client, and journal_export CLI round-trip tests."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from radioinspector.contracts import DeviceState
from radioinspector.journal_export import FORMAT, from_archive, main as run_journal_cli
from radioinspector.session_service import SessionNotFoundError, SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.web.server import create_server
from radioinspector.windows.client import PlatformClient, PlatformClientError
from radioinspector.windows.session_journal import journal_text, save_journal_file, validate_journal


BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)


def _seed_session_with_break(service: SessionService, *, session_id="session-j", stream_id="spectrum-j"):
    session = service.create_session({
        "id": session_id,
        "name": "Смена журнала",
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
    starts = [n if n < 4 else n + 10 for n in range(8)]
    for idx, sec in enumerate(starts):
        s_at = BASE + timedelta(seconds=sec)
        e_at = s_at + timedelta(milliseconds=500)
        service.ingest_sweep({
            "id": f"sweep-{idx:03d}",
            "session_id": session.id,
            "stream_id": stream_id,
            "interval": {"started_at": s_at.isoformat(), "ended_at": e_at.isoformat()},
            "frequencies_hz": [100_000_000, 100_100_000, 100_200_000],
            "levels": [-95.0, -90.0 + idx, -92.0],
            "level_unit": "dBm",
            "settings": {"adapter": "simulator", "rbw_hz": 10_000},
        })
        if idx == 3:
            service.set_stream_state(session.id, stream_id, DeviceState.ERROR)
            service.set_stream_state(session.id, stream_id, DeviceState.RUNNING)
    service.stop_session(session.id, at=BASE + timedelta(seconds=20))
    return session


class SessionJournalServiceTests(unittest.TestCase):
    def test_sqlite_and_memory_service_produce_read_only_cli_compatible_journal(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        database = Path(temporary.name) / "sessions.sqlite3"
        store = SQLiteSessionStore(str(database))
        self.addCleanup(store.close)
        service = SessionService(store=store)
        self.addCleanup(service.close)
        self.assertIs(service.capabilities()["features"]["session_journal"], True)

        session = _seed_session_with_break(service)
        before_events = copy.deepcopy(service.events())

        result = service.session_journal(session.id, {})
        self.assertEqual(set(result), {"source", "max_gap_seconds", "journal"})
        self.assertIsNone(result["max_gap_seconds"])
        self.assertEqual(result["journal"]["method"], "archive_session_journal")
        self.assertEqual(result["source"]["session_id"], session.id)
        self.assertEqual(result["source"]["stream_id"], "spectrum-j")
        self.assertEqual(result["source"]["sweeps"], 8)
        self.assertEqual(result["journal"]["breaks"]["count"], 1)
        self.assertEqual(result["journal"]["conditions"]["threshold_from"], "median_cycle")

        # Direct equivalence with offline CLI `journal_export.from_archive`.
        expected = from_archive(str(database), session_id=session.id)
        self.assertEqual(result, expected)

        # Explicit max_gap_seconds and period bounds.
        custom = service.session_journal(
            session.id,
            {
                "stream_id": "spectrum-j",
                "from": "2026-12-07T08:00:00Z",
                "until": "2026-12-07T08:00:30Z",
                "max_gap_seconds": 2.5,
            },
        )
        self.assertEqual(custom["max_gap_seconds"], 2.5)
        self.assertEqual(custom["journal"]["conditions"]["threshold_from"], "option")
        self.assertEqual(service.events(), before_events)

        # Memory-only SessionService (`store=None`) parity.
        mem_service = SessionService()
        self.addCleanup(mem_service.close)
        _seed_session_with_break(mem_service)
        mem_result = mem_service.session_journal(session.id, {"stream_id": "spectrum-j"})
        self.assertEqual(mem_result["journal"]["method"], "archive_session_journal")
        self.assertEqual(mem_result["source"]["sweeps"], 8)
        self.assertEqual(mem_result["journal"]["breaks"]["count"], 1)
        self.assertEqual(mem_result["source"]["record_sha256"], result["source"]["record_sha256"])

        # Memory `:memory:` SQLiteSessionStore parity.
        inmem_store = SQLiteSessionStore(":memory:")
        self.addCleanup(inmem_store.close)
        inmem_service = SessionService(store=inmem_store)
        self.addCleanup(inmem_service.close)
        _seed_session_with_break(inmem_service)
        inmem_result = inmem_service.session_journal(session.id, {})
        self.assertEqual(inmem_result["source"]["record_sha256"], result["source"]["record_sha256"])

    def test_rejects_invalid_requests_missing_session_and_ambiguous_streams(self):
        service = SessionService()
        self.addCleanup(service.close)
        with self.assertRaises(SessionNotFoundError):
            service.session_journal("missing-session", {})
        for bad_payload in (
            [],
            "bad",
            {"unknown": 1},
            {"stream_id": ""},
            {"stream_id": "   "},
            {"stream_id": "x" * 129},
            {"from": 123},
            {"from": "2026-12-07T08:00:00"},  # missing timezone
            {"from": "2026-12-07T08:00:10Z", "until": "2026-12-07T08:00:10Z"},
            {"max_gap_seconds": True},
            {"max_gap_seconds": 0},
            {"max_gap_seconds": -1.5},
            {"max_gap_seconds": 1e-9},
            {"max_gap_seconds": float("nan")},
        ):
            with self.subTest(bad_payload=bad_payload), self.assertRaises(ValueError):
                service.session_journal("missing-session", bad_payload)

        session = _seed_session_with_break(service)
        # Add a sweep on the second stream to create multi-stream ambiguity when stream_id is omitted.
        service.ingest_sweep({
            "id": "second-sweep-1",
            "session_id": session.id,
            "stream_id": "second-stream",
            "interval": {
                "started_at": "2026-12-07T08:00:01Z",
                "ended_at": "2026-12-07T08:00:01.500000Z",
            },
            "frequencies_hz": [100_000_000, 100_100_000],
            "levels": [-90.0, -91.0],
            "level_unit": "dBm",
            "settings": {"adapter": "simulator"},
        })
        with self.assertRaisesRegex(ValueError, "2 потока записи"):
            service.session_journal(session.id, {})
        resolved = service.session_journal(session.id, {"stream_id": "second-stream"})
        self.assertEqual(resolved["source"]["sweeps"], 1)
        self.assertEqual(resolved["journal"]["conditions"]["threshold_from"], "none")


class SessionJournalHttpAndExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "http-journal.sqlite3"
        self.store = SQLiteSessionStore(str(self.database))
        self.addCleanup(self.store.close)
        self.service = SessionService(store=self.store)
        self.addCleanup(self.service.close)
        self.session = _seed_session_with_break(self.service)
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
        loaded = client.session_journal(
            self.session.id,
            stream_id="spectrum-j",
            max_gap_seconds=3.0,
        )
        validate_journal(loaded, (self.session.id, "spectrum-j"), max_gap_seconds=3.0)
        rendered = journal_text(loaded)
        self.assertIn("Журнал сеанса по архиву", rendered)
        self.assertIn("SHA-256 записи:", rendered)

        artifact_path = Path(self.temporary.name) / "session-journal.json"
        save_journal_file(artifact_path, loaded, loaded.data_json)
        parsed = json.loads(artifact_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["format"], FORMAT)
        self.assertEqual(parsed["format_version"], 1)

        # Verify that offline CLI `python -m radioinspector.journal_export <db> <exported.json>`
        # recomputes and validates the client-exported artifact without any discrepancies!
        verified_txt = Path(self.temporary.name) / "verified-journal.txt"
        exit_code = run_journal_cli([str(self.database), str(artifact_path), "--output", str(verified_txt)])
        self.assertEqual(exit_code, 0)
        self.assertIn(loaded["source"]["record_sha256"], verified_txt.read_text(encoding="utf-8"))

        # Query parameters and missing sessions are rejected cleanly.
        status, rejected = self._raw_request(
            "POST", f"/api/v1/sessions/{self.session.id}/session-journal?limit=1", {}
        )
        self.assertEqual(status, 400)
        self.assertEqual(rejected["error"]["code"], "invalid_request")

        with self.assertRaises(PlatformClientError) as missing_err:
            client.session_journal("nonexistent-session")
        self.assertEqual(missing_err.exception.status, 404)
        self.assertEqual(missing_err.exception.code, "session_not_found")


if __name__ == "__main__":
    unittest.main()
