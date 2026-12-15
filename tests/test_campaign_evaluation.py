"""Проверки воспроизводимой оценки размеченного пилотного испытания."""

from __future__ import annotations

import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from radioinspector.campaign_evaluation import (
    REPORT_FORMAT,
    evaluate_pilot,
    load_pilot_document,
    main,
)


def pilot_document() -> dict:
    return {
        "format": "openradioinspector-pilot",
        "format_version": 1,
        "campaign": {
            "id": "city-pilot-1",
            "started_at": "2026-01-01T00:00:00Z",
            "ended_at": "2026-01-02T00:00:00Z",
            "execution": "synthetic",
            "ground_truth_complete": True,
            "sensor_ids": ["sensor-a", "sensor-b"],
            "frequency_tolerance_hz": 1000,
            "match_grace_seconds": 5,
        },
        "episodes": [
            {
                "id": "ep-burst",
                "class": "burst",
                "sensor_id": "sensor-a",
                "started_at": "2026-01-01T00:00:10Z",
                "ended_at": "2026-01-01T00:00:20Z",
                "frequency_hz": 100_000_000,
            },
            {
                "id": "ep-missed",
                "class": "continuous",
                "sensor_id": "sensor-b",
                "started_at": "2026-01-01T01:00:00Z",
                "ended_at": "2026-01-01T01:00:10Z",
                "frequency_hz": 200_000_000,
            },
        ],
        "detections": [
            {
                "id": "d-primary",
                "sensor_id": "sensor-a",
                "detected_at": "2026-01-01T00:00:12Z",
                "frequency_hz": 100_000_500,
                "source_ids": ["sweep-0001"],
            },
            {
                "id": "d-duplicate",
                "sensor_id": "sensor-a",
                "detected_at": "2026-01-01T00:00:13Z",
                "frequency_hz": 100_000_000,
            },
            {
                "id": "d-false",
                "sensor_id": "sensor-b",
                "detected_at": "2026-01-01T02:00:00Z",
                "frequency_hz": 300_000_000,
            },
        ],
        "coverage": [
            {
                "sensor_id": "sensor-a",
                "expected_sweeps": 100,
                "received_sweeps": 95,
                "revisit_seconds": [1, 2, 3, 100],
                "longest_gap_seconds": 100,
            },
            {
                "sensor_id": "sensor-b",
                "expected_sweeps": 50,
                "received_sweeps": 50,
                "revisit_seconds": [2, 2],
                "longest_gap_seconds": 2,
            },
        ],
    }


