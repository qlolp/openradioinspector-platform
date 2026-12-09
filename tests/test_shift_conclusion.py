"""Conclusion over several windows of one session: synthetic data only, no hardware."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import shift_export
from radioinspector.conclusion_export import FORMAT as CONCLUSION_FORMAT, export_json as conclusion_artifact
from radioinspector.contracts import Sweep
from radioinspector.intercept_export import FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, envelope, load_window
from radioinspector.observation_conclusion import LIMITS, build_conclusion, level_limits, render_conclusion
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.shift_conclusion import (
    INCOMPLETE_TEXT, MAX_WINDOWS, METHOD, SELECTION_TEXT, SETTINGS_TEXT, build_shift, render_shift,
)
from radioinspector.shift_export import FORMAT, export_json, export_text, load_shift, main
from radioinspector.sweep_context import calculate_sweep_context
from radioinspector.sweep_intercept import summarize_intercept
from radioinspector.sweep_occupancy import summarize_occupancy
from tests.test_pilot_metrics import (
    PILOT_LEVELS, PILOT_SPECS, at, encode, fixture_envelope, recording, rewritten,
)

THRESHOLD = -80
GRID = [100_000_000, 100_100_000, 100_200_000]
FORBIDDEN = ("гарантирован", "устройств нет", "отсутствуют устройства", "безопасн", " p = ", "p=")


def window(specs, levels, grid=GRID, first=1, session="session", stream="s", settings=None, before=0, name="sweep"):
    """An intercept artifact of sweeps recorded (start, end) after BASE, numbered from ``first``."""
    sweeps = [Sweep.from_dict({
        "id": f"{name}-{number}", "session_id": session, "stream_id": stream,
        "interval": {"started_at": at(*start), "ended_at": at(*end)},
        "frequencies_hz": grid, "levels": row, "level_unit": "dBm", "settings": settings or {"rbw_hz": 10_000},
    }) for number, ((start, end), row) in enumerate(zip(specs, levels), start=first)]
    context = calculate_sweep_context(session, sweeps[0], [], sweeps[1:], before=before, after=len(sweeps) - 1)
    return encode({"format": INTERCEPT_FORMAT, "format_version": 1,
                   "data": dict(context, durations_seconds=[0.125, 1.0],
                                intercept=summarize_intercept(context, [0.125, 1.0]))})


def occupancy(specs, levels, threshold, grid=GRID):
    """An occupancy export of the same kind of sweeps, with the threshold recorded in it."""
    sweeps = [Sweep.from_dict({
        "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
        "interval": {"started_at": at(*start), "ended_at": at(*end)},
        "frequencies_hz": grid, "levels": row, "level_unit": "dBm", "settings": {"rbw_hz": 10_000},
    }) for number, ((start, end), row) in enumerate(zip(specs, levels), start=1)]
    context = calculate_sweep_context("session", sweeps[0], [], sweeps[1:], before=0, after=len(sweeps) - 1)
    context["occupancy"] = summarize_occupancy(context, threshold)
    return encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": context})


# The recording of the pilot tests cut into three windows: two sweeps, one, one.
FIRST = window(PILOT_SPECS[:2], PILOT_LEVELS[:2], first=1)
SECOND = window(PILOT_SPECS[2:3], PILOT_LEVELS[2:3], first=3)
THIRD = window(PILOT_SPECS[3:], PILOT_LEVELS[3:], first=4)
WINDOWS = [FIRST, SECOND, THIRD]
TEXT = "\n".join([
    "Заключение за смену",
    "",
    "Описывает условия наблюдения за период, собранный из окон, и то, что в них зарегистрировано, с границами "
    "этих данных. Это не заключение об отсутствии устройств.",
    "",
    "Условия. Период наблюдения: с 2026-11-08T00:00:00Z по 2026-11-08T00:00:06.500000Z, 6.5 с. Диапазон: "
    "100 МГц–100.2 МГц, 3 частотных отсчёта; уровни в dBm. Период собран из 3 окон: 4 свипа. Сеанс \"session\", "
    "поток \"s\". Настройки свипа одинаковы во всех свипах. Каждая частота сетки измерена по одному разу за свип.",
    "",
    "По порогу -80 dBm (строго выше) зарегистрировано 7 отсчётов из 12 (4 свипа × 3 частотных отсчёта) — в 3 "
    "частотных отсчётах из 3: 100 МГц — 4 из 4, 100.2 МГц — 2 из 4, 100.1 МГц — 1 из 4; превышения есть в 3 окнах "
    "из 3. Наибольший уровень за период: -60 dBm на частоте 100 МГц, свип \"sweep-1\".",
    "",
])


def codes(conclusion):
    return [entry["code"] for entry in conclusion["not_established"]]


def shifts(raws, threshold=THRESHOLD, durations=None):
    return load_shift(raws, threshold, durations)["conclusion"]


class ShiftTests(unittest.TestCase):
    def setUp(self):
        self.windows = [load_window(raw) for raw in WINDOWS]
        self.conclusion = build_shift(self.windows, [THRESHOLD] * 3, [0.125, 1.0])

    def test_the_shift_matches_the_hand_calculation(self):
        conclusion = self.conclusion
        self.assertEqual((conclusion["method"], sorted(conclusion)),
                         (METHOD, ["conditions", "detection_probability", "durations_seconds", "method",
                                   "not_established", "peak", "registered", "timing", "windows"]))
        self.assertEqual(conclusion["conditions"], {
            "started_at": "2026-11-08T00:00:00Z", "ended_at": "2026-11-08T00:00:06.500000Z", "duration_seconds": 6.5,
            "min_hz": 100_000_000, "max_hz": 100_200_000, "points": 3, "level_unit": "dBm", "sweeps": 4,
            "windows": 3, "incomplete_windows": 0, "session_id": "session", "stream_id": "s", "settings_variants": 1,
        })
        # By hand: the carrier is above the threshold in all four sweeps, the packets in two, the sample nobody
        # transmitted in one: 7 of 12, in all three bins, in all three windows.
        self.assertEqual({key: conclusion["registered"][key] for key in (
            "threshold_dbm", "comparison", "exceeding_samples", "sample_count", "bins_with_exceedance", "bins",
            "exceedance_counts")}, {"threshold_dbm": -80.0, "comparison": "strictly_greater", "exceeding_samples": 7,
                                    "sample_count": 4, "bins_with_exceedance": 3, "bins": 3, "exceedance_counts": [4, 1, 2]})
        self.assertEqual([(entry["frequency_hz"], entry["exceeding"], entry["samples"])
                          for entry in conclusion["registered"]["top_bins"]],
                         [(100_000_000, 4, 4), (100_200_000, 2, 4), (100_100_000, 1, 4)])
        self.assertEqual([(entry["anchor_id"], entry["sweeps"], entry["exceeding_samples"], entry["peak_level"])
                          for entry in conclusion["windows"]],
                         [("sweep-1", 2, 3, -60.0), ("sweep-3", 1, 2, -60.0), ("sweep-4", 1, 2, -60.0)])
        self.assertEqual(conclusion["peak"],
                         {"level": -60.0, "frequency_hz": 100_000_000, "offset": 0, "sweep_id": "sweep-1"})
        self.assertIsNone(conclusion["detection_probability"])
        self.assertEqual((conclusion["durations_seconds"], codes(conclusion)),
                         ([0.125, 1.0], ["selection", *(code for code, _ in LIMITS), "identification"]))
        # The conclusion reads the levels: of a window it does not take the words about the intervals.
        self.assertEqual(conclusion["not_established"][2], level_limits("с одним порогом")[1])

    def test_three_windows_say_what_one_window_with_the_same_sweeps_says(self):
        # The three windows together hold the four sweeps of the pilot recording: what is registered and the
        # timing bounds are those of the conclusion over that one window.
        whole = build_conclusion(recording()[1], THRESHOLD)
        self.assertEqual((self.conclusion["registered"], self.conclusion["timing"]),
                         (whole["registered"], whole["timing"]))
        self.assertEqual(render_shift(self.conclusion).split("Границы по времени.")[1].split("\n\nЧто этим")[0],
                         render_conclusion(whole).split("Границы по времени.")[1].split("\n\nЧто этим")[0])

    def test_the_order_of_the_windows_does_not_matter(self):
        backwards = build_shift(self.windows[::-1], [THRESHOLD] * 3, [1.0, 0.125])
        self.assertEqual({key: value for key, value in backwards.items() if key != "windows"},
                         {key: value for key, value in self.conclusion.items() if key != "windows"})
        self.assertEqual([entry["anchor_id"] for entry in backwards["windows"]], ["sweep-4", "sweep-3", "sweep-1"])

    def test_the_time_between_windows_is_blind(self):
        # Ten sweeps of a stream two seconds apart: sweeps 1–3 and 8–10 are taken into windows, the four in
        # between are not. The gap is one cycle of ten seconds inside the period, and nothing of it is guaranteed.
        specs = [((2 * number, 0), (2 * number, 500)) for number in range(10)]
        levels = [[-60.0, -90.0, -90.0]] + [[-90.0, -90.0, -90.0]] * 9
        taken = [load_window(window(specs[part], levels[part], first=start))
                 for part, start in ((slice(0, 3), 1), (slice(7, 10), 8))]
        timing = build_shift(taken, [THRESHOLD] * 2, [1.25])["timing"]
        # By hand: a transmission of 1.25 s is guaranteed in 0.75 s of every cycle, the cycle through the gap
        # included, and the whole gap but the half-second sweep is blind.
        self.assertEqual(timing, {
            "cycle_count": 5, "shortest_covering_seconds": 10.5, "blind_median_seconds": 1.5,
            "blind_max_seconds": 9.5,
            "bounds": [{"seconds": 1.25, "at_least": 5 * 0.75 / 18, "sequential": 5 * 1.25 / 18,
                        "at_most": 5 * 1.75 / 18}],
        })
        # The same six sweeps without the gap: five cycles of two seconds.
        unbroken = build_shift([load_window(window(specs[:6], levels[:6]))], [THRESHOLD], [1.25])["timing"]
        self.assertEqual((unbroken["bounds"], unbroken["blind_max_seconds"]),
                         ([{"seconds": 1.25, "at_least": 0.375, "sequential": 5 * 1.25 / 10, "at_most": 0.875}], 1.5))

    def test_the_windows_must_belong_together(self):
        cases = [
            ("session", window(PILOT_SPECS[2:3], PILOT_LEVELS[2:3], first=3, session="other"), FIRST,
             "Окна принадлежат разным сеансам записи"),
            ("stream", window(PILOT_SPECS[2:3], PILOT_LEVELS[2:3], first=3, stream="t"), FIRST,
             "Окна принадлежат разным потокам записи"),
            ("grid", window(PILOT_SPECS[2:3], PILOT_LEVELS[2:3], first=3,
                            grid=[100_000_000, 100_150_000, 100_200_000]), FIRST, "Окна записаны с разной сеткой частот"),
            ("points", window(PILOT_SPECS[2:3], [[-60.0, -90.0, -70.0, -90.0]], first=3,
                              grid=[100_000_000, 100_100_000, 100_150_000, 100_200_000]), FIRST,
             "Окна записаны с разной сеткой частот"),
            ("unit", window(PILOT_SPECS[2:3], [[-60.0, -90.0, -70.0]], first=3), FIRST, None),
        ]
        for name, other, kept, refusal in cases:
            others = [load_window(other), load_window(kept)]
            if name == "unit":
                others[0]["level_unit"] = "dBµV"
                refusal = "Окна записаны с разными единицами уровня"
            with self.subTest(case=name), self.assertRaises(ValueError) as caught:
                build_shift(others, [THRESHOLD] * 2, [1.0])
            self.assertEqual(str(caught.exception), refusal)
        repeated = [load_window(FIRST), load_window(window(PILOT_SPECS[2:3], PILOT_LEVELS[2:3], first=2))]
        with self.assertRaisesRegex(ValueError, "Окна повторяют одни и те же свипы"):
            build_shift(repeated, [THRESHOLD] * 2, [1.0])
        # A sweep of one window runs while a sweep of another one does: its samples would count twice.
        overlapping = [load_window(FIRST),
                       load_window(window([((0, 200), (0, 700))], [[-90.0, -90.0, -90.0]], first=5))]
        with self.assertRaisesRegex(ValueError, "Свипы окон пересекаются по времени"):
            build_shift(overlapping, [THRESHOLD] * 2, [1.0])
        # A sweep that only touches the end of another one is not inside it.
        touching = [load_window(FIRST),
                    load_window(window([((0, 500), (0, 700))], [[-90.0, -90.0, -90.0]], first=5))]
        self.assertEqual(build_shift(touching, [THRESHOLD] * 2, [1.0])["conditions"]["sweeps"], 3)

    def test_thresholds_and_durations_are_checked(self):
        with self.assertRaisesRegex(ValueError, "Пороги окон различаются: для смены нужен один порог"):
            build_shift(self.windows, [THRESHOLD, -75, THRESHOLD], [1.0])
        with self.assertRaisesRegex(ValueError, "Для заключения за смену нужен порог dBm"):
            build_shift(self.windows, [None, THRESHOLD, THRESHOLD], [1.0])
        for bad in ([], [0.125] * 17, [0.125, 0.125], [0], None):
            with self.subTest(durations=bad), self.assertRaises(ValueError) as caught:
                build_shift(self.windows, [THRESHOLD] * 3, bad)
            self.assertEqual(str(caught.exception),
                             "Из длительностей окон не вышел список для расчёта: задайте длительности ключом --durations")
        for count in (0, MAX_WINDOWS + 1):
            with self.subTest(count=count), self.assertRaises(ValueError) as caught:
                build_shift(self.windows * (count // 3 + 1), [THRESHOLD] * (count + 1), [1.0]) if count else build_shift([], [], [1.0])
            self.assertEqual(str(caught.exception), f"Для заключения за смену нужно от 1 до {MAX_WINDOWS} окон")

    def test_incomplete_windows_and_different_settings_are_limits(self):
        short = window([((3, 0), (4, 0))], [[-60.0, -90.0, -70.0]], first=3, before=1)
        self.assertFalse(load_window(short)["complete"])
        tuned = window(PILOT_SPECS[3:], PILOT_LEVELS[3:], first=4, settings={"rbw_hz": 30_000})
        conclusion = build_shift([load_window(FIRST), load_window(short), load_window(tuned)], [THRESHOLD] * 3, [1.0])
        self.assertEqual(conclusion["conditions"]["incomplete_windows"], 1)
        self.assertEqual(conclusion["conditions"]["settings_variants"], 2)
        self.assertEqual(codes(conclusion)[-2:], ["incomplete_windows", "different_settings"])
        text = render_shift(conclusion)
        self.assertIn("из 3 окон: 4 свипа, неполных окон 1.", text)
        self.assertIn("Настройки свипа различаются: 2 различных набора.", text)
        self.assertIn("- " + INCOMPLETE_TEXT.format(count=1), text)
        self.assertIn("- " + SETTINGS_TEXT.format(count=2), text)
        self.assertIn("- " + SELECTION_TEXT, text)
        self.assertNotIn("incomplete_windows", codes(self.conclusion))
        # Per-sweep metadata keys (sequence, measurement_qualification) must not inflate settings_variants.
        seq_w1 = window(
            PILOT_SPECS[:1],
            PILOT_LEVELS[:1],
            first=1,
            settings={"rbw_hz": 10_000, "sequence": 1, "measurement_qualification": {"status": "supported"}},
        )
        seq_w2 = window(
            PILOT_SPECS[1:2],
            PILOT_LEVELS[1:2],
            first=2,
            settings={"rbw_hz": 10_000, "sequence": 2, "measurement_qualification": {"status": "supported"}},
        )
        seq_shift = build_shift([load_window(seq_w1), load_window(seq_w2)], [THRESHOLD] * 2, [1.0])
        self.assertEqual(seq_shift["conditions"]["settings_variants"], 1)
        self.assertNotIn("different_settings", codes(seq_shift))
        # Five distinct acquisition settings use proper Russian pluralization ("5 различных наборов").
        five_windows = [
            load_window(
                window(
                    [((number * 2, 0), (number * 2, 500))],
                    [[-90.0, -90.0, -90.0]],
                    first=number + 1,
                    settings={"rbw_hz": 10_000 * (number + 1)},
                )
            )
            for number in range(5)
        ]
        five_text = render_shift(build_shift(five_windows, [THRESHOLD] * 5, [1.0]))
        self.assertIn("Настройки свипа различаются: 5 различных наборов.", five_text)
        self.assertIn("Настройки свипа в окнах различаются (5 различных наборов):", five_text)
        # A shift of windows that all share other settings is still a shift of one set of settings.
        other_set = build_shift([load_window(tuned)], [THRESHOLD], [1.0])
        self.assertEqual(other_set["conditions"]["settings_variants"], 1)
        self.assertIn("Настройки свипа одинаковы во всех свипах.", render_shift(other_set))
        self.assertNotIn("different_settings", codes(other_set))

    def test_one_window_and_nothing_registered(self):
        quiet = window([((0, 0), (0, 500))], [[-90.0, -90.0, -90.0]])
        conclusion = build_shift([load_window(quiet)], [THRESHOLD], [1.0])
        self.assertEqual((conclusion["conditions"]["windows"], conclusion["conditions"]["sweeps"]), (1, 1))
        self.assertNotIn("identification", codes(conclusion))
        text = render_shift(conclusion)
        self.assertIn("Период собран из 1 окна: 1 свип.", text)
        self.assertIn("превышений не зарегистрировано: все 3 отсчёта (1 свип × 3 частотных отсчёта) не выше порога. "
                      "Это не означает отсутствия устройств.", text)
        single = build_shift([load_window(window([((0, 0), (0, 500))], [[-90.0, -90.0, -90.0]]))], [THRESHOLD], [1.0])
        self.assertIn("все 3 отсчёта", render_shift(single))
        lone = build_shift([load_window(window([((0, 0), (0, 500))], [[-90.0]], grid=GRID[:1]))], [THRESHOLD], [1.0])
        self.assertIn("превышений не зарегистрировано: единственный отсчёт не выше порога.", render_shift(lone))

    def test_text_claims_nothing_a_shift_does_not_establish(self):
        text = render_shift(self.conclusion)
        self.assertTrue(text.startswith(TEXT), text[:900])
        self.assertIn("\n\nГраницы по времени.\n", text)
        self.assertIn("Слепое время циклов (возврат без времени свипа): медиана 1.5 с, наибольшее 2 с.", text)
        self.assertIn("\n\nЧто этим не доказано.\n- " + SELECTION_TEXT + "\n", text)
        for phrase in FORBIDDEN:
            self.assertNotIn(phrase, text)
        self.assertNotRegex(text, r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
        # An identifier cannot add a line of its own.
        odd = [load_window(window(PILOT_SPECS[2:3], PILOT_LEVELS[2:3], first=3, session="s\n\x1b", name="x\n"))]
        marked = render_shift(build_shift(odd, [THRESHOLD], [1.0]))
        # Identifiers come out as JSON strings: a line feed and an escape as their codes.
        self.assertIn('Сеанс "s\\n\\u001b", поток "s"', marked)
        self.assertIn('свип "x\\n-3"', marked)

    def test_the_conclusion_shares_no_mutable_object_with_the_windows(self):
        snapshot = json.loads(encode(self.conclusion))
        self.windows[0]["items"].clear()
        self.windows[0]["missing"]["before"] = 4
        self.assertEqual(json.loads(encode(self.conclusion)), snapshot)


class ShiftLoadTests(unittest.TestCase):
    def test_artifact_round_trip(self):
        artifact = export_json(WINDOWS, THRESHOLD)
        data = json.loads(artifact)["data"]
        self.assertEqual(list(data), ["windows", "threshold_dbm", "durations_seconds", "conclusion"])
        self.assertEqual(data["windows"], [load_window(raw) for raw in WINDOWS])
        self.assertEqual((data["threshold_dbm"], data["durations_seconds"]), (-80.0, [0.125, 1.0]))
        self.assertEqual(export_json([artifact]), artifact)
        self.assertEqual(load_shift([artifact]), data)
        self.assertEqual(load_shift(WINDOWS, THRESHOLD), data)
        self.assertEqual(load_shift(WINDOWS, THRESHOLD, [1.0, 0.125]),
                         dict(data, durations_seconds=[0.125, 1.0], conclusion=data["conclusion"]))
        from_windows, from_artifact = export_text(WINDOWS, THRESHOLD), export_text([artifact])
        self.assertEqual(from_windows.splitlines()[:-1], TEXT.rstrip("\n").split("\n") + from_windows.splitlines()[len(TEXT.splitlines()):-1])
        self.assertEqual(from_artifact, from_windows)
        digests = "".join(hashlib.sha256(raw).hexdigest() for raw in WINDOWS)
        self.assertEqual(from_windows.splitlines()[-1], "Источник: 3 окна, SHA-256 списка: "
                         + hashlib.sha256(digests.encode("ascii")).hexdigest() + ".")

    def test_the_list_hash_follows_the_order_and_the_bytes(self):
        first = export_text(WINDOWS, THRESHOLD).splitlines()[-1]
        self.assertNotEqual(export_text(WINDOWS[::-1], THRESHOLD).splitlines()[-1], first)
        # The same windows with another key order are other bytes: another list.
        reordered = [json.dumps(json.loads(raw), sort_keys=True).encode("utf-8") for raw in WINDOWS]
        other = export_text(reordered, THRESHOLD).splitlines()
        self.assertNotEqual(other[-1], first)
        self.assertEqual(other[:-1], export_text(WINDOWS, THRESHOLD).splitlines()[:-1])

    def test_recorded_conclusion_is_verified_by_recomputation(self):
        artifact = export_json(WINDOWS, THRESHOLD)

        def count(value):
            value["data"]["conclusion"]["registered"]["exceeding_samples"] = 6

        def windows(value):
            value["data"]["conclusion"]["conditions"]["windows"] = 2

        def limit(value):
            value["data"]["conclusion"]["not_established"].pop()

        def level(value):
            value["data"]["conclusion"]["peak"]["level"] = -50.0

        def durations(value):
            value["data"]["durations_seconds"] = [0.25, 1.0]

        def threshold(value):
            value["data"]["threshold_dbm"] = -75

        for name, mutate in (("count", count), ("windows", windows), ("limit", limit), ("level", level),
                             ("durations", durations), ("threshold", threshold)):
            with self.subTest(case=name):
                for reader in (load_shift, export_text, export_json):
                    with self.assertRaises(ValueError) as caught:
                        reader([rewritten(artifact, mutate)])
                    self.assertEqual(str(caught.exception), "Записанное заключение не совпадает с пересчитанным")

        def sweep(value):
            # The interval of a sweep is edited: the window no longer agrees with its own intercept estimates.
            value["data"]["windows"][0]["items"][1]["interval"]["ended_at"] = at(2, 300)

        with self.assertRaisesRegex(ValueError, "Записанные границы перехвата не совпадают с пересчитанными"):
            load_shift([rewritten(artifact, sweep)])

        def shape(value):
            value["data"].pop("durations_seconds")

        with self.assertRaisesRegex(ValueError, "Некорректный артефакт заключения за смену"):
            load_shift([rewritten(artifact, shape)])
        # Another order of the keys of the file is the same file.
        reordered = json.dumps(json.loads(artifact), ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.assertEqual(load_shift([reordered]), json.loads(artifact)["data"])

    def test_sources_and_their_options(self):
        data = fixture_envelope("sweep-occupancy-v1.json")
        # The fixture is a window of another session: it is read on its own here.
        export = encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data})
        threshold = float(data["occupancy"]["threshold_dbm"])
        with self.assertRaisesRegex(ValueError, "Для экспорта занятости укажите длительности передачи"):
            load_shift([export])
        alone = load_shift([export], None, [1.0])
        self.assertEqual((alone["threshold_dbm"], alone["durations_seconds"]), (threshold, [1.0]))
        self.assertEqual(alone["conclusion"]["registered"]["exceeding_samples"],
                         sum(data["occupancy"]["exceedance_counts"]))
        self.assertEqual(alone["windows"][0]["durations_seconds"], [1.0])
        # The same threshold named again is accepted; another one is refused.
        self.assertEqual(load_shift([export], threshold, [1.0]), alone)
        with self.assertRaisesRegex(ValueError, "Порог выгрузки занятости отличается от заданного ключом --threshold"):
            load_shift([export], -80, [1.0])
        # An artifact of a window's conclusion is a window with its threshold and durations.
        one = conclusion_artifact(THIRD, None, THRESHOLD)
        self.assertEqual(load_shift([one])["conclusion"], shifts([THIRD], THRESHOLD, [0.125, 1.0]))
        self.assertEqual(load_shift([one])["windows"][0], load_window(THIRD))
        with self.assertRaisesRegex(ValueError, "Порог артефакта заключения отличается от заданного ключом --threshold"):
            load_shift([one], THRESHOLD + 5)
        # An intercept artifact needs the threshold; a conclusion without one is refused by the shift.
        with self.assertRaisesRegex(ValueError, "Для заключения за смену нужен порог dBm"):
            load_shift([FIRST])
        without = conclusion_artifact(FIRST, None, None)
        with self.assertRaisesRegex(ValueError, "Для заключения за смену нужен порог dBm"):
            load_shift([without])
        mixed = load_shift([FIRST, SECOND, one], THRESHOLD)
        self.assertEqual([entry["anchor_id"] for entry in mixed["conclusion"]["windows"]], ["sweep-1", "sweep-3", "sweep-4"])
        self.assertEqual(mixed["conclusion"], shifts(WINDOWS, THRESHOLD, [0.125, 1.0]))
        # The same window twice — once as it was and once as the conclusion of it — is the same sweeps twice.
        twice = conclusion_artifact(FIRST, None, THRESHOLD)
        with self.assertRaisesRegex(ValueError, "Окна повторяют одни и те же свипы"):
            load_shift([FIRST, twice], THRESHOLD)
        overlapping = window([((0, 200), (0, 700))], [[-90.0, -90.0, -90.0]], first=5)
        with self.assertRaisesRegex(ValueError, "Свипы окон пересекаются по времени"):
            load_shift([FIRST, overlapping], THRESHOLD)

    def test_durations_of_the_shift(self):
        # Without durations of its own the shift takes the distinct durations its windows carry.
        own = window([((0, 0), (0, 500))], [[-90.0, -90.0, -90.0]])
        other = json.loads(window([((2, 0), (2, 500))], [[-90.0, -90.0, -90.0]], first=2))
        other["data"]["durations_seconds"] = [0.5, 1.0]
        other["data"]["intercept"] = summarize_intercept({key: value for key, value in other["data"].items()
                                                          if key not in ("durations_seconds", "intercept")}, [0.5, 1.0])
        loaded = load_shift([own, encode(other)], THRESHOLD)
        self.assertEqual(loaded["durations_seconds"], [0.125, 0.5, 1.0])
        self.assertEqual([row["seconds"] for row in loaded["conclusion"]["timing"]["bounds"]], [0.125, 0.5, 1.0])
        # Seventeen distinct durations do not fit the list the timing takes.
        many = []
        for number in range(17):
            value = json.loads(window([((number * 10, 0), (number * 10, 500))], [[-90.0, -90.0, -90.0]],
                                      first=number + 1))
            value["data"]["durations_seconds"] = [number + 0.5]
            value["data"]["intercept"] = summarize_intercept(
                {key: entry for key, entry in value["data"].items() if key not in ("durations_seconds", "intercept")},
                [number + 0.5])
            many.append(encode(value))
        with self.assertRaises(ValueError) as caught:
            load_shift(many, THRESHOLD)
        self.assertEqual(str(caught.exception),
                         "Из длительностей окон не вышел список для расчёта: задайте длительности ключом --durations")
        # Named durations are honoured over the carried ones.
        self.assertEqual(load_shift(many, THRESHOLD, [0.5])["durations_seconds"], [0.5])

    def test_other_envelopes_are_refused_in_one_russian_line(self):
        pilot = encode({"format": "openradioinspector-pilot-result", "format_version": 1, "data": {}})
        for raws in ([], [b""], [b"[]"], [b"\xff"], [pilot], [FIRST, b"{"],
                     [encode({"format": FORMAT, "format_version": 2, "data": {}})],
                     [encode({"format": FORMAT, "format_version": 1, "data": {"windows": 1}})],
                     [encode({"format": FORMAT, "format_version": 1, "data": {"windows": [], "threshold_dbm": -80,
                                                                            "durations_seconds": [1.0], "conclusion": {}}})]):
            with self.subTest(raws=raws[:1]):
                for reader in (lambda: load_shift(raws), lambda: export_text(raws, THRESHOLD),
                               lambda: export_json(raws, THRESHOLD)):
                    with self.assertRaises(ValueError) as caught:
                        reader()
                    message = str(caught.exception)
                    self.assertRegex(message, "[А-Яа-яЁё]")
                    self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
                    self.assertNotRegex(message, r"[\x00-\x1f\x7f-\x9f]")
        with self.assertRaisesRegex(ValueError, "Нужны окна: выгрузка занятости, артефакт границ перехвата или "
                                                "артефакт заключения"):
            load_shift([pilot], THRESHOLD)
        # A shift artifact takes no options.
        artifact = export_json(WINDOWS, THRESHOLD)
        for options in ((THRESHOLD, None), (None, [1.0])):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "Артефакт заключения за смену уже "
                                                    "содержит порог и длительности, повторно их задавать не нужно"):
                load_shift([artifact], *options)
        with self.assertRaises(ValueError) as caught:
            load_shift([b" " * (2_100_000 + 1)], THRESHOLD)
        self.assertEqual(str(caught.exception), "Файл превышает 2 100 000 байт")
        with self.assertRaisesRegex(ValueError, f"Для заключения за смену нужно от 1 до {MAX_WINDOWS} окон"):
            load_shift([FIRST] * (MAX_WINDOWS + 1), THRESHOLD)

    def test_json_that_could_not_be_read_back_is_refused(self):
        with patch.object(shift_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
            export_json(WINDOWS, THRESHOLD)
        self.assertEqual(str(caught.exception), "JSON превышает 2 100 000 байт; сохраните текст или возьмите меньше окон")


class ShiftCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for number, raw in enumerate(WINDOWS, start=1):
            (self.root / f"window-{number}.json").write_bytes(raw)
        self.names = [str(self.root / f"window-{number}.json") for number in (1, 2, 3)]
        self.errors = io.StringIO()

    def run_command(self, *arguments):
        with patch("sys.stderr", self.errors):
            code = main([*self.names, *arguments])
        message = self.errors.getvalue()
        self.errors.seek(0)
        self.errors.truncate(0)
        return code, message

    def test_text_is_written_by_default_and_json_with_the_option(self):
        target = self.root / "shift.txt"
        code, error = self.run_command("--threshold", "-80", "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), export_text(WINDOWS, -80.0).encode("utf-8"))
        artifact = self.root / "shift.json"
        code, error = self.run_command("--threshold", "-80", "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), export_json(WINDOWS, -80.0))
        check = self.root / "check.txt"
        with patch("sys.stderr", self.errors):
            code = main([str(artifact), "--output", str(check)])
        self.assertEqual((code, self.errors.getvalue()), (0, ""))
        self.assertEqual(check.read_bytes(), target.read_bytes())

    def test_refusals_of_the_command(self):
        target = self.root / "shift.txt"
        code, error = self.run_command("--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Для заключения за смену нужен порог dBm\n"))
        code, error = self.run_command("--threshold", "abc", "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Порог задаётся одним числом в dBm\n"))
        code, error = self.run_command("--threshold", "-80", "--durations", "1;2", "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Длительности задаются числами в секундах через запятую\n"))
        code, error = self.run_command("--threshold", "-80", "--durations", "1,1", "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Из длительностей окон не вышел список для расчёта: "
                                            "задайте длительности ключом --durations\n"))
        self.assertFalse(target.exists())

    def test_an_existing_output_is_never_replaced_and_a_failed_write_leaves_nothing(self):
        target = self.root / "shift.txt"
        target.write_text("хранится", encoding="utf-8")
        arguments = ("--threshold", "-80", "--output", str(target))
        code, error = self.run_command(*arguments)
        self.assertEqual(code, 2)
        self.assertEqual(error, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие файлы "
                                "не заменяются\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "хранится")
        target.unlink()
        for name in ("os.link", "os.fsync"):
            with self.subTest(name=name), patch(f"radioinspector.shift_export.{name}", side_effect=OSError(name)):
                code, error = self.run_command(*arguments)
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith("Ошибка экспорта: "), error)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         ["window-1.json", "window-2.json", "window-3.json"])


if __name__ == "__main__":
    unittest.main()
