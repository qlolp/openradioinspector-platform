"""Проверки описательного сравнения отчётов пилотной кампании."""

from __future__ import annotations

import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from radioinspector.campaign_comparison import (
    COMPARISON_FORMAT,
    compare_pilot_reports,
    main,
)
from radioinspector.campaign_evaluation import evaluate_pilot
from tests.test_campaign_evaluation import pilot_document


def improved_document() -> dict:
    document = pilot_document()
    document["detections"] = [
        item for item in document["detections"] if item["id"] != "d-false"
    ]
    document["detections"].append({
        "id": "d-recovered",
        "sensor_id": "sensor-b",
        "detected_at": "2026-01-01T01:00:04Z",
        "frequency_hz": 200_000_000,
        "source_ids": ["sweep-0100"],
    })
    return document


class PilotComparisonTests(unittest.TestCase):
    def test_metrics_episode_transitions_and_input_protection(self) -> None:
        baseline_document = pilot_document()
        candidate_document = improved_document()
        baseline_input = evaluate_pilot(baseline_document)
        candidate_input = evaluate_pilot(candidate_document)
        original = copy.deepcopy((baseline_input, candidate_input))

        report = compare_pilot_reports(baseline_input, candidate_input)

        self.assertEqual((baseline_input, candidate_input), original)
        self.assertEqual(report["format"], COMPARISON_FORMAT)
        self.assertEqual(report["format_version"], 1)
        self.assertEqual(report["campaign"]["id"], "city-pilot-1")
        metrics = report["metrics"]
        self.assertEqual(metrics["recall"], {"baseline": 0.5, "candidate": 1, "delta": 0.5})
        self.assertEqual(metrics["detected_episodes"]["delta"], 1)
        self.assertEqual(metrics["missed_episodes"]["delta"], -1)
        self.assertEqual(metrics["false_alarms"]["delta"], -1)
        self.assertEqual(metrics["duplicate_detections"]["delta"], 0)
        self.assertEqual(metrics["detection_delay_median_seconds"]["delta"], 1)
        self.assertEqual(metrics["detection_delay_p95_seconds"]["delta"], 2)
        self.assertAlmostEqual(metrics["detection_evidence_completeness"]["delta"], 1 / 3)
        self.assertEqual(metrics["primary_evidence_completeness"]["delta"], 0)
        self.assertEqual(metrics["coverage_ratio"]["delta"], 0)
        self.assertEqual(report["episodes"], {
            "total": 2,
            "recovered_ids": ["ep-missed"],
            "regressed_ids": [],
            "still_detected_ids": ["ep-burst"],
            "still_missed_ids": [],
        })
        self.assertFalse(any("статистическая значимость подтверждена" in item for item in report["limitations"]))
        self.assertTrue(any("не доказывают статистическую значимость" in item for item in report["limitations"]))
        self.assertTrue(any("не является аппаратной проверкой" in item for item in report["limitations"]))

    def test_reverse_comparison_exposes_regressed_episode(self) -> None:
        baseline = evaluate_pilot(improved_document())
        candidate = evaluate_pilot(pilot_document())
        report = compare_pilot_reports(baseline, candidate)
        self.assertEqual(report["episodes"]["recovered_ids"], [])
        self.assertEqual(report["episodes"]["regressed_ids"], ["ep-missed"])
        self.assertEqual(report["metrics"]["recall"]["delta"], -0.5)
        self.assertEqual(report["metrics"]["false_alarms"]["delta"], 1)

    def test_empty_and_incomplete_metrics_stay_null(self) -> None:
        document = pilot_document()
        document["episodes"] = []
        document["detections"] = []
        document.pop("coverage")
        report = compare_pilot_reports(evaluate_pilot(document), evaluate_pilot(document))
        for key in (
            "recall", "detection_delay_median_seconds", "detection_delay_p95_seconds",
            "detection_delay_max_seconds", "coverage_ratio",
            "detection_evidence_completeness", "primary_evidence_completeness",
        ):
            with self.subTest(metric=key):
                self.assertEqual(
                    report["metrics"][key],
                    {"baseline": None, "candidate": None, "delta": None},
                )
        self.assertEqual(report["episodes"]["total"], 0)

        document = pilot_document()
        document["campaign"]["ground_truth_complete"] = False
        report = compare_pilot_reports(evaluate_pilot(document), evaluate_pilot(document))
        self.assertEqual(report["metrics"]["unmatched_detections"]["baseline"], 1)
        self.assertEqual(report["metrics"]["false_alarms"]["baseline"], 0)
        self.assertTrue(any("изменение unmatched" in item for item in report["limitations"]))

    def test_incompatible_campaigns_and_episode_sets_are_rejected(self) -> None:
        baseline = evaluate_pilot(pilot_document())
        candidate_document = pilot_document()
        candidate_document["campaign"]["id"] = "another-campaign"
        with self.assertRaisesRegex(ValueError, "метаданным campaign"):
            compare_pilot_reports(baseline, evaluate_pilot(candidate_document))

        candidate_document = pilot_document()
        candidate_document["episodes"][1]["id"] = "ep-other"
        with self.assertRaisesRegex(ValueError, "разные наборы ID"):
            compare_pilot_reports(baseline, evaluate_pilot(candidate_document))

    def test_malformed_reports_are_rejected(self) -> None:
        valid = evaluate_pilot(pilot_document())

        def case(mutate, pattern):
            candidate = copy.deepcopy(valid)
            mutate(candidate)
            with self.assertRaisesRegex(ValueError, pattern):
                compare_pilot_reports(valid, candidate)

        case(lambda report: report.update(extra=1), "неизвестные поля")
        case(lambda report: report["totals"].update(recall=1), "не совпадает со счётчиками")
        case(lambda report: report["totals"].update(detections=4), "сумма статусов")
        case(
            lambda report: report["totals"]["detection_delay_seconds"].update(p95=None),
            "непустая сводка",
        )
        case(lambda report: report["coverage"].update(ratio=1), "не совпадает со счётчиками")
        case(lambda report: report["evidence"].update(primary_completeness=0), "не совпадает со счётчиками")
        case(lambda report: report["assignments"][0].update(status="unknown"), "неизвестный статус")
        case(lambda report: report["assignments"][0].update(episode_id="ep-missed"), "detected_episodes|primary|согласован|одновременно")


