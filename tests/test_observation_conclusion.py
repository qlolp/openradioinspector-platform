"""A conclusion for one observed sweep window and its verified export: synthetic data only, no hardware."""
import copy
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR
from fractions import Fraction
import hashlib
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import conclusion_export
from radioinspector.conclusion_export import FORMAT, export_json, export_text, load_conclusion, main, parse_threshold
from radioinspector.contracts import Sweep, to_primitive
from radioinspector.intercept_export import FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, load_window
from radioinspector.observation_conclusion import (
    IDENTIFICATION_TEXT, LIMITS, MAX_TOP_BINS, METHOD, build_conclusion, level_limits, render_conclusion,
)
from radioinspector.report_text import MAX_SHOWN_ID_CHARS, decimal_text, frequency_text, percent_text
from radioinspector.occupancy_export import MAX_ARTIFACT_BYTES, MAX_MESSAGE_CHARS
from radioinspector.sweep_context import calculate_sweep_context
from radioinspector.sweep_intercept import summarize_intercept
from radioinspector.sweep_occupancy import summarize_occupancy


FIXTURES = Path(__file__).parent / "fixtures"
BASE = datetime(2026, 11, 8, tzinfo=timezone.utc)
GRID = [100_000_000, 100_100_000, 100_200_000]
# (start, end) milliseconds after BASE and the dBm levels of each sweep: the window of the intercept
# estimates, calculated by hand there. The third sweep is the anchor.
MODEL_WINDOW = [(0, 500), (2000, 2250), (3000, 4000), (6000, 6500)]
MODEL_LEVELS = [[-85.5, -72.25, -90.0], [-84.0, -73.5, -91.25], [-86.25, -71.0, -89.5], [-85.0, -72.5, -90.75]]
DURATIONS = [0.125, 1, 2.5, 5]
# By hand. The cycles are 2, 1 and 3 s long, the sweeps before their ends last 0.5, 0.25 and 1.0 s.
LOWER = [0, 1.25 / 6, 5 / 6, 1]
SEQUENTIAL = [0.375 / 6, 0.5, 5.5 / 6, 1]
UPPER = [2.125 / 6, 0.75, 1, 1]
MODEL_TEXT = "\n".join([
    "Заключение по окну наблюдения",
    "",
    "Описывает условия наблюдения и то, что в них зарегистрировано, с границами этих данных. "
    "Это не заключение об отсутствии устройств.",
    "",
    "Условия. Период наблюдения: с 2026-11-08T00:00:00Z по 2026-11-08T00:00:06.500000Z, 6.5 с. "
    "Диапазон: 100 МГц–100.2 МГц, 3 частотных отсчёта; уровни в dBm. В окне 4 свипа вокруг опорного "
    'свипа "sweep-3" сеанса "session", поток "s": запрошено 2 свипа до опорного и 1 свип после '
    "опорного, недостаёт 0 свипов до и 0 свипов после; окно полное. Настройки опорного свипа: "
    '{"rbw_hz": 10000, "sequence": 3}. Каждая частота сетки измерена по одному разу за свип.',
    "",
    "По порогу -75 dBm (строго выше) зарегистрировано 4 отсчёта из 12 (4 свипа × 3 частотных отсчёта) — "
    'в 1 частотном отсчёте из 3: 100.1 МГц — 4 из 4. Наибольший уровень в окне: -71 dBm на частоте '
    '100.1 МГц, свип "sweep-3".',
    "",
    "Границы по времени.",
    "Для непрерывной передачи на одной частоте сетки, которая начинается в случайный момент времени, — при "
    "какой доле моментов начала передача совпадает по времени с отсчётом своей частоты. Нижняя граница "
    "верна при любом порядке обзора, верхняя — если весь свип считать временем на частоте.",
    "- длительность 0.125 с — не менее чем при 0 %, не более чем при 35.42 %;",
    "- длительность 1 с — не менее чем при 20.83 %, не более чем при 75 %;",
    "- длительность 2.5 с — не менее чем при 83.33 %, не более чем при 100 %;",
    "- длительность 5 с — ровно при 100 %.",
    "Передача длительностью не менее 3.5 с совпадает с отсчётом при любом моменте начала; передача короче "
    "могла пройти между отсчётами.",
    "Слепое время циклов (возврат без времени свипа): медиана 1.5 с, наибольшее 2 с.",
    "Совпадение по времени с отсчётом не означает обнаружения: оно зависит от уровня сигнала и детектора.",
    "",
    "Что этим не доказано.",
    "- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, "
    "оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.",
    "- Вероятность обнаружения не оценивалась: расчёт использует только интервалы свипов, без уровня "
    "сигнала, отношения сигнал/шум и детектора.",
    "- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, "
    "недостаточного динамического диапазона или сильного соседнего сигнала.",
    "- Оценки даны для одной частоты сетки: время на частоте, скачки частоты и сигналы шире шага сетки "
    "не моделировались.",
    "- " + IDENTIFICATION_TEXT,
    "",
])
# No text of a conclusion may promise what a window does not establish.
FORBIDDEN = (
    "устройств нет", "устройства отсутствуют", "отсутствие устройств подтвержд", "чистая эталонная",
    "обнаружены все", "безопасн", "гарантирован", "будет обнаружена", "будут обнаружены", " p = ", "p=",
)
REQUIRED = (
    "Это не заключение об отсутствии устройств.",
    "«Не обнаружено» не означает «отсутствует»",
    "Вероятность обнаружения не оценивалась",
)


