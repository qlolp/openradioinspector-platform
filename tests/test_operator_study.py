"""Study scoring and replay checks on independently labeled cases."""

import unittest

from tools.operator_study import score_operator_trials, score_shift, summarize_scenes, validate_split


def operator_trials(current=100, prototype=70):
    rows = []
    assignments = ("CA PB", "CB PA", "PA CB", "PB CA", "CA PB",
                   "CB PA", "PA CB", "PB CA", "CA PB", "PB CA")
    for idx, order in enumerate(assignments, 1):
        for run_number, key in enumerate(order.split(), 1):
            rows.append({
                "participant": f"p{idx}", "cohort": "novice" if idx <= 5 else "experienced",
                "period": run_number, "interface": {"C": "current", "P": "prototype"}[key[0]],
                "case": key[1], "outcome": "timeout" if idx == 5 and key[0] == "P" else "correct",
                "elapsed_seconds": current if key[0] == "C" else prototype,
            })
    return rows


class OperatorStudyTests(unittest.TestCase):
    def test_recall_uses_eligible_truth_and_reports_every_kind_of_error(self):
        truth = [
            {"id": "short", "kind": "interference", "hz": 100, "start_ms": 40, "end_ms": 70},
            {"id": "between", "kind": "interference", "hz": 100, "start_ms": 100, "end_ms": 150},
            {"id": "weak-missed", "kind": "interference", "hz": 100, "start_ms": 220, "end_ms": 240},
            {"id": "real", "kind": "known", "hz": 100, "start_ms": 250, "end_ms": 280},
            {"id": "spike", "kind": "artifact", "hz": 100, "start_ms": 290, "end_ms": 340},
            {"id": "quiet", "kind": "quiet", "hz": 100, "start_ms": 340, "end_ms": 370},
        ]
        coverage = [
            {"hz": 100, "start_ms": 40, "end_ms": 60},
            {"hz": 100, "start_ms": 55, "end_ms": 70},
            {"hz": 100, "start_ms": 200, "end_ms": 400},
            {"hz": 200, "start_ms": 200, "end_ms": 250},
        ]
        rows = [
            {"hz": 100, "at_ms": at, "source_start_ms": at - 10,
             "source_end_ms": at, "baseline": True, "corroborated": both, "http_ms": 2}
            for at, both in [(60, True), (270, False), (310, False), (320, False),
                             (330, False), (360, False), (390, True)]
        ]
        result = score_shift({"shift_id": "hold-1", "plan": "crosscheck", "coverage": coverage,
                              "truth": truth, "rows": rows, "episode_gap_ms": 20})
        self.assertEqual(result["covered_ms"], 230)
        self.assertEqual(result["coverage_by_hz_ms"], {100: 230, 200: 50})
        self.assertEqual(result["unlabeled_coverage_by_hz_ms"], {100: 70, 200: 50})
        self.assertEqual(result["eligible_interference"], 2)
        self.assertEqual(result["interference_events"], 3)
        self.assertEqual(result["between_visits"], 1)
        base = result["modes"]["baseline"]
        comparison = result["modes"]["corroborated"]
        self.assertEqual(base["recall"], 0.5)
        self.assertEqual(base["false_alarms"], 2)
        self.assertAlmostEqual(base["false_per_covered_hour"], 2 * 3_600_000 / 230)
        self.assertEqual(base["real_signals_mislabeled"], 1)
        self.assertEqual(base["unknown_alerts"], 1)
        self.assertEqual(base["latency"]["p95_ms"], 20)
        self.assertEqual(comparison["false_alarms"], 0)
        self.assertEqual(comparison["recall"], 0.5)
        self.assertEqual(base["indeterminate_reasons"], ["unknown_alerts", "incomplete_ground_truth"])

    def test_shared_measured_exposure_and_independent_visibility_have_separate_denominators(self):
        events = [(10, 15, "two-visible", ["tiny", "rf"]), (30, 35, "one-visible", ["tiny"]),
                  (50, 55, "primary-only-window", ["tiny", "rf"]), (70, 75, "no-visit", ["tiny", "rf"])]
        truth = [{"hz": 100, "start_ms": start, "end_ms": end, "id": identifier,
                  "kind": "interference", "visible_on": roles}
                 for start, end, identifier, roles in events]
        primary = [{"hz": 100, "start_ms": start, "end_ms": end} for start, end, _, _ in events[:3]]
        partner = [{"hz": 100, "start_ms": 9, "end_ms": 38}]
        rows = [{"hz": 100, "at_ms": end + 1, "source_start_ms": start, "source_end_ms": end,
                 "baseline": True, "corroborated": identifier == "two-visible", "http_ms": 1}
                for start, end, identifier, _ in events[:3]]
        result = score_shift({"shift_id": "joint", "plan": "crosscheck", "coverage": primary,
                              "coverage_by_source": {"tiny": primary, "rf": partner},
                              "truth": truth, "rows": rows, "episode_gap_ms": 5})
        recalls = result["recall_populations"]["corroborated"]
        self.assertEqual(recalls["all_positive"], {"detected": 1, "total": 4, "recall": 0.25})
        self.assertEqual(recalls["primary_measured"], {"detected": 1, "total": 3, "recall": 1 / 3})
        self.assertEqual(recalls["both_measured"], {"detected": 1, "total": 2, "recall": 0.5})
        self.assertEqual(recalls["both_measured_and_visible"], {"detected": 1, "total": 1, "recall": 1.0})
        self.assertEqual(result["shared_coverage_ms"], 10)
        self.assertFalse(result["truth_by_id"]["one-visible"]["dual_visible"])
        summarized = summarize_scenes([result])["crosscheck"]["corroborated"]
        self.assertEqual(summarized["both_measured"]["scenes_meeting_90pct"], 0)
        self.assertEqual(summarized["both_measured_and_visible"]["scenes_meeting_90pct"], 1)
        lo, hi = summarized["both_measured_and_visible"]["scene_pass_95pct_wilson"]
        self.assertAlmostEqual(lo, 0.2065, places=4)
        self.assertEqual(hi, 1.0)

    def test_uses_single_event_crossing_the_quiet_boundary(self):
        result = score_shift({
            "shift_id": "hold-1", "plan": "crosscheck",
            "coverage": [{"hz": 100, "start_ms": 10, "end_ms": 90}],
            "truth": [{"id": "quiet-a", "kind": "quiet", "hz": 100, "start_ms": 10, "end_ms": 35},
                      {"id": "brief-artifact", "kind": "artifact", "hz": 100, "start_ms": 35, "end_ms": 37},
                      {"id": "quiet-b", "kind": "quiet", "hz": 100, "start_ms": 37, "end_ms": 90}],
            "rows": [{"hz": 100, "at_ms": 44, "source_start_ms": 29, "source_end_ms": 41,
                      "baseline": True, "corroborated": False, "http_ms": 1}],
            "episode_gap_ms": 20,
        })
        self.assertEqual(result["modes"]["baseline"]["false_alarms"], 1)
        self.assertEqual(result["episodes"][0]["truth_id"], "brief-artifact")

    def test_assigns_no_detection_to_a_between_visits_signal(self):
        result = score_shift({
            "shift_id": "hold-1", "plan": "crosscheck",
            "coverage": [{"hz": 100, "start_ms": 70, "end_ms": 100}],
            "truth": [{"id": "miss", "kind": "interference", "hz": 100,
                       "start_ms": 10, "end_ms": 20}],
            "rows": [{"hz": 100, "at_ms": 90, "source_start_ms": 80, "source_end_ms": 90,
                      "baseline": True, "corroborated": False, "http_ms": 1}],
            "episode_gap_ms": 20,
        })
        self.assertEqual(result["between_visits"], 1)
        self.assertEqual(result["modes"]["baseline"]["detected"], 0)
        self.assertIsNone(result["modes"]["baseline"]["recall"])

    def test_duplicate_shift_cannot_leak_into_holdout(self):
        validate_split({"calibration": ["c1", "c2"], "evaluation": ["e1", "e2"]})
        with self.assertRaisesRegex(ValueError, "distinct shift"):
            validate_split({"calibration": ["shift"], "evaluation": ["shift"]})

    def test_operator_duration_is_inclusive_at_600_and_rejects_overtime(self):
        result = score_operator_trials(operator_trials(600, 420))
        self.assertTrue(result["passes_novice_gate"])
        self.assertEqual(result["trial_limit_seconds"], 600)
        for current, proto in ((600.00001, 420), (600, 600.00001), (1_200, 800)):
            with self.subTest(current=current, prototype=proto):
                with self.assertRaisesRegex(ValueError, "600 seconds"):
                    score_operator_trials(operator_trials(current, proto))

    def test_predeclared_time_gate_counts_failures_and_requires_complete_crossover(self):
        rows = operator_trials()
        result = score_operator_trials(rows)
        self.assertEqual(result["novices_30pct_faster"], 4)
        self.assertEqual(result["pairs_by_cohort"], {"novice": 5, "experienced": 5})
        self.assertEqual(result["outcomes_by_interface"]["prototype"], {"correct": 9, "timeout": 1})
        self.assertTrue(result["passes_novice_gate"])
        self.assertEqual(result["by_cohort"]["novice"]["time_to_correct_seconds"]["prototype"],
                         {"n": 4, "median": 70.0, "p95": 70})
        with self.assertRaisesRegex(ValueError, "paired trials"):
            score_operator_trials(rows[:-1])
