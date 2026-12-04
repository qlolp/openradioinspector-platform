import unittest

from tools.room_survey_study import score


def interval(start, end):
    return {
        key: f"2026-01-01T00:00:{second:02}Z"
        for key, second in (("started_at", start), ("ended_at", end))
    }


class RoomStudyTests(unittest.TestCase):
    def setUp(self):
        rows = [
            {"id": str(i), "stream_id": "tiny", "interval": interval(t, t + 1)}
            for i, t in enumerate([1, 10, 20])
        ]
        episode = {
            "frequency_hz": 100,
            "first_source": "0",
            "hits": [
                ["0", ["robust-city-v1"]],
                ["1", ["persistent-shadow"]],
                ["2", ["robust-city-v1"]],
            ],
        }
        self.export = {
            "report": {
                "schema_version": 1,
                "method_version": "room-survey-v1",
                "current": {"id": "C", "originals": [rows]},
                "reference": {"id": "R"},
                "streams": [
                    {
                        "current_stream": "tiny",
                        "grids": [{"fingerprint": "a", "episodes": [episode]}],
                    }
                ],
            }
        }
        self.truth = {
            "current_session_id": "C",
            "reference_session_id": "R",
            "activations": [
                {"id": "gap", "frequency_hz": 100, "covered": False, **interval(4, 6)},
                {
                    "id": "weak",
                    "frequency_hz": 100,
                    "covered": True,
                    **interval(10, 12),
                },
            ],
        }

    def test_intervals_are_matched_to_original_hits_and_methods(self):
        result = score(self.export, self.truth)
        self.assertEqual(result["standard"]["detected"], 0)
        self.assertEqual(result["with_shadow"]["unconditional_recall"], 0.5)
        self.assertEqual(result["with_shadow"]["covered_recall"], 1)
        self.assertEqual(
            result["with_shadow"]["activations"][1]["first_evidence_seconds"], 1
        )
        self.assertIsNone(
            result["with_shadow"]["false_stream_episodes_per_survey_hour"]
        )
        self.assertNotIn("exposure_rate", result["standard"])

    def test_only_qualified_negative_dwell_enters_exposure_rate(self):
        self.truth["negative_exposure"] = [
            {"stream_id": "tiny", "frequency_hz": 100, **interval(19, 22)}
        ]
        rate = score(self.export, self.truth)["with_shadow"]["exposure_rate"]
        self.assertEqual(rate["false_alarms"], 1)
        self.assertAlmostEqual(rate["exposure_hours"], 3 / 3600)
        self.truth["negative_exposure"][0].update(interval(25, 28))
        self.assertEqual(
            score(self.export, self.truth)["standard"]["exposure_rate"]["false_alarms"],
            0,
        )

    def test_survey_rate_requires_adjudication_of_each_unmatched_episode(self):
        self.truth.update(complete_negative_review=True, survey_seconds=3600)
        self.assertIsNone(
            score(self.export, self.truth)["standard"][
                "false_stream_episodes_per_survey_hour"
            ]
        )
        case = {
            "stream_id": "tiny",
            "fingerprint": "a",
            "frequency_hz": 100,
            "first_source": "0",
            "outcome": "other_emitter",
        }
        self.truth["reviewed_episodes"] = [case]
        self.assertEqual(
            score(self.export, self.truth)["standard"][
                "false_stream_episodes_per_survey_hour"
            ],
            0,
        )
        case["outcome"] = "false"
        self.assertEqual(
            score(self.export, self.truth)["standard"][
                "false_stream_episodes_per_survey_hour"
            ],
            1,
        )

    def test_conflicting_negative_intervals_are_rejected(self):
        negative = {"stream_id": "tiny", "frequency_hz": 100, **interval(19, 22)}
        self.truth["negative_exposure"] = [negative, negative]
        with self.assertRaisesRegex(ValueError, "overlapping"):
            score(self.export, self.truth)
        self.truth["negative_exposure"] = [{**negative, **interval(11, 13)}]
        with self.assertRaisesRegex(ValueError, "activation"):
            score(self.export, self.truth)
