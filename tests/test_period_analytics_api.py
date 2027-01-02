"""HTTP relative-period and mask-period over a synthetic session archive."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from radioinspector.intercept_export import read_envelope
from radioinspector.mask_export import FORMAT as MASK_FORMAT
from radioinspector.mask_export import from_archive as mask_from_archive
from radioinspector.relative_export import FORMAT as RELATIVE_FORMAT
from radioinspector.relative_export import from_archive as relative_from_archive
from radioinspector.session_service import SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.web.server import create_server


BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
GRID = [100_000_000, 100_100_000, 100_200_000]
MASK = {
    "format": "openradioinspector-spectral-mask",
    "format_version": 1,
    "name": "Lab",
    "frequency_unit": "Hz",
    "level_unit": "dBm",
    "interpolation": "linear_dbm",
    "vertices": [
        {"frequency_hz": 100_000_000, "limit_dbm": -90.0},
        {"frequency_hz": 100_200_000, "limit_dbm": -80.0},
    ],
}


def seed(service: SessionService):
    session = service.create_session({
        "id": "session-analytics",
        "name": "Период",
        "streams": [{
            "id": "spectrum",
            "device": "Synthetic tinySA",
            "role": "spectrum_analyzer",
            "level_unit": "dBm",
        }],
    })
    service.start_session(session.id, at=BASE)
    for number in range(4):
        started = BASE + timedelta(seconds=number)
        service.ingest_sweep({
            "id": f"sweep-{number:03d}",
            "session_id": session.id,
            "stream_id": "spectrum",
            "interval": {
                "started_at": started.isoformat(),
                "ended_at": (started + timedelta(milliseconds=500)).isoformat(),
            },
            "frequencies_hz": GRID,
            "levels": [-95.0, -70.0 if number == 1 else -96.0, -97.0],
            "level_unit": "dBm",
            "settings": {"adapter": "simulator", "rbw_hz": 10_000},
        })
    service.stop_session(session.id, at=BASE + timedelta(seconds=8))
    return session


class PeriodAnalyticsApiTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "sessions.sqlite3"
        store = SQLiteSessionStore(str(self.database))
        self.addCleanup(store.close)
        self.service = SessionService(store=store)
        self.addCleanup(self.service.close)
        self.session = seed(self.service)
        self.server = create_server(host="127.0.0.1", port=0, sessions=self.service)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()

    def request(self, path, body):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            encoded = json.dumps(body).encode("utf-8")
            conn.request("POST", path, encoded, {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()

    def test_http_relative_and_mask_match_the_cli_archive_readers(self):
        features = self.service.capabilities()["features"]
        self.assertTrue(features["relative_period"])
        self.assertTrue(features["mask_period"])
        base = f"/api/v1/sessions/{self.session.id}"
        status, relative = self.request(base + "/relative-period", {
            "stream_id": "spectrum", "window_points": 3, "margin_db": 6.0,
        })
        self.assertEqual(status, 200, relative)
        expected = relative_from_archive(
            str(self.database), session_id=self.session.id, stream_id="spectrum",
            window_points=3, margin_db=6.0,
        )
        self.assertEqual(relative["data"], expected)
        self.assertEqual(relative["data"]["relative"]["method"], "archive_relative_threshold_period")
        wrapped = json.dumps(
            {"format": RELATIVE_FORMAT, "format_version": 1, "data": relative["data"]},
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(read_envelope(wrapped)["data"], relative["data"])

        status, mask = self.request(base + "/mask-period", {"stream_id": "spectrum", "mask": MASK})
        self.assertEqual(status, 200, mask)
        expected_mask = mask_from_archive(
            str(self.database), MASK, session_id=self.session.id, stream_id="spectrum",
        )
        self.assertEqual(mask["data"], expected_mask)
        self.assertEqual(mask["data"]["period"]["method"], "archive_spectral_mask_period")
        wrapped_mask = json.dumps(
            {"format": MASK_FORMAT, "format_version": 1, "data": mask["data"]},
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(read_envelope(wrapped_mask)["data"], mask["data"])

        status, rejected = self.request(base + "/relative-period?limit=1", {})
        self.assertEqual(status, 400, rejected)
        status, missing = self.request("/api/v1/sessions/missing/mask-period", {"mask": MASK})
        self.assertEqual(status, 404, missing)


if __name__ == "__main__":
    unittest.main()