class PilotEvaluationTests(unittest.TestCase):
    def test_metrics_by_class_sensor_and_evidence(self) -> None:
        document = pilot_document()
        original = copy.deepcopy(document)
        report = evaluate_pilot(document)
        self.assertEqual(document, original, "оценка не должна изменять входной документ")
        self.assertEqual(report["format"], REPORT_FORMAT)
        self.assertEqual(report["totals"]["expected_episodes"], 2)
        self.assertEqual(report["totals"]["detected_episodes"], 1)
        self.assertEqual(report["totals"]["recall"], 0.5)
        self.assertEqual(report["totals"]["missed_episode_ids"], ["ep-missed"])
        self.assertEqual(report["totals"]["duplicate_detections"], 1)
        self.assertEqual(report["totals"]["false_alarms"], 1)
        self.assertEqual(report["totals"]["unmatched_detections"], 0)
        self.assertEqual(report["totals"]["detection_delay_seconds"]["median"], 2)

        classes = {item["class"]: item for item in report["by_class"]}
        self.assertEqual(classes["burst"]["recall"], 1)
        self.assertEqual(classes["continuous"]["recall"], 0)
        self.assertEqual(classes["continuous"]["missed_episode_ids"], ["ep-missed"])

        sensors = {item["sensor_id"]: item for item in report["by_sensor"]}
        self.assertEqual(sensors["sensor-a"]["coverage"]["ratio"], 0.95)
        self.assertEqual(
            sensors["sensor-a"]["coverage"]["revisit_seconds"],
            {"count": 4, "median": 2.5, "p95": 100, "max": 100},
        )
        self.assertEqual(sensors["sensor-a"]["false_alarms_per_sensor_day"], 0)
        self.assertEqual(sensors["sensor-b"]["false_alarms_per_sensor_day"], 1)
        self.assertEqual(report["coverage"]["expected_sweeps"], 150)
        self.assertEqual(report["coverage"]["received_sweeps"], 145)
        self.assertAlmostEqual(report["coverage"]["ratio"], 145 / 150)
        self.assertEqual(report["coverage"]["revisit_seconds"]["p95"], 100)
        self.assertEqual(report["coverage"]["longest_gap_seconds"], 100)

        self.assertEqual(report["evidence"]["detection_completeness"], 1 / 3)
        self.assertEqual(report["evidence"]["primary_completeness"], 1)
        self.assertEqual(
            report["evidence"]["missing_source_detection_ids"],
            ["d-duplicate", "d-false"],
        )
        assignments = {item["detection_id"]: item for item in report["assignments"]}
        self.assertEqual(assignments["d-primary"]["status"], "primary")
        self.assertEqual(assignments["d-primary"]["frequency_error_hz"], 500)
        self.assertEqual(assignments["d-primary"]["delay_seconds"], 2)
        self.assertEqual(assignments["d-duplicate"]["status"], "duplicate")
        self.assertEqual(assignments["d-false"]["status"], "false_alarm")

    def test_incomplete_ground_truth_does_not_create_false_alarms(self) -> None:
        document = pilot_document()
        document["campaign"]["ground_truth_complete"] = False
        report = evaluate_pilot(document)
        false_assignment = next(
            item for item in report["assignments"] if item["detection_id"] == "d-false"
        )
        self.assertEqual(false_assignment["status"], "unmatched")
        self.assertEqual(report["totals"]["unmatched_detections"], 1)
        self.assertEqual(report["totals"]["false_alarms"], 0)
        for sensor in report["by_sensor"]:
            self.assertIsNone(sensor["false_alarms_per_sensor_day"])
        self.assertTrue(any("Разметка неполная" in item for item in report["limitations"]))

    def test_explicit_episode_reference_does_not_fall_back(self) -> None:
        document = pilot_document()
        document["episodes"] = [
            {
                "id": "ep-a", "class": "test", "sensor_id": "sensor-a",
                "started_at": "2026-01-01T00:00:10Z",
                "ended_at": "2026-01-01T00:00:20Z", "frequency_hz": 100_000_000,
            },
            {
                "id": "ep-b", "class": "test", "sensor_id": "sensor-a",
                "started_at": "2026-01-01T00:00:30Z",
                "ended_at": "2026-01-01T00:00:40Z", "frequency_hz": 100_000_000,
            },
        ]
        document["detections"] = [{
            "id": "d-wrong-reference", "sensor_id": "sensor-a",
            "detected_at": "2026-01-01T00:00:15Z", "frequency_hz": 100_000_000,
            "episode_id": "ep-b",
        }]
        document.pop("coverage")
        report = evaluate_pilot(document)
        self.assertEqual(report["assignments"][0]["status"], "false_alarm")
        self.assertIsNone(report["assignments"][0]["episode_id"])
        self.assertEqual(report["assignments"][0]["requested_episode_id"], "ep-b")
        self.assertEqual(report["totals"]["detected_episodes"], 0)

    def test_overlapping_episodes_prefer_undetected_target(self) -> None:
        document = pilot_document()
        document["episodes"] = [
            {
                "id": "ep-a", "class": "overlap", "sensor_id": "sensor-a",
                "started_at": "2026-01-01T00:00:10Z",
                "ended_at": "2026-01-01T00:00:40Z", "frequency_hz": 100_000_000,
            },
            {
                "id": "ep-b", "class": "overlap", "sensor_id": "sensor-a",
                "started_at": "2026-01-01T00:00:20Z",
                "ended_at": "2026-01-01T00:00:30Z", "frequency_hz": 100_000_000,
            },
        ]
        document["detections"] = [
            {
                "id": f"d-{index}", "sensor_id": "sensor-a",
                "detected_at": f"2026-01-01T00:00:{21 + index:02d}Z",
                "frequency_hz": 100_000_000,
            }
            for index in range(3)
        ]
        document.pop("coverage")
        report = evaluate_pilot(document)
        self.assertEqual(
            [item["status"] for item in report["assignments"]],
            ["primary", "primary", "duplicate"],
        )
        self.assertEqual(
            [item["episode_id"] for item in report["assignments"]],
            ["ep-a", "ep-b", "ep-a"],
        )
        self.assertEqual(report["totals"]["recall"], 1)

    def test_empty_campaign_has_no_invented_rates(self) -> None:
        document = pilot_document()
        document["episodes"] = []
        document["detections"] = []
        document.pop("coverage")
        report = evaluate_pilot(document)
        self.assertIsNone(report["totals"]["recall"])
        self.assertEqual(report["totals"]["detections"], 0)
        self.assertEqual(report["by_class"], [])
        self.assertIsNone(report["evidence"]["detection_completeness"])
        self.assertIsNone(report["evidence"]["primary_completeness"])
        self.assertEqual(report["coverage"]["sensors_reported"], 0)
        self.assertIsNone(report["coverage"]["ratio"])
        self.assertTrue(all(item["coverage"] is None for item in report["by_sensor"]))

    def test_match_grace_is_bounded_and_inclusive(self) -> None:
        document = pilot_document()
        document["episodes"] = [document["episodes"][0]]
        document["detections"] = [{
            "id": "d-grace", "sensor_id": "sensor-a",
            "detected_at": "2026-01-01T00:00:25Z", "frequency_hz": 100_000_000,
        }]
        document.pop("coverage")
        self.assertEqual(evaluate_pilot(document)["totals"]["recall"], 1)
        document["detections"][0]["detected_at"] = "2026-01-01T00:00:25.5Z"
        self.assertEqual(evaluate_pilot(document)["totals"]["recall"], 0)
        document["campaign"]["match_grace_seconds"] = 3601
        with self.assertRaisesRegex(ValueError, "3600"):
            evaluate_pilot(document)


