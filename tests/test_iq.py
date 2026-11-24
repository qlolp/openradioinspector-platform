"""Independent capture-budget fixtures for operator-supplied IQ profiles."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout

from radioinspector.cli import main
from radioinspector.iq import IqRequirement, plan_iq_analysis, requirements_for


class TestIqPlan(unittest.TestCase):
    def setUp(self):
        self.short = IqRequirement("short", 96000, 0.25)
        self.long = IqRequirement("long", 48000, 2)
        self.profiles = [self.short, self.long]

    def test_combined_budget_uses_fastest_rate_and_longest_time(self):
        plan = plan_iq_analysis(self.profiles, 192000, 192000)
        self.assertEqual(plan.required_words, 192000)
        self.assertEqual(plan.allowed_standards, ["short", "long"])

    def test_memory_limit_per_profile(self):
        plan = plan_iq_analysis(self.profiles, 192000, 48000)
        self.assertEqual(plan.allowed_duration_s, 0.5)
        self.assertEqual(plan.allowed_standards, ["short"])
        self.assertTrue(plan.standards[1].reason)

    def test_native_rate_consumes_memory_faster(self):
        plan = plan_iq_analysis(self.profiles, 192000, 48000, resample=False)
        self.assertEqual(plan.allowed_duration_s, 0.25)
        self.assertEqual(plan.allowed_standards, ["short"])

    def test_insufficient_rate_cannot_run_combined_plan(self):
        plan = plan_iq_analysis(self.profiles, 12000, 192000)
        self.assertFalse(plan.possible)
        self.assertEqual(plan.allowed_standards, [])
        self.assertTrue(all(v.reason for v in plan.standards))

    def test_unconfigured_names_have_no_implied_decoder_profile(self):
        self.assertEqual(requirements_for(["DMR"]), [])
        self.assertFalse(plan_iq_analysis([], 96000, 24000).possible)
        self.assertEqual(requirements_for(["SHORT"], self.profiles), [self.short])

    def test_received_names_alone_do_not_assert_feasibility(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["iq", "--standards", "DECT"]), 1)

    def test_cli_default_selects_supplied_profiles_and_filter_is_explicit(self):
        args = ["iq", "--profile", "short", "96000", ".25", "--profile", "long", "48000", "2",
                "--rate", "192000", "--memory", "48000", "--json"]
        for extra, wanted in [([], ["short", "long"]), (["--standards", "SHORT"], ["short"])]:
            with self.subTest(extra=extra), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(args + extra), 0)
                self.assertEqual([r["standard"] for r in json.loads(output.getvalue())["standards"]], wanted)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(args + ["--standards", "short,unknown"]), 1)

    def test_cli_rejects_invalid_and_duplicate_profiles(self):
        for args in [["--profile", "bad", "nan", "1"], ["--profile", "bad", "1", "-1"],
                     ["--profile", "x", "1", "1", "--profile", "X", "2", "2"],
                     ["--profile", "x", "1", "1", "--rate", "inf"]]:
            with self.subTest(args=args), redirect_stdout(io.StringIO()):
                self.assertEqual(main(["iq", *args]), 1)
