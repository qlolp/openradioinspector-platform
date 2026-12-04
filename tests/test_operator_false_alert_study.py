"""Verify the seeded false-alert cohort and its rate accounting."""

import unittest

from tools.operator_false_alert_study import (
    SCENE_COUNT, build_scene, poisson_rate, usable_exposure_ms,
)


class FalseAlertStudyTests(unittest.TestCase):
    def test_poisson_bound_zero_events_matches_exact_one_sided_upper_limit(self):
        three_hours = 3 * 3_600_000
        result = poisson_rate(0, three_hours)
        self.assertEqual(result["false_per_hour"], 0)
        self.assertAlmostEqual(result["upper_95_per_hour"], 0.9985774245, places=9)
        self.assertAlmostEqual(poisson_rate(1, 3_600_000)["upper_95_per_hour"],
                               4.7438645184, places=9)
        with self.assertRaises(ValueError):
            poisson_rate(0, 0)

    def test_counts_joint_covered_negative_time_even_if_truth_overlaps_a_gap(self):
        coverage = {100: [(0, 10), (20, 30)]}
        labels = [
            {"hz": 100, "start_ms": 0, "end_ms": 5, "kind": "quiet"},
            {"hz": 100, "start_ms": 5, "end_ms": 6, "kind": "artifact"},
            {"hz": 100, "start_ms": 6, "end_ms": 25, "kind": "interference"},
            {"hz": 100, "start_ms": 25, "end_ms": 28, "kind": "quiet"},
            {"hz": 100, "start_ms": 28, "end_ms": 30, "kind": "known"},
        ]
        self.assertEqual(usable_exposure_ms(coverage, labels), 9)

    def test_fixed_seed_distinct_independent_scenes_have_the_required_exposure(self):
        first = build_scene(1)
        self.assertEqual(first, build_scene(1))
        self.assertNotEqual(first["archive"], build_scene(2)["archive"])
        self.assertEqual(first["session"]["metadata"]["replay"], True)
        self.assertEqual(first["session"]["metadata"]["duty_plan"], "crosscheck")
        self.assertTrue(all(stream.get("port") is None for stream in first["session"]["streams"]))
        scenes = [build_scene(number) for number in range(1, SCENE_COUNT + 1)]
        self.assertGreaterEqual(sum(scene["negative_ms"] for scene in scenes), 3 * 3_600_000)
        self.assertEqual(len({scene["epoch"] for scene in scenes}), SCENE_COUNT)
        self.assertTrue(all(scene["packet"]["coverage_by_source"]["rf"] for scene in scenes))