class PilotValidationTests(unittest.TestCase):
    def test_invalid_documents_are_rejected(self) -> None:
        cases = []

        def case(name, mutate, pattern):
            cases.append((name, mutate, pattern))

        case("unknown top-level", lambda d: d.update(extra=1), "неизвестные поля")
        case("unknown nested", lambda d: d["episodes"][0].update(extra=1), "неизвестные поля")
        case("invalid execution type", lambda d: d["campaign"].update(execution=[]), "непустая строка")
        case("invalid hardware type", lambda d: d["campaign"].update(hardware_validation={}), "непустая строка")
        case(
            "non-UTC", lambda d: d["campaign"].update(started_at="2026-01-01T00:00:00+03:00"),
            "UTC",
        )
        case("date only", lambda d: d["campaign"].update(started_at="2026-01-01Z"), "ISO 8601")
        case(
            "duplicate episode",
            lambda d: d["episodes"].append(copy.deepcopy(d["episodes"][0])), "дубликат",
        )
        case(
            "duplicate detection",
            lambda d: d["detections"].append(copy.deepcopy(d["detections"][0])), "дубликат",
        )
        case(
            "unknown sensor", lambda d: d["episodes"][0].update(sensor_id="sensor-x"),
            "не объявлен",
        )
        case(
            "unknown episode reference",
            lambda d: d["detections"][0].update(episode_id="missing"), "неизвестный эпизод",
        )
        case(
            "synthetic hardware claim",
            lambda d: d["campaign"].update(hardware_validation="completed"),
            "execution=hardware",
        )
        case("NaN", lambda d: d["campaign"].update(match_grace_seconds=float("nan")), "конечное")
        case("null episode reference", lambda d: d["detections"][0].update(episode_id=None), "непустая строка")
        case("boolean version", lambda d: d.update(format_version=True), "format_version")
        case(
            "episode outside campaign",
            lambda d: d["episodes"][0].update(started_at="2025-12-31T23:59:59Z"),
            "границы campaign",
        )
        for name, mutate, pattern in cases:
            with self.subTest(case=name):
                document = pilot_document()
                mutate(document)
                with self.assertRaisesRegex(ValueError, pattern):
                    evaluate_pilot(document)

    def test_invalid_coverage_is_rejected(self) -> None:
        cases = [
            ("too many received", lambda r: r.update(received_sweeps=101), "не может превышать"),
            ("zero expected", lambda r: r.update(expected_sweeps=0), ">= 1"),
            ("negative revisit", lambda r: r.update(revisit_seconds=[1, -1]), ">= 0"),
            ("unknown sensor", lambda r: r.update(sensor_id="sensor-x"), "не объявлен"),
            ("unknown field", lambda r: r.update(extra=1), "неизвестные поля"),
        ]
        for name, mutate, pattern in cases:
            with self.subTest(case=name):
                document = pilot_document()
                mutate(document["coverage"][0])
                with self.assertRaisesRegex(ValueError, pattern):
                    evaluate_pilot(document)
        document = pilot_document()
        document["coverage"].append(copy.deepcopy(document["coverage"][0]))
        with self.assertRaisesRegex(ValueError, "повторная запись"):
            evaluate_pilot(document)

    def test_hardware_validation_requires_hardware_execution(self) -> None:
        document = pilot_document()
        document["campaign"]["execution"] = "hardware"
        document["campaign"]["hardware_validation"] = "completed"
        report = evaluate_pilot(document)
        self.assertEqual(report["campaign"]["hardware_validation"], "completed")
        self.assertFalse(any("не выполнена" in item for item in report["limitations"]))


