"""Exercise the synthetic study fixture and its actual archive-ingest transport."""

from collections import Counter
import threading
import unittest

from radioinspector.session_service import SessionService
from radioinspector.web.server import create_server
from tools.operator_study import score_shift, validate_split
from tools.operator_study_replay import StudyClient, build_shift, ingest, split


class OperatorStudyReplayTests(unittest.TestCase):
    def test_holdout_has_distinct_shifts_balanced_cases_and_coverage_failures(self):
        manifest = split()
        validate_split(manifest)
        shifts = [build_shift(identifier) for identifier in manifest["evaluation"]]
        self.assertEqual(Counter(shift["packet"]["plan"] for shift in shifts),
                         {"crosscheck": 2, "coverage_split": 2})
        self.assertEqual(len({shift["epoch"] for shift in shifts}), 4)
        for shift in shifts:
            result = score_shift(shift["packet"])
            self.assertEqual(result["eligible_interference"], 4)
            self.assertEqual(result["interference_events"], 8)
            self.assertEqual(result["between_visits"], 1)
            self.assertEqual(result["usb_gap"], 1)
            self.assertEqual(result["quality_excluded"], 2)
        self.assertNotEqual(shifts[0]["packet"]["truth"], shifts[1]["packet"]["truth"])

    def test_validation_scenes_have_new_shift_ids_and_independently_generated_baselines(self):
        original, confirmation = split(), split("confirmation")
        validate_split(confirmation)
        self.assertEqual(original["calibration"], confirmation["calibration"])
        self.assertFalse(set(original["evaluation"]) & set(confirmation["evaluation"]))
        scenes = [build_shift(key) for key in confirmation["evaluation"]]
        self.assertEqual(len(scenes), 8)
        traces = {tuple(fixture["archive"]["sweeps"][0]["levels"]) for fixture in scenes}
        self.assertEqual(len(traces), 8)
        for fixture in scenes:
            measurements = fixture["packet"]["coverage_by_source"]
            self.assertTrue(measurements["tiny"])
            self.assertTrue(measurements["rf"])
        self.assertEqual(sum(event["visible_on"] == ["tiny"] for event in scenes[0]["packet"]["truth"]
                             if event["kind"] == "interference"), 1)

    def test_synthetic_measurements_round_trip_through_real_archive_ingest(self):
        service = SessionService()
        server = create_server(sessions=service, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = StudyClient(f"http://127.0.0.1:{server.server_port}")
            fixture = build_shift("eval-crosscheck-a")
            data = ingest(client, fixture)
            self.assertEqual(data["import"]["sweeps"], 134)
            self.assertEqual(data["import"]["observations"], 2)
            sweep = next(item for item in client.measurements(data["session_id"], "sweeps")
                         if item["id"] == "eval-crosscheck-a-tiny-032")
            self.assertEqual(sweep["level_unit"], "dBm")
            self.assertTrue(sweep["settings"]["simulated"])
            self.assertIn(-92, sweep["levels"])
            rx = next(item for item in client.measurements(data["session_id"], "observations")
                      if item["id"] == "eval-crosscheck-a-ar-001")
            self.assertEqual(rx["level_unit"], "s_meter_count")
            self.assertEqual(rx["level"], 37)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