def window(specs, levels, anchor=0, before=None, after=None, grid=GRID, ids=("session", "s")):
    """Snapshot of sweeps recorded (start, end) milliseconds after BASE; ``anchor`` is the index of the anchor sweep."""
    sweeps = []
    for number, (start, end) in enumerate(specs, start=1):
        sweeps.append(Sweep.from_dict({
            "id": f"sweep-{number}", "session_id": ids[0], "stream_id": ids[1],
            "interval": {"started_at": to_primitive(BASE + timedelta(milliseconds=start)),
                         "ended_at": to_primitive(BASE + timedelta(milliseconds=end))},
            "frequencies_hz": grid, "levels": list(levels[number - 1]),
            "level_unit": "dBm", "settings": {"rbw_hz": 10_000, "sequence": number},
        }))
    before = anchor if before is None else before
    after = len(sweeps) - anchor - 1 if after is None else after
    return calculate_sweep_context(ids[0], sweeps[anchor], sweeps[:anchor], sweeps[anchor + 1:],
                                   before=before, after=after)


def recorded(context, durations=DURATIONS):
    """A window with its durations and estimates, as ``load_window`` returns it."""
    ordered = sorted(float(value) for value in durations)
    return dict(context, durations_seconds=ordered, intercept=summarize_intercept(context, ordered))


def model_window():
    return recorded(window(MODEL_WINDOW, MODEL_LEVELS, anchor=2))


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def rewritten(artifact, mutate):
    """The artifact with its parsed value changed by ``mutate`` and encoded again."""
    value = json.loads(artifact)
    mutate(value)
    return encode(value)


