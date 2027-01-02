"""Round-trip verification of Modern WebUI baseline-difference artifact against baseline_export CLI."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from radioinspector.baseline_export import FORMAT, MAX_ARTIFACT_BYTES, main as run_baseline_cli
from radioinspector.session_service import SessionService
from radioinspector.session_store import SQLiteSessionStore


BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
GRID = [100_000_000, 100_100_000, 100_200_000]


class ModernWebUiBaselineArtifactRoundTripTests(unittest.TestCase):
    def test_compact_webui_baseline_artifact_with_negative_zero_verifies_in_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "sessions.sqlite3"
            store = SQLiteSessionStore(str(database))
            service = SessionService(store=store)
            try:
                session = service.create_session(
                    {
                        "id": "sess-modern-1",
                        "name": "Смена WebUI",
                        "streams": [
                            {
                                "id": "tinysa:primary",
                                "device": "tinySA Ultra",
                                "role": "spectrum_analyzer",
                                "level_unit": "dBm",
                            }
                        ],
                    }
                )
                service.start_session(session.id, at=BASE)
                for index in range(20):
                    started = BASE + timedelta(seconds=index)
                    ended = started + timedelta(milliseconds=500)
                    if index < 10:
                        levels = [-0.0, -91.0, -92.0]
                    elif index in (13, 14, 15):
                        levels = [-0.0, -55.0, -92.0]
                    else:
                        levels = [-0.0, -91.0, -92.0]
                    service.ingest_sweep(
                        {
                            "id": f"sw-{index:03d}",
                            "session_id": session.id,
                            "stream_id": "tinysa:primary",
                            "interval": {
                                "started_at": started.isoformat(),
                                "ended_at": ended.isoformat(),
                            },
                            "frequencies_hz": GRID,
                            "levels": levels,
                            "level_unit": "dBm",
                            "settings": {"adapter": "simulator", "rbw_hz": 10_000},
                        }
                    )
                service.stop_session(session.id, at=BASE + timedelta(seconds=25))

                api_data = service.archive_baseline(
                    session.id,
                    {
                        "stream_id": "tinysa:primary",
                        "baseline_until": "2026-12-07T08:00:10Z",
                        "increase_db": 6,
                    },
                )
            finally:
                service.close()
                store.close()

            # Match `serializeBaselineArtifact` compact `stringifyJSON(...) + '\n'` wire representation.
            webui_artifact = (
                json.dumps(
                    {"format": FORMAT, "format_version": 1, "data": api_data},
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                + "\n"
            )
            self.assertIn("-0.0", webui_artifact)
            self.assertLessEqual(len(webui_artifact.encode("utf-8")), MAX_ARTIFACT_BYTES)

            artifact_path = root / "archive-baseline-sess-modern-1.json"
            artifact_path.write_text(webui_artifact, encoding="utf-8")

            report_txt = root / "verified.txt"
            exit_code = run_baseline_cli(
                [str(database), str(artifact_path), "--output", str(report_txt)]
            )
            self.assertEqual(exit_code, 0)
            rendered = report_txt.read_text(encoding="utf-8")
            self.assertIn(api_data["source"]["baseline_sha256"], rendered)
            self.assertIn(api_data["source"]["record_sha256"], rendered)

            report_json = root / "verified.json"
            exit_json = run_baseline_cli(
                [str(database), str(artifact_path), "--json", "--output", str(report_json)]
            )
            self.assertEqual(exit_json, 0)
            reparsed = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(reparsed["format"], FORMAT)
            self.assertEqual(reparsed["data"]["difference"]["registered"]["exceeding_samples"], 3)


if __name__ == "__main__":
    unittest.main()