class PilotComparisonCliTests(unittest.TestCase):
    def test_cli_round_trip_stdout_and_input_protection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            baseline = root / "baseline.json"
            candidate = root / "candidate.json"
            output = root / "comparison.json"
            baseline.write_text(json.dumps(evaluate_pilot(pilot_document())), encoding="utf-8")
            candidate.write_text(json.dumps(evaluate_pilot(improved_document())), encoding="utf-8")
            original = (baseline.read_bytes(), candidate.read_bytes())

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = main([
                    "--baseline", str(baseline), "--candidate", str(candidate),
                    "--output", str(output),
                ])
            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["format"], COMPARISON_FORMAT)
            self.assertEqual(report["episodes"]["recovered_ids"], ["ep-missed"])
            self.assertEqual((baseline.read_bytes(), candidate.read_bytes()), original)

            with redirect_stderr(io.StringIO()) as errors:
                code = main([
                    "--baseline", str(baseline), "--candidate", str(candidate),
                    "--output", str(baseline),
                ])
            self.assertEqual(code, 2)
            self.assertIn("не должен совпадать", errors.getvalue())
            self.assertEqual((baseline.read_bytes(), candidate.read_bytes()), original)

            with redirect_stdout(io.StringIO()) as stdout:
                code = main(["--baseline", str(baseline), "--candidate", str(candidate)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout.getvalue())["format"], COMPARISON_FORMAT)

    def test_cli_error_does_not_create_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            baseline = root / "baseline.json"
            candidate = root / "candidate.json"
            output = root / "comparison.json"
            baseline.write_text(json.dumps(evaluate_pilot(pilot_document())), encoding="utf-8")
            candidate.write_text('{"format":"openradioinspector-pilot-report","format":1}', encoding="utf-8")
            with redirect_stderr(io.StringIO()):
                code = main([
                    "--baseline", str(baseline), "--candidate", str(candidate),
                    "--output", str(output),
                ])
            self.assertEqual(code, 2)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