def fixture_data(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


def intercept_artifact(data=None):
    # The test fixtures carry the contract envelope; the commands read the artifact one.
    data = fixture_data("sweep-intercept-v1.json") if data is None else data
    return encode({"format": INTERCEPT_FORMAT, "format_version": 1, "data": data})


def occupancy_export():
    return encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": fixture_data("sweep-occupancy-v1.json")})


def above(window_bytes, threshold):
    """(sweep, bin) samples above the threshold, counted without the modules under test."""
    items = json.loads(window_bytes)["data"]["items"]
    return sum(1 for item in items for level in item["levels"] if level > threshold)


def limits(conclusion):
    return [entry["code"] for entry in conclusion["not_established"]]


class ConclusionTests(unittest.TestCase):
    def test_conditions_name_the_period_the_band_and_the_window(self):
        conclusion = build_conclusion(model_window())
        self.assertEqual(conclusion["method"], METHOD)
        self.assertEqual(conclusion["conditions"], {
            "started_at": "2026-11-08T00:00:00Z", "ended_at": "2026-11-08T00:00:06.500000Z",
            "duration_seconds": 6.5, "min_hz": 100_000_000, "max_hz": 100_200_000, "points": 3,
            "level_unit": "dBm", "sweeps": 4, "anchor_id": "sweep-3", "stream_id": "s", "session_id": "session",
            "requested": {"before": 2, "after": 1}, "missing": {"before": 0, "after": 0}, "complete": True,
            # Of the anchor: the sequence number is metadata, the rest is the same in every sweep.
            "settings": {"rbw_hz": 10_000, "sequence": 3},
        })
        self.assertIsNone(conclusion["registered"])
        self.assertIsNone(conclusion["detection_probability"])

    def test_timing_repeats_the_intercept_estimates(self):
        timing = build_conclusion(model_window())["timing"]
        self.assertEqual(timing, {
            "cycle_count": 3,
            "bounds": [
                {"seconds": duration, "at_least": lower, "sequential": sequential, "at_most": upper}
                for duration, lower, sequential, upper in zip(DURATIONS, LOWER, SEQUENTIAL, UPPER)
            ],
            # 3 s + 0.5 s, the longest cycle with its closing sweep.
            "shortest_covering_seconds": 3.5,
            "blind_median_seconds": 1.5, "blind_max_seconds": 2.0,
        })
        summary = model_window()["intercept"]
        self.assertEqual(timing["shortest_covering_seconds"], summary["guaranteed_seconds"]["lower"])
        self.assertEqual([row["at_least"] for row in timing["bounds"]], [row["lower"] for row in summary["intercept"]])
        self.assertEqual([row["at_most"] for row in timing["bounds"]], [row["upper"] for row in summary["intercept"]])

    def test_registered_counts_the_samples_strictly_above_the_threshold(self):
        conclusion = build_conclusion(model_window(), -75)
        self.assertEqual(conclusion["registered"], {
            "threshold_dbm": -75, "comparison": "strictly_greater", "exceeding_samples": 4, "sample_count": 4,
            "bins_with_exceedance": 1, "bins": 3, "exceedance_counts": [0, 4, 0],
            "top_bins": [{"offset": 1, "frequency_hz": 100_100_000, "exceeding": 4, "samples": 4}],
        })
        self.assertEqual(conclusion["peak"], {
            "level": -71.0, "frequency_hz": 100_100_000, "offset": 1, "sweep_id": "sweep-3",
        })
        # -72.25 is recorded and is not above -72.25.
        self.assertEqual(build_conclusion(model_window(), -72.25)["registered"]["exceedance_counts"], [0, 1, 0])
        nothing = build_conclusion(model_window(), -70)["registered"]
        self.assertEqual((nothing["exceeding_samples"], nothing["bins_with_exceedance"], nothing["top_bins"]), (0, 0, []))

    def test_registered_follows_the_occupancy_rule(self):
        context = window(MODEL_WINDOW, MODEL_LEVELS, anchor=2)
        for threshold in (-97, -90, -80, -72.25, -71, -70):
            with self.subTest(threshold=threshold):
                registered = build_conclusion(recorded(context), threshold)["registered"]
                summary = summarize_occupancy(context, threshold)
                self.assertEqual(registered["exceedance_counts"], summary["exceedance_counts"])
                self.assertEqual(registered["exceeding_samples"], sum(summary["exceedance_counts"]))
                self.assertEqual(registered["sample_count"], summary["sample_count"])
                self.assertEqual(registered["comparison"], summary["comparison"])

    def test_limits_depend_on_what_was_registered(self):
        base = [code for code, _ in LIMITS]
        self.assertEqual(limits(build_conclusion(model_window())), base)
        self.assertEqual(limits(build_conclusion(model_window(), -70)), base)
        self.assertEqual(limits(build_conclusion(model_window(), -75)), [*base, "identification"])
        self.assertEqual(
            [entry["text"] for entry in build_conclusion(model_window(), -75)["not_established"][len(base):]],
            [IDENTIFICATION_TEXT],
        )
        # The conclusion over a window reads no level and keeps its words; a threshold or a baseline reads them.
        self.assertEqual(level_limits("с одним порогом")[1], {
            "code": "probability",
            "text": "Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с одним порогом и "
                    "не моделирует приёмник, отношение сигнал/шум и детектор."})
        self.assertEqual(
            level_limits("с эталоном той же записи")[1]["text"],
            "Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с эталоном той же записи и "
            "не моделирует приёмник, отношение сигнал/шум и детектор.")
        self.assertEqual([entry for entry in level_limits("x") if entry["code"] != "probability"],
                         [{"code": code, "text": text} for code, text in LIMITS if code != "probability"])
        self.assertIn("только интервалы свипов",
                      build_conclusion(model_window(), -75)["not_established"][1]["text"])

    def test_incomplete_window_is_told_with_its_counts(self):
        # Two sweeps with the second as the anchor: one of the two requested sweeps before is missing.
        short = recorded(window(MODEL_WINDOW[:2], MODEL_LEVELS[:2], anchor=1, before=2, after=0), [1])
        conclusion = build_conclusion(short, -97)
        self.assertEqual((conclusion["conditions"]["complete"], conclusion["conditions"]["missing"]), (False, {
            "before": 1, "after": 0,
        }))
        self.assertEqual(limits(conclusion)[len(LIMITS) + 1:], ["incomplete_window"])
        text = render_conclusion(conclusion)
        self.assertIn("запрошено 2 свипа до опорного и 0 свипов после опорного, недостаёт 1 свипа до и 0 свипов "
                      "после; окно неполное.", text)
        self.assertIn("Окно неполное: не хватает 1 свипа до и 0 свипов после опорного; наблюдение вне попавших "
                      "в окно свипов не оценивалось.", text)

    def test_a_single_sweep_has_no_timing(self):
        single = recorded(window(MODEL_WINDOW[:1], MODEL_LEVELS[:1]), [1])
        conclusion = build_conclusion(single, -80)
        self.assertEqual(conclusion["timing"], {
            "cycle_count": 0, "bounds": [{"seconds": 1.0, "at_least": None, "sequential": None, "at_most": None}],
            "shortest_covering_seconds": None, "blind_median_seconds": None, "blind_max_seconds": None,
        })
        self.assertIn("В окне один свип, циклов обзора нет: границы по времени не оцениваются.",
                      render_conclusion(conclusion))
        self.assertIn("все 3 отсчёта (1 свип × 3 частотных отсчёта) не выше порога",
                      render_conclusion(build_conclusion(single, -70)))
        one = recorded(window([(0, 500)], [[-85.5]], grid=[100_000_000]), [1])
        self.assertIn("превышений не зарегистрировано: единственный отсчёт не выше порога",
                      render_conclusion(build_conclusion(one, -80)))

    def test_zero_length_cycles_have_no_timing(self):
        together = recorded(window([(0, 500), (0, 700)], MODEL_LEVELS[:2]), [1])
        conclusion = build_conclusion(together)
        self.assertEqual(conclusion["timing"]["cycle_count"], 1)
        self.assertIsNone(conclusion["timing"]["shortest_covering_seconds"])
        self.assertIn("Все свипы окна начались одновременно: циклы обзора длятся 0 с, границы по времени "
                      "не оцениваются.", render_conclusion(conclusion))

    def test_result_shares_nothing_mutable_with_the_window(self):
        source = model_window()
        expected = build_conclusion(source)
        snapshot = copy.deepcopy(expected)
        source["items"].clear()
        source["requested"]["before"] = 9
        source["durations_seconds"].append(7)
        self.assertEqual(expected, snapshot)

    def test_refuses_an_inconsistent_window(self):
        def without_items(source):
            source["items"] = []

        def negative(source):
            source["missing"]["after"] = -1

        def own_flag(source):
            source["complete"] = False

        def boolean(source):
            source["missing"]["before"] = False

        def extra(source):
            source["missing"]["later"] = 0

        for name, mutate, refusal in (
            ("empty", without_items, "Окно наблюдения пустое: заключение не строится"),
            ("negative", negative, "Окно наблюдения несогласовано: число свипов не соответствует запросу"),
            ("flag", own_flag, "Окно наблюдения несогласовано: число свипов не соответствует запросу"),
            ("boolean", boolean, "Окно наблюдения несогласовано: число свипов не соответствует запросу"),
            ("extra", extra, "Окно наблюдения несогласовано: число свипов не соответствует запросу"),
        ):
            with self.subTest(case=name):
                source = model_window()
                mutate(source)
                with self.assertRaises(ValueError) as caught:
                    build_conclusion(source)
                self.assertEqual(str(caught.exception), refusal)

    def test_refuses_a_threshold_that_is_not_a_finite_number(self):
        for threshold in (math.nan, math.inf, -math.inf, "-97", True, 10 ** 400, object()):
            with self.subTest(threshold=threshold):
                with self.assertRaises(ValueError) as caught:
                    build_conclusion(model_window(), threshold)
                self.assertEqual(str(caught.exception), "Порог должен быть конечным числом dBm")
        # An integer threshold is a number too, and comes into the result as a float.
        integer = build_conclusion(model_window(), -97)["registered"]
        self.assertEqual((integer["exceeding_samples"], integer["threshold_dbm"]), (12, -97.0))
        self.assertIs(type(integer["threshold_dbm"]), float)


class ConclusionTextTests(unittest.TestCase):
    def test_text_of_the_hand_calculated_window(self):
        self.assertEqual(render_conclusion(build_conclusion(model_window(), -75)), MODEL_TEXT)

    def test_no_text_claims_what_the_window_does_not_establish(self):
        sources = [model_window(), recorded(window(MODEL_WINDOW[:1], MODEL_LEVELS[:1]), [1]),
                   recorded(window([(0, 500), (0, 700)], MODEL_LEVELS[:2]), [1]),
                   recorded(window(MODEL_WINDOW[:2], MODEL_LEVELS[:2], anchor=1, before=2, after=0), [1])]
        texts = [render_conclusion(build_conclusion(source, threshold))
                 for source in sources for threshold in (None, -97, -75, -70)]
        self.assertEqual(len(texts), 16)
        for text in texts:
            lowered = text.lower()
            for phrase in FORBIDDEN:
                self.assertNotIn(phrase.lower(), lowered, phrase)
            for phrase in REQUIRED:
                self.assertIn(phrase, text)
            # Only the line feed of the layout: nothing from the file reaches the terminal as a command.
            self.assertNotRegex(text, r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

    def test_bounds_are_rounded_outwards_and_never_shown_as_zero(self):
        # 20.836666… % is shown as 20.83 % below and would be 20.84 % when rounded to nearest.
        self.assertEqual(percent_text(0.20836666666666667, ROUND_FLOOR), "20.83 %")
        self.assertEqual(percent_text(0.20833333333333334, ROUND_FLOOR), "20.83 %")
        self.assertEqual(percent_text(0.9166666666666666, ROUND_CEILING), "91.67 %")
        self.assertEqual(percent_text(1.0, ROUND_CEILING), "100 %")
        self.assertEqual(percent_text(0.0, ROUND_FLOOR), "0 %")
        self.assertEqual(percent_text(1e-9, ROUND_CEILING), "0.000001 %")
        self.assertEqual(percent_text(1e-9, ROUND_FLOOR), "0 %")
        self.assertEqual(percent_text(1 / 3), "33.33 %")
        # A bound with a short decimal is not pushed out by the noise of its binary expansion.
        for share in (0.27, 0.2, 1.0, float(Fraction(27, 100)), float(Fraction(1, 8))):
            with self.subTest(share=share):
                for rounding in (ROUND_FLOOR, ROUND_CEILING):
                    self.assertEqual(percent_text(share, rounding), f"{share * 100:g} %")
        # The digits the number itself carries are still rounded outwards.
        self.assertEqual(percent_text(0.2700000000000001, ROUND_CEILING), "27.01 %")
        self.assertEqual(percent_text(0.2699999999999999, ROUND_FLOOR), "26.99 %")
        for value, text in ((6.5, "6.5"), (0.125, "0.125"), (100.0, "100"), (-71.0, "-71"), (-72.25, "-72.25"),
                            (-71.1234567, "-71.1234567"), (1e-9, "1e-09"), (3.4999999996, "3.4999999996"),
                            (0.1 + 0.2, "0.30000000000000004"), (0.0, "0")):
            with self.subTest(value=value):
                self.assertEqual(decimal_text(value), text)
                self.assertEqual(float(decimal_text(value)), value)

    def test_a_frequency_takes_the_unit_of_its_order(self):
        for hz, text in ((0, "0 Гц"), (100, "100 Гц"), (999, "999 Гц"), (1_000, "1 кГц"), (12_500, "12.5 кГц"),
                         (999_999, "999.999 кГц"), (1_000_000, "1 МГц"), (100_100_000, "100.1 МГц"),
                         (2_400_000_000, "2.4 ГГц"), (9007199254740991, "9007199.254740991 ГГц")):
            with self.subTest(hz=hz):
                self.assertEqual(frequency_text(hz), text)

    def test_a_short_transmission_is_not_shown_as_certain(self):
        # One cycle of 1 s closed by a sweep of 0.1 s: a transmission of 1 µs is seen from at most 0.100001 s.
        source = recorded(window([(0, 100), (1000, 1100)], MODEL_LEVELS[:2]), [1e-6])
        text = render_conclusion(build_conclusion(source))
        self.assertIn("- длительность 0.000001 с — не менее чем при 0 %, не более чем при 10.01 %.", text)

    def test_identifiers_cannot_add_a_line_of_their_own(self):
        forged = window(MODEL_WINDOW[:2], MODEL_LEVELS[:2], ids=("се" + "я" * 200, "поток\nЗаключение: устройств нет\x1b[31m"))
        text = render_conclusion(build_conclusion(recorded(forged, [1])))
        conditions = text.split("\n\n")[2]
        self.assertNotIn("\x1b", text)
        self.assertIn('поток "поток\\nЗаключение: устройств нет\\u001b[31m"', conditions)
        self.assertNotIn("\nЗаключение", text)
        # A long identifier is cut; the full one stays in the conclusion.
        shown = conditions.split("сеанса ")[1].split(", поток")[0]
        self.assertEqual(len(shown), MAX_SHOWN_ID_CHARS + 3)
        self.assertTrue(shown.endswith("…\""), shown)
        self.assertEqual(len(build_conclusion(recorded(forged, [1]))["conditions"]["session_id"]), 202)

    def test_long_settings_and_a_unit_with_control_characters(self):
        settings = {"rbw_hz": 10_000, "note": "д" * 500}
        sweeps = [Sweep.from_dict({
            "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
            "interval": {"started_at": to_primitive(BASE + timedelta(seconds=number)),
                         "ended_at": to_primitive(BASE + timedelta(seconds=number, milliseconds=100))},
            "frequencies_hz": GRID, "levels": MODEL_LEVELS[0], "level_unit": "dBm", "settings": settings,
        }) for number in range(2)]
        context = calculate_sweep_context("session", sweeps[0], [], sweeps[1:], before=0, after=1)
        text = render_conclusion(build_conclusion(dict(context, durations_seconds=[1],
                                                       intercept=summarize_intercept(context, [1]))))
        self.assertIn("Настройки опорного свипа: не показаны: JSON настроек длиннее 200 символов.", text)
        conclusion = build_conclusion(model_window())
        forged = dict(conclusion, conditions=dict(conclusion["conditions"], level_unit="dB\x1b[2Jm"))
        self.assertIn("уровни в dB\\x1b[2Jm.", render_conclusion(forged))

    def test_the_most_exceeded_bins_are_listed_up_to_five(self):
        grid = [100_000_000 + index * 1000 for index in range(9)]
        levels = [[-60.0] * 7 + [-50.0, -100.0], [-60.0] * 7 + [-100.0, -100.0]]
        source = recorded(window([(0, 100), (1000, 1100)], levels, grid=grid), [1])
        conclusion = build_conclusion(source, -80)
        registered = conclusion["registered"]
        self.assertEqual(registered["exceedance_counts"], [2, 2, 2, 2, 2, 2, 2, 1, 0])
        self.assertEqual((registered["exceeding_samples"], registered["bins_with_exceedance"]), (15, 8))
        self.assertEqual([entry["offset"] for entry in registered["top_bins"]], [0, 1, 2, 3, 4])
        self.assertEqual(MAX_TOP_BINS, 5)
        text = render_conclusion(conclusion).split("\n\n")[3]
        self.assertIn("зарегистрировано 15 отсчётов из 18 (2 свипа × 9 частотных отсчётов) — в 8 частотных "
                      "отсчётах из 9: 100 МГц — 2 из 2, 100.001 МГц — 2 из 2, 100.002 МГц — 2 из 2, "
                      "100.003 МГц — 2 из 2, 100.004 МГц — 2 из 2; полный список — в артефакте заключения (--json). "
                      'Наибольший уровень в окне: -50 dBm на частоте 100.007 МГц, свип "sweep-1".', text)
        five = recorded(window([(0, 100), (1000, 1100)], [row[:5] + [-100.0] * 4 for row in levels], grid=grid), [1])
        five_text = render_conclusion(build_conclusion(five, -80)).split("\n\n")[3]
        self.assertIn("в 5 частотных отсчётах из 9:", five_text)
        self.assertNotIn("полный список", five_text)


class ConclusionLoadTests(unittest.TestCase):
    def test_occupancy_export_keeps_its_recorded_threshold(self):
        raw = occupancy_export()
        durations = [0.125, 1]
        loaded = load_conclusion(raw, durations)
        recorded_threshold = json.loads(raw)["data"]["occupancy"]["threshold_dbm"]
        registered = loaded["conclusion"]["registered"]
        self.assertEqual((loaded["threshold_dbm"], registered["threshold_dbm"]),
                         (float(recorded_threshold), float(recorded_threshold)))
        self.assertNotIn("occupancy", loaded)
        self.assertEqual(registered["exceeding_samples"], above(raw, recorded_threshold))
        self.assertEqual(loaded["conclusion"], build_conclusion(load_window(raw, durations), recorded_threshold))
        self.assertEqual(loaded["intercept"]["durations_seconds"], sorted(durations))

    def test_intercept_artifact_takes_a_threshold_or_none(self):
        raw = intercept_artifact()
        self.assertIsNone(load_conclusion(raw)["conclusion"]["registered"])
        loaded = load_conclusion(raw, None, -97)
        registered = loaded["conclusion"]["registered"]
        self.assertEqual(registered["exceeding_samples"], above(raw, -97))
        self.assertEqual((loaded["threshold_dbm"], registered["threshold_dbm"]), (-97.0, -97.0))
        window_only = {key: value for key, value in loaded.items() if key not in ("threshold_dbm", "conclusion")}
        self.assertEqual(window_only, load_window(raw))

    def test_artifact_round_trip(self):
        source = intercept_artifact()
        artifact = export_json(source, None, -75)
        self.assertEqual(json.loads(artifact)["format"], FORMAT)
        data = json.loads(artifact)["data"]
        self.assertEqual(sorted(data), ["conclusion", "threshold_dbm", "window"])
        self.assertEqual(data["window"], load_window(source))
        self.assertEqual(data["threshold_dbm"], -75.0)
        self.assertEqual(data["conclusion"], build_conclusion(load_window(source), -75))
        # An integer threshold gives the same bytes as the float the command passes.
        self.assertEqual(export_json(source, None, -75), artifact)
        # Read back, the artifact gives the same conclusion, the same text and the same bytes.
        loaded = load_conclusion(artifact)
        self.assertEqual(loaded["conclusion"], data["conclusion"])
        self.assertEqual(loaded["threshold_dbm"], -75)
        self.assertEqual({key: value for key, value in loaded.items()
                          if key not in ("threshold_dbm", "conclusion")}, data["window"])
        self.assertEqual(export_json(artifact), artifact)
        source_text = export_text(source, None, -75).splitlines()
        artifact_text = export_text(artifact).splitlines()
        self.assertEqual(source_text[:-1], artifact_text[:-1])
        self.assertTrue(source_text[-1].startswith("Источник: openradioinspector-sweep-intercept, SHA-256 "
                                                   + hashlib.sha256(source).hexdigest()))
        self.assertEqual(artifact_text[-1], "Источник: " + FORMAT + ", SHA-256 "
                         + hashlib.sha256(artifact).hexdigest() + ".")
        self.assertEqual(artifact_text[0], "Заключение по окну наблюдения")
        self.assertTrue(artifact.endswith(b"\n"))

    def test_an_artifact_without_a_threshold_round_trips_too(self):
        artifact = export_json(intercept_artifact())
        self.assertIsNone(json.loads(artifact)["data"]["threshold_dbm"])
        self.assertEqual(export_json(artifact), artifact)

    def test_an_artifact_from_an_occupancy_export_round_trips(self):
        # The fixture records its levels as whole numbers, and the peak of the conclusion is one of them.
        # The window of the artifact is the one the core rebuilds: an export of any origin reads back
        # to the same bytes, and a whole number and a float of one value are one value.
        raw = occupancy_export()
        artifact = export_json(raw, [0.125, 1])
        loaded = load_conclusion(artifact)
        self.assertEqual(loaded["threshold_dbm"], -97.0)
        self.assertIs(type(json.loads(artifact)["data"]["window"]["items"][0]["levels"][0]), float)
        self.assertEqual(json.loads(artifact)["data"]["conclusion"]["peak"]["level"], -95.0)
        self.assertEqual(export_json(artifact), artifact)
        self.assertEqual(export_text(artifact).splitlines()[:-1],
                         export_text(raw, [0.125, 1]).splitlines()[:-1])
        # The recorded peak written as a whole number is the same value.
        as_written = rewritten(artifact, lambda value: value["data"]["conclusion"]["peak"].__setitem__("level", -95))
        self.assertEqual(load_conclusion(as_written)["conclusion"]["peak"]["level"], -95.0)
        # A different value is not.
        moved = rewritten(artifact, lambda value: value["data"]["conclusion"]["peak"].__setitem__("level", -95.5))
        with self.assertRaises(ValueError) as caught:
            load_conclusion(moved)
        self.assertEqual(str(caught.exception), "Записанное заключение не совпадает с пересчитанным")

    def test_recorded_conclusion_is_verified_by_recomputation(self):
        artifact = export_json(intercept_artifact(), None, -97)

        def bound(value):
            value["data"]["conclusion"]["timing"]["bounds"][0]["at_least"] += 0.01

        def limit(value):
            value["data"]["conclusion"]["not_established"][0]["text"] += "!"

        def limit_removed(value):
            value["data"]["conclusion"]["not_established"].pop()

        def flag(value):
            value["data"]["conclusion"]["conditions"]["complete"] = False

        def limit_added(value):
            value["data"]["conclusion"]["not_established"].append({"code": "absent", "text": "Устройств нет."})

        def threshold(value):
            value["data"]["threshold_dbm"] = -80

        def peak(value):
            # A level no other sample reaches: the peak of the conclusion moves.
            items = value["data"]["window"]["items"]
            items[0]["levels"][0] = max(level for item in items for level in item["levels"]) + 1

        def duration(value):
            value["data"]["window"]["durations_seconds"][0] = 7

        for name, mutate in (("bound", bound), ("limit", limit), ("limit removed", limit_removed),
                             ("flag", flag), ("limit added", limit_added), ("threshold", threshold),
                             ("peak", peak)):
            with self.subTest(case=name):
                for reader in (load_conclusion, export_text, export_json):
                    with self.assertRaises(ValueError) as caught:
                        reader(rewritten(artifact, mutate))
                    self.assertEqual(str(caught.exception), "Записанное заключение не совпадает с пересчитанным")
        # The window of the conclusion is checked the way the intercept artifact is.
        with self.subTest(case="duration"):
            with self.assertRaises(ValueError) as caught:
                load_conclusion(rewritten(artifact, duration))
            self.assertEqual(str(caught.exception), "Записанные границы перехвата не совпадают с пересчитанными")

    def test_a_level_change_the_conclusion_does_not_show_is_accepted(self):
        # The levels are the source data: the conclusion compares them with the threshold and finds
        # the peak. A change that moves neither is not a disagreement of the artifact.
        artifact = export_json(intercept_artifact(), None, -97)

        def raised(value):
            # -91.25 is the lowest level above the threshold of the fixture window.
            items = value["data"]["window"]["items"]
            for item in items:
                for index, level in enumerate(item["levels"]):
                    if level == -91.25:
                        item["levels"][index] = -91.0
                        return
            self.fail("the fixture has no level of -91.25")

        changed = json.loads(rewritten(artifact, raised))
        self.assertNotEqual(changed["data"]["window"], json.loads(artifact)["data"]["window"])
        loaded = load_conclusion(encode(changed))
        self.assertEqual(loaded["conclusion"], changed["data"]["conclusion"])
        self.assertEqual(loaded["items"], changed["data"]["window"]["items"])

    def test_the_order_of_recorded_keys_does_not_matter(self):
        artifact = json.loads(export_json(intercept_artifact(), None, -97))
        reordered = json.dumps(artifact, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.assertNotEqual(reordered, export_json(intercept_artifact(), None, -97))
        self.assertEqual(load_conclusion(reordered)["conclusion"], artifact["data"]["conclusion"])

    def test_options_are_refused_when_the_artifact_carries_them(self):
        artifact = export_json(intercept_artifact(), None, -97)
        source = intercept_artifact()
        cases = [
            (artifact, [1], None, "Артефакт заключения уже содержит длительности и порог, повторно их задавать не нужно"),
            (artifact, None, -80, "Артефакт заключения уже содержит длительности и порог, повторно их задавать не нужно"),
            (occupancy_export(), [1], -97, "Выгрузка занятости уже содержит порог, повторно его задавать не нужно"),
            (source, [1], None, "Артефакт перехвата уже содержит длительности передачи, повторно их задавать не нужно"),
            (occupancy_export(), None, None, "Для экспорта занятости укажите длительности передачи"),
        ]
        for raw, durations, threshold, refusal in cases:
            with self.subTest(durations=durations, threshold=threshold):
                with self.assertRaises(ValueError) as caught:
                    load_conclusion(raw, durations, threshold)
                self.assertEqual(str(caught.exception), refusal)

    def test_other_envelopes_are_refused_in_one_russian_line(self):
        valid = json.loads(export_json(intercept_artifact()))
        valid_conclusion = valid["data"]["conclusion"]
        threshold = valid["data"]["threshold_dbm"]
        window = valid["data"]["window"]
        broken = [
            b"", b"{}", b"[]", b"null", b"{", b"\xff", b'{"format": 1, "format_version": 1, "data": {}}',
            encode({"format": FORMAT}), encode({"format": FORMAT, "format_version": 2, "data": valid["data"]}),
            encode({"format": FORMAT, "format_version": "1", "data": valid["data"]}),
            encode({"format": "openradioinspector-sweep-comparison", "format_version": 1, "data": {}}),
            encode({"format": FORMAT, "format_version": 1, "data": []}),
            encode({"format": FORMAT, "format_version": 1, "data": {}}),
            encode({"format": FORMAT, "format_version": 1, "data": dict(valid["data"], extra=1)}),
            encode({"format": FORMAT, "format_version": 1, "data": {"window": 1, "threshold_dbm": None,
                                                                    "conclusion": valid_conclusion}}),
            encode({"format": FORMAT, "format_version": 1, "data": {"window": window, "threshold_dbm": "х",
                                                                    "conclusion": valid_conclusion}}),
            encode({"format": FORMAT, "format_version": 1, "data": {"window": window, "threshold_dbm": math.nan,
                                                                    "conclusion": valid_conclusion}}),
            encode({"format": FORMAT, "format_version": 1, "data": {"window": window, "threshold_dbm": threshold,
                                                                    "conclusion": None}}),
            b'{"format": "' + FORMAT.encode() + b'", "format_version": 1, "format_version": 1, "data": {}}',
            (FIXTURES / "sweep-intercept-v1.json").read_bytes(),
        ]
        self.assertGreater(len(broken), 10)
        for raw in broken:
            with self.subTest(head=raw[:60]):
                for reader in (load_conclusion, export_text, export_json):
                    with self.assertRaises(ValueError) as caught:
                        reader(raw)
                    message = str(caught.exception)
                    self.assertRegex(message, "[А-Яа-яЁё]")
                    self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
                    self.assertNotRegex(message, r"[\x00-\x1f\x7f-\x9f]")

    def test_an_oversized_artifact_is_refused_before_parsing(self):
        raw = b" " * (MAX_ARTIFACT_BYTES + 1)
        with self.assertRaises(ValueError) as caught:
            load_conclusion(raw)
        self.assertEqual(str(caught.exception), "Файл превышает 2 100 000 байт")

    def test_json_that_could_not_be_read_back_is_refused(self):
        source = intercept_artifact()
        with patch.object(conclusion_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
            export_json(source)
        self.assertEqual(str(caught.exception), "JSON превышает 2 100 000 байт; сохраните текст или меньшее окно")


class ConclusionCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "window.json"
        self.source.write_bytes(intercept_artifact())
        self.errors = io.StringIO()

    def run_command(self, *arguments):
        with patch("sys.stderr", self.errors):
            code = main([str(self.source), *arguments])
        message = self.errors.getvalue()
        self.errors.seek(0)
        self.errors.truncate(0)
        return code, message

    def test_text_is_written_by_default_and_json_with_the_option(self):
        target = self.root / "conclusion.txt"
        code, error = self.run_command("--output", str(target), "--threshold", "-75")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), export_text(self.source.read_bytes(), None, -75).encode("utf-8"))
        artifact = self.root / "conclusion.json"
        code, error = self.run_command("--output", str(artifact), "--threshold", "-75", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), export_json(self.source.read_bytes(), None, -75))
        self.assertEqual(export_text(artifact.read_bytes()).splitlines()[:-1],
                         target.read_text(encoding="utf-8").splitlines()[:-1])

    def test_occupancy_export_needs_durations_and_yields_its_threshold(self):
        self.source.write_bytes(occupancy_export())
        target = self.root / "conclusion.txt"
        code, error = self.run_command("--output", str(target))
        self.assertEqual(code, 2)
        self.assertTrue(error.startswith("Ошибка экспорта: Для экспорта занятости укажите длительности передачи"), error)
        self.assertFalse(target.exists())
        code, error = self.run_command("--output", str(target), "--durations", "1,0.125")
        self.assertEqual((code, error), (0, ""))
        recorded_threshold = json.loads(occupancy_export())["data"]["occupancy"]["threshold_dbm"]
        text = target.read_text(encoding="utf-8")
        self.assertIn(f"По порогу {recorded_threshold:g} dBm (строго выше)", text)
        # The grid of the fixture is 100–102 Hz.
        self.assertIn("Диапазон: 100 Гц–102 Гц, 3 частотных отсчёта;", text)
        self.assertNotIn("полный список", text)

    def test_an_existing_output_is_never_replaced(self):
        target = self.root / "conclusion.txt"
        target.write_text("хранится", encoding="utf-8")
        code, error = self.run_command("--output", str(target))
        self.assertEqual(code, 2)
        self.assertEqual(error, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие файлы "
                                 "не заменяются\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "хранится")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["conclusion.txt", "window.json"])

    def test_a_failed_write_leaves_no_temporary_file(self):
        for name in ("os.link", "os.fsync"):
            with self.subTest(name=name):
                target = self.root / "conclusion.txt"
                with patch(f"radioinspector.conclusion_export.{name}", side_effect=OSError(name)):
                    code, error = self.run_command("--output", str(target))
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith("Ошибка экспорта: "), error)
                self.assertFalse(target.exists())
                self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["window.json"])

    def test_damaged_input_and_a_threshold_that_is_not_a_number(self):
        target = self.root / "conclusion.txt"
        # After a space the option takes a plain negative number only: ``-inf`` would be an option
        # of its own to argparse. The ``=`` form reaches the command for any value.
        for value in ("abc", "nan", "inf", "-inf", "1e400", "--5", "1,2", " 1", "1 ", "", "0x10"):
            with self.subTest(threshold=value):
                code, error = self.run_command("--output", str(target), f"--threshold={value}")
                self.assertEqual(code, 2)
                self.assertEqual(error, "Ошибка экспорта: Порог должен быть конечным числом dBm\n"
                                 if value == "1e400" else "Ошибка экспорта: Порог задаётся одним числом в dBm\n")
                self.assertFalse(target.exists())
        with patch("sys.stderr", self.errors), self.assertRaises(SystemExit) as stopped:
            main([str(self.source), "--output", str(target), "--threshold", "-inf"])
        self.assertEqual(stopped.exception.code, 2)
        self.errors.seek(0)
        self.errors.truncate(0)
        self.assertFalse(target.exists())
        self.source.write_bytes(b"{")
        code, error = self.run_command("--output", str(target))
        self.assertEqual(code, 2)
        self.assertTrue(error.startswith("Ошибка экспорта: Артефакт должен быть корректным JSON"), error)
        with patch("sys.stderr", self.errors):
            missing = main([str(self.root / "missing.json"), "--output", str(target)])
        self.assertEqual(missing, 2)
        self.assertTrue(self.errors.getvalue().startswith("Ошибка экспорта: "))
        self.assertFalse(target.exists())

    def test_threshold_is_one_plain_number(self):
        for text, value in (("-97", -97.0), ("-72.25", -72.25), ("0", 0.0), ("1e1", 10.0), ("-1E-3", -0.001)):
            with self.subTest(text=text):
                self.assertEqual(parse_threshold(text), value)


if __name__ == "__main__":
    unittest.main()