class StrictJsonAndCliTests(unittest.TestCase):
    def test_strict_json_rejects_duplicates_and_non_finite_numbers(self) -> None:
        samples = (
            '{"format":"one","format":"two"}',
            '{"campaign":{"id":"one","id":"two"}}',
            '{"value":NaN}',
            '{"value":Infinity}',
            '{"value":-Infinity}',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            for sample in samples:
                with self.subTest(sample=sample):
                    path.write_text(sample, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_pilot_document(path)
            path.write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "JSON-объект"):
                load_pilot_document(path)

    def test_cli_round_trip_and_input_protection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "campaign.json"
            output = Path(directory) / "report.json"
            original = json.dumps(pilot_document(), ensure_ascii=False)
            source.write_text(original, encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = main(["--input", str(source), "--output", str(output)])
            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["format"], REPORT_FORMAT)
            self.assertEqual(report["totals"]["recall"], 0.5)
            self.assertEqual(source.read_text(encoding="utf-8"), original)

            with redirect_stderr(io.StringIO()) as errors:
                code = main(["--input", str(source), "--output", str(source)])
            self.assertEqual(code, 2)
            self.assertIn("не должен совпадать", errors.getvalue())
            self.assertEqual(source.read_text(encoding="utf-8"), original)

    def test_cli_error_does_not_create_output_and_stdout_is_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "bad.json"
            output = Path(directory) / "report.json"
            source.write_text('{"value":NaN}', encoding="utf-8")
            with redirect_stderr(io.StringIO()):
                code = main(["--input", str(source), "--output", str(output)])
            self.assertEqual(code, 2)
            self.assertFalse(output.exists())

            source.write_text(json.dumps(pilot_document()), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as stdout:
                code = main(["--input", str(source)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout.getvalue())["totals"]["detections"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
