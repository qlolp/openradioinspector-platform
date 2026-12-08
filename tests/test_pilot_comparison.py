"""Comparison of two pilots: synthetic data only, no hardware."""
import hashlib
import io
import json
import math
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import pilot_compare
from radioinspector.contracts import Sweep
from radioinspector.intercept_export import FORMAT as INTERCEPT_FORMAT
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.pilot_compare import FORMAT, export_json, export_text, load_comparison, main
from radioinspector.pilot_comparison import (
    DIFFERENT_CONDITIONS_TEXT, LIMITS, METHOD, NO_CONDITIONS_TEXT, _difference, compare_pilots, render_comparison,
)
from radioinspector.pilot_export import FORMAT as PILOT_FORMAT, PROTOCOL_FORMAT, export_json as pilot_artifact, load_pilot
from radioinspector.pilot_metrics import Z95
from radioinspector.sweep_context import calculate_sweep_context
from radioinspector.sweep_intercept import summarize_intercept
from tests.test_pilot_metrics import (
    PILOT_LEVELS, PILOT_ROWS, PILOT_SPECS, WILSON_ALL, WILSON_HALF, at, encode, recording, rewritten, transmission,
)

THRESHOLD = -80
# The second run: the same four sweeps' period, with the second sweep moved to 2.05–2.35 s and the third to
# 2.8–3.1 s. By hand: the packet B (2.1–2.2 s) and the packet C (2.3–2.9 s) both meet the second sweep, the
# burst D (2.8–3.05 s) meets the third, the carrier is seen by all four, and nothing stands on 100.1 MHz.
SEEN_SPECS = [((0, 0), (0, 500)), ((2, 50), (2, 350)), ((2, 800), (3, 100)), ((6, 0), (6, 500))]
SEEN_LEVELS = [[-60.0, -90.0, -90.0], [-60.0, -90.0, -70.0], [-60.0, -90.0, -70.0], [-60.0, -90.0, -90.0]]
FORBIDDEN = ("гарантирован", "лучше", "хуже", "победил", "одинаковы", "равны", "безопасн", " p = ", "p=")


def protocol_of(data):
    return encode({"format": PROTOCOL_FORMAT, "format_version": 1, "data": data})


def artifact(specs, levels, data):
    """A result artifact of a run: a recording of these sweeps, scored against the data of a protocol."""
    return pilot_artifact(recording(specs, levels)[0], protocol_of(data), None, THRESHOLD)


MISSED = artifact(PILOT_SPECS, PILOT_LEVELS, {"transmissions": PILOT_ROWS})
SEEN = artifact(SEEN_SPECS, SEEN_LEVELS, {"transmissions": PILOT_ROWS})
TEXT = "\n".join([
    "Сравнение двух прогонов пилота",
    "",
    "Ставит рядом два прогона с одними и теми же передачами. Относится к этим прогонам в этих условиях "
    "и на другие не переносится. Разность — полнота первого прогона минус полнота второго.",
    "",
    "Первый прогон: запись с 2026-11-08T00:00:00Z по 2026-11-08T00:00:06.500000Z, 6.5 с; 4 свипа; порог -80 dBm "
    "(строго выше); протокол: 5 объектов, из них излучают 4.",
    "Второй прогон: запись с 2026-11-08T00:00:00Z по 2026-11-08T00:00:06.500000Z, 6.5 с; 4 свипа; порог -80 dBm "
    "(строго выше); протокол: 5 объектов, из них излучают 4.",
    "",
    "Условия пилота не записаны ни в одном прогоне: к каким приёмникам, антеннам и площадкам относятся "
    "числа, неизвестно.",
    "",
    "Полнота обнаружения по классам.",
    "- burst: обнаружено 1 из 1 (100 %, интервал 95 %: 20.7–100 %) против обнаружено 1 из 1 (100 %, интервал 95 %: "
    "20.7–100 %); разность 0 %, интервал 95 %: от -79.35 % до 79.35 %; ноль внутри интервала: различие "
    "не установлено.",
    "- continuous: обнаружено 1 из 1 (100 %, интервал 95 %: 20.7–100 %) против обнаружено 1 из 1 (100 %, интервал "
    "95 %: 20.7–100 %); разность 0 %, интервал 95 %: от -79.35 % до 79.35 %; ноль внутри интервала: различие "
    "не установлено.",
    "- short_packet: обнаружено 1 из 2 (50 %, интервал 95 %: 9.5–90.5 %) против обнаружено 2 из 2 (100 %, интервал "
    "95 %: 34.2–100 %); разность -50 %, интервал 95 %: от -90.55 % до 27.26 %; ноль внутри интервала: различие "
    "не установлено.",
    "",
    "Ложные тревоги. 1 против 0 (отсчётов выше порога без объяснения протоколом); запись первого прогона короче "
    "часа: в сутки не пересчитывалась.",
    "",
    "Задержка (медианы).",
    "- burst: от 0.2 до 0.25 с, наибольшая возможная 0.25 с против от 0 до 0.25 с, наибольшая возможная 0.25 с.",
    "- continuous: от 0 до 0.5 с, наибольшая возможная 0.5 с против от 0 до 0.5 с, наибольшая возможная 0.5 с.",
    "- short_packet: от 0 до 0.1 с, наибольшая возможная 0.1 с против от 0 до 0.075 с, наибольшая возможная 0.1 с.",
    "",
    "Что этим не доказано.",
    *(f"- {text}" for _, text in LIMITS),
    "- " + NO_CONDITIONS_TEXT,
    "",
])


def wilson(detected, total):
    """The Wilson interval written out, for the hand calculation of the test."""
    ratio = detected / total
    scale = 1 + Z95 * Z95 / total
    centre = (ratio + Z95 * Z95 / (2 * total)) / scale
    radius = Z95 * math.sqrt((ratio * (1 - ratio) + Z95 * Z95 / (4 * total)) / total) / scale
    return max(0.0, centre - radius), min(1.0, centre + radius)


def newcombe(first, second):
    (low_one, high_one), (low_two, high_two) = wilson(*first), wilson(*second)
    reach = first[0] / first[1] - second[0] / second[1]
    return max(-1.0, reach - math.hypot(first[0] / first[1] - low_one, high_two - second[0] / second[1])), \
        min(1.0, reach + math.hypot(high_one - first[0] / first[1], second[0] / second[1] - low_two))


def long_recording(count, length, pause, level_of):
    """``count`` regular sweeps of one frequency: ``length`` seconds long, every ``length + pause``; the anchor is in the middle."""
    grid = [100_200_000]
    cycle = length + pause
    sweeps = [Sweep.from_dict({
        "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
        "interval": {"started_at": at(number * cycle), "ended_at": at(number * cycle + length)},
        "frequencies_hz": grid, "levels": [level_of(number)], "level_unit": "dBm", "settings": {"rbw_hz": 10_000},
    }) for number in range(count)]
    middle = count // 2
    context = calculate_sweep_context("session", sweeps[middle], sweeps[:middle], sweeps[middle + 1:],
                                      before=middle, after=count - middle - 1)
    return encode({"format": INTERCEPT_FORMAT, "format_version": 1,
                   "data": dict(context, durations_seconds=[0.01], intercept=summarize_intercept(context, [0.01]))})


# Twenty packets of 10 ms on 100.2 MHz, one in every cycle of 0.1 s, from 0.05 s into the cycle.
PACKETS = [transmission(f"P{number}", "packet", (0, 100 * number + 50), (0, 100 * number + 60), 100_200_000)
           for number in range(20)]
# A sweep of 0.02 s every 0.1 s ends before each packet begins: nothing is seen. A sweep of 0.09 s holds its
# packet: all twenty are seen, with a latency of 0 to 0.01 s.
BLIND = pilot_artifact(long_recording(33, 0.02, 0.08, lambda number: -90.0), protocol_of({"transmissions": PACKETS}),
                       None, THRESHOLD)
COVERING = pilot_artifact(long_recording(33, 0.09, 0.01, lambda number: -70.0 if number < 20 else -90.0),
                          protocol_of({"transmissions": PACKETS}), None, THRESHOLD)


def codes(comparison):
    return [entry["code"] for entry in comparison["not_established"]]


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.first, self.second = load_pilot(MISSED), load_pilot(SEEN)

    def test_the_comparison_matches_the_hand_calculation(self):
        comparison = compare_pilots(self.first, self.second)
        self.assertEqual((comparison["method"], sorted(comparison)),
                         (METHOD, ["classes", "conditions", "false_alarms", "groups", "method", "not_established", "runs"]))
        # Each side of a class is the entry of that run's own report.
        for name in ("burst", "continuous", "short_packet"):
            entry = comparison["classes"][name]
            self.assertEqual((entry["first"], entry["second"]),
                             (self.first["result"]["classes"][name], self.second["result"]["classes"][name]))
        # By hand: a share of 1 against 1 gives a difference of 0 as wide as one Wilson interval either way; the
        # packets go from 1 of 2 to 2 of 2, and the interval of the difference still holds zero.
        self.assertEqual(comparison["classes"]["continuous"]["difference"], {
            "first_minus_second": 0.0, "newcombe_95": [-(1 - WILSON_ALL[0]), 1 - WILSON_ALL[0]], "excludes_zero": False})
        low, high = newcombe((1, 2), (2, 2))
        self.assertEqual(comparison["classes"]["short_packet"]["difference"],
                         {"first_minus_second": -0.5, "newcombe_95": [low, high], "excludes_zero": False})
        self.assertEqual((low, high), (-0.9054687942657693, 0.2725727851131816))
        self.assertEqual((comparison["false_alarms"], comparison["groups"], comparison["conditions"]),
                         ({"first": 1, "second": 0}, None, {"first": None, "second": None}))
        self.assertEqual([(run["threshold_dbm"], run["false_alarms"], run["per_day"], run["protocol"]["objects"])
                          for run in comparison["runs"]], [(-80.0, 1, None, 5), (-80.0, 0, None, 5)])
        self.assertEqual(comparison["not_established"], [{"code": code, "text": text} for code, text in LIMITS]
                         + [{"code": "no_conditions", "text": NO_CONDITIONS_TEXT}])

    def test_the_interval_of_the_difference_agrees_with_an_independent_implementation(self):
        # 56 of 70 against 48 of 80: a difference of 0.2, interval 0.0524 to 0.3339. The same four decimals as
        # statsmodels 0.15.0 gives (confint_proportions_2indep, method "newcomb", no continuity correction);
        # the library is not a dependency of the tests, so its numbers stand here as they were read off.
        difference = _difference({"pd": 56 / 70, "detected": 56, "transmitted": 70},
                                 {"pd": 48 / 80, "detected": 48, "transmitted": 80})
        self.assertEqual([round(value, 4) for value in difference["newcombe_95"]], [0.0524, 0.3339])
        self.assertTrue(difference["excludes_zero"])
        # Over a grid of counts the interval holds the difference and stays between -1 and 1.
        sizes = (1, 2, 3, 5, 10, 20, 40)
        for total in sizes:
            for detected in range(total + 1):
                for other in sizes:
                    for found in range(other + 1):
                        one, two = (detected, total), (found, other)
                        low, high = _difference({"pd": detected / total, "detected": detected, "transmitted": total},
                                                {"pd": found / other, "detected": found, "transmitted": other})["newcombe_95"]
                        self.assertLessEqual(low, detected / total - found / other, (one, two))
                        self.assertLessEqual(detected / total - found / other, high, (one, two))
                        self.assertTrue(-1.0 <= low <= high <= 1.0, (one, two, low, high))

    def test_a_difference_that_leaves_no_room_for_chance(self):
        # None of twenty packets against all twenty: the difference is -100 %, and its interval does not reach 0.
        comparison = compare_pilots(load_pilot(BLIND), load_pilot(COVERING))
        entry = comparison["classes"]["packet"]
        self.assertEqual((entry["first"]["detected"], entry["first"]["transmitted"], entry["second"]["detected"]),
                         (0, 20, 20))
        low, high = entry["difference"]["newcombe_95"]
        self.assertEqual((entry["difference"]["first_minus_second"], entry["difference"]["excludes_zero"], low),
                         (-1.0, True, -1.0))
        self.assertEqual((round(low * 100, 2), round(high * 100, 2)), (-100.0, -77.21))
        # The same runs the other way round: the difference changes sign, and its meaning with it.
        back = compare_pilots(load_pilot(COVERING), load_pilot(BLIND))["classes"]["packet"]["difference"]
        self.assertEqual((back["first_minus_second"], back["excludes_zero"], back["newcombe_95"]),
                         (1.0, True, [-high, -low]))
        self.assertIn("разность -100 %, интервал 95 %: от -100 % до -77.21 %; ноль вне интервала: различие "
                      "установлено", render_comparison(comparison))
        self.assertIn("- packet: обнаружено 0 из 20 (0 %, интервал 95 %: 0–16.1 %) против обнаружено 20 из 20 "
                      "(100 %, интервал 95 %: 83.9–100 %)", render_comparison(comparison))
        # A latency is measured where something was seen: not in the first run, in the second.
        self.assertIn("- packet: не измерена против от 0 до 0.01 с, наибольшая возможная 0.01 с.",
                      render_comparison(comparison))

    def test_the_protocols_must_carry_the_same_transmissions(self):
        other_time = [dict(row, started_at=at(2, 150)) if row["id"] == "B" else row for row in PILOT_ROWS]
        other_class = [dict(row, **{"class": "other"}) if row["id"] == "B" else row for row in PILOT_ROWS]
        silent_moved = [dict(row, ended_at=at(6, 500)) if row["id"] == "N" else row for row in PILOT_ROWS]
        labelled = [dict(row, level_dbm=-70.0) if row["id"] == "B" else row for row in PILOT_ROWS]
        for name, rows in (("time", other_time), ("class", other_class), ("silent object", silent_moved),
                           ("level", labelled), ("extra object", [*PILOT_ROWS, transmission("E", "packet", (2, 100),
                                                                      (2, 200), 100_200_000)])):
            with self.subTest(case=name), self.assertRaises(ValueError) as caught:
                compare_pilots(self.first, load_pilot(artifact(SEEN_SPECS, SEEN_LEVELS, {"transmissions": rows})))
            self.assertEqual(str(caught.exception),
                             "Протоколы прогонов различаются: сравнивать можно прогоны с одними и теми же передачами")
        # The order of the objects is the order of a file: it means nothing.
        reversed_run = load_pilot(artifact(SEEN_SPECS, SEEN_LEVELS, {"transmissions": PILOT_ROWS[::-1]}))
        self.assertEqual(compare_pilots(self.first, reversed_run), compare_pilots(self.first, self.second))

    def test_conditions_are_carried_side_by_side(self):
        one = {"transmissions": PILOT_ROWS, "conditions": {"antenna": "штырь\n", "receiver": "tinySA Ultra"}}
        two = {"transmissions": PILOT_ROWS, "conditions": {"receiver": "RTL-SDR", "site": "комната 12"}}
        comparison = compare_pilots(load_pilot(artifact(PILOT_SPECS, PILOT_LEVELS, one)),
                                    load_pilot(artifact(SEEN_SPECS, SEEN_LEVELS, two)))
        self.assertEqual(comparison["conditions"], {"first": {"receiver": "tinySA Ultra", "antenna": "штырь\n"},
                                                    "second": {"receiver": "RTL-SDR", "site": "комната 12"}})
        # In the order of the report, whatever the order of the keys in the files; a line feed is not a line.
        self.assertIn("Условия прогонов: первый | второй.\n- Приёмник: tinySA Ultra | RTL-SDR\n- Антенна: штырь\\x0a"
                      " | —\n- Площадка: — | комната 12\n\nПолнота", render_comparison(comparison))
        self.assertNotIn("штырь\n", render_comparison(comparison))
        self.assertIn("different_conditions", codes(comparison))
        self.assertIn(DIFFERENT_CONDITIONS_TEXT, render_comparison(comparison))
        # One run without conditions: said so, and it is a limit.
        half = compare_pilots(self.first, load_pilot(artifact(SEEN_SPECS, SEEN_LEVELS, two)))
        self.assertIn("\n- Площадка: — | комната 12\nУсловия первого прогона не записаны.\n\n", render_comparison(half))
        self.assertEqual(codes(half)[-1], "no_conditions")
        self.assertIn(NO_CONDITIONS_TEXT, render_comparison(half))

    def test_hops_are_compared_transmitter_by_transmitter(self):
        # T1 hops from the packet B to the packet C: one hop caught in the first run, two in the second.
        rows = [dict(row, group="T1") if row["id"] in ("B", "C") else row for row in PILOT_ROWS]
        comparison = compare_pilots(load_pilot(artifact(PILOT_SPECS, PILOT_LEVELS, {"transmissions": rows})),
                                    load_pilot(artifact(SEEN_SPECS, SEEN_LEVELS, {"transmissions": rows})))
        self.assertEqual(comparison["groups"], {"T1": {"first": {"hops": 2, "caught": 1}, "second": {"hops": 2, "caught": 2}}})
        self.assertIn('\nСкачки частоты.\n- "T1": поймано 1 из 2 скачков против 2 из 2 скачков.\n\nЛожные тревоги.',
                      render_comparison(comparison))

    def test_false_alarms_and_their_rate_per_day(self):
        # Two recordings of an hour and a sample nobody transmitted: the rate per day stands next to each count.
        specs = [((0, 0), (0, 100)), ((3600, 0), (3600, 100))]
        levels = [[-90.0, -70.0, -90.0], [-90.0, -90.0, -70.0]]
        rows = [transmission("K", "carrier", (0, 0), (3600, 100), 100_000_000)]
        long_run = artifact(specs, levels, {"transmissions": rows})
        comparison = compare_pilots(load_pilot(long_run), load_pilot(long_run))
        self.assertEqual(comparison["false_alarms"], {"first": 2, "second": 2})
        rate = 2 * 86400 / 3600.1
        self.assertIn(f"Ложные тревоги. 2 против 2 (отсчётов выше порога без объяснения протоколом); Первый прогон: "
                      f"в сутки {rate}; Второй прогон: в сутки {rate}.", render_comparison(comparison))
        # A run without false alarms says nothing about a rate, and without a class seen there is no latency section.
        quiet = compare_pilots(self.second, self.second)
        self.assertIn("Ложные тревоги. 0 против 0 (отсчётов выше порога без объяснения протоколом).\n\nЗадержка",
                      render_comparison(quiet))
        unseen = compare_pilots(load_pilot(BLIND), load_pilot(BLIND))
        self.assertNotIn("\nЗадержка (медианы).\n", render_comparison(unseen))

    def test_text_of_the_hand_calculated_comparison(self):
        text = render_comparison(compare_pilots(self.first, self.second))
        self.assertEqual(text, TEXT)
        for phrase in FORBIDDEN:
            self.assertNotIn(phrase, text)
        for needed in ("Вердикт не выносит расчёт", "интервал 95 %", "Задержка дана интервалом", "Разность — "
                        "полнота первого прогона минус полнота второго"):
            self.assertIn(needed, text)

    def test_names_from_the_protocol_cannot_add_a_line(self):
        rows = [dict(row, **{"class": "line\n\x1b[31m"}) if row["id"] == "B" else row for row in PILOT_ROWS]
        text = render_comparison(compare_pilots(load_pilot(artifact(PILOT_SPECS, PILOT_LEVELS, {"transmissions": rows})),
                                                load_pilot(artifact(SEEN_SPECS, SEEN_LEVELS, {"transmissions": rows}))))
        # The name of a class is printed as the pilot prints it: its control characters as their codes.
        self.assertIn("- line\\x0a\\x1b[31m: обнаружено 1 из 1", text)
        # The line feeds of the report are its own: no other control character reaches it.
        self.assertNotRegex(text, r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")

    def test_the_comparison_shares_no_mutable_object_with_the_runs(self):
        comparison = compare_pilots(self.first, self.second)
        snapshot = json.loads(encode(comparison))
        self.first["result"]["classes"]["short_packet"]["missed"].append("A")
        self.first["result"]["recording"]["sweeps"] = 99
        self.first["result"]["alerts"]["false"] = 7
        self.assertEqual(json.loads(encode(comparison)), snapshot)


class ComparisonLoadTests(unittest.TestCase):
    def test_artifact_round_trip(self):
        artifact_bytes = export_json(MISSED, SEEN)
        data = json.loads(artifact_bytes)["data"]
        self.assertEqual(list(data), ["first", "second", "comparison"])
        self.assertEqual((data["first"], data["second"]), (json.loads(MISSED)["data"], json.loads(SEEN)["data"]))
        self.assertEqual(export_json(artifact_bytes), artifact_bytes)
        self.assertEqual(load_comparison(artifact_bytes), data)
        self.assertEqual(load_comparison(MISSED, SEEN), data)
        from_runs = export_text(MISSED, SEEN).splitlines()
        from_artifact = export_text(artifact_bytes).splitlines()
        self.assertEqual(from_runs[:-1], TEXT.rstrip("\n").split("\n"))
        self.assertEqual(from_artifact[:-1], from_runs[:-1])
        self.assertEqual(from_runs[-1], "Источник: первый — " + PILOT_FORMAT + ", SHA-256 "
                         + hashlib.sha256(MISSED).hexdigest() + "; второй — " + PILOT_FORMAT + ", SHA-256 "
                         + hashlib.sha256(SEEN).hexdigest() + ".")
        self.assertEqual(from_artifact[-1], "Источник: первый — " + PILOT_FORMAT + ", SHA-256 "
                         + hashlib.sha256(encode({"format": PILOT_FORMAT, "format_version": 1, "data": data["first"]})).hexdigest()
                         + "; второй — " + PILOT_FORMAT + ", SHA-256 "
                         + hashlib.sha256(encode({"format": PILOT_FORMAT, "format_version": 1, "data": data["second"]})).hexdigest() + ".")

    def test_recorded_comparison_is_verified_by_recomputation(self):
        artifact_bytes = export_json(MISSED, SEEN)

        def separated(value):
            value["data"]["comparison"]["classes"]["short_packet"]["difference"]["excludes_zero"] = True

        def interval(value):
            value["data"]["comparison"]["classes"]["burst"]["difference"]["newcombe_95"] = [-0.5, 0.5]

        def counts(value):
            value["data"]["comparison"]["classes"]["short_packet"]["second"]["detected"] = 1

        def alarms(value):
            value["data"]["comparison"]["false_alarms"]["second"] = 3

        def limit(value):
            value["data"]["comparison"]["not_established"].pop()

        def conditions(value):
            # The runs recorded no conditions; the comparison says they did.
            value["data"]["comparison"]["conditions"]["first"] = {"site": "комната 12"}

        def run(value):
            value["data"]["comparison"]["runs"][0]["threshold_dbm"] = -75

        for name, mutate in (("separated", separated), ("interval", interval), ("counts", counts), ("alarms", alarms),
                             ("limit", limit), ("conditions", conditions), ("run", run)):
            with self.subTest(case=name):
                for reader in (load_comparison, export_text, export_json):
                    with self.assertRaises(ValueError) as caught:
                        reader(rewritten(artifact_bytes, mutate))
                    self.assertEqual(str(caught.exception), "Записанное сравнение не совпадает с пересчитанным")

        def result(value):
            # A run inside the artifact no longer agrees with its own recording.
            value["data"]["first"]["result"]["alerts"]["false"] = 0

        with self.assertRaisesRegex(ValueError, "Записанный результат не совпадает с пересчитанным"):
            load_comparison(rewritten(artifact_bytes, result))

        def shape(value):
            del value["data"]["second"]

        with self.assertRaisesRegex(ValueError, "Некорректный артефакт сравнения"):
            load_comparison(rewritten(artifact_bytes, shape))
        # Another order of the keys of the file is the same file.
        reordered = json.dumps(json.loads(artifact_bytes), ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.assertEqual(load_comparison(reordered), json.loads(artifact_bytes)["data"])

    def test_the_runs_must_be_result_artifacts(self):
        recording_bytes = recording()[0]
        for first, second, refusal in (
                (recording_bytes, SEEN, "Первый файл должен быть артефактом результата пилота"),
                (MISSED, recording_bytes, "Второй файл должен быть артефактом результата пилота"),
                (MISSED, protocol_of({"transmissions": PILOT_ROWS}), "Второй файл должен быть артефактом результата пилота"),
                (export_json(MISSED, SEEN), SEEN, "Первый файл должен быть артефактом результата пилота")):
            with self.subTest(head=first[:40]):
                with self.assertRaises(ValueError) as caught:
                    load_comparison(first, second)
                self.assertEqual(str(caught.exception), refusal)
        # One result artifact alone is not a comparison.
        with self.assertRaisesRegex(ValueError, "Нужен и второй прогон: два артефакта результата пилота или один "
                                                "артефакт сравнения"):
            load_comparison(MISSED)
        for raw in (b"", b"[]", b"\xff", encode({"format": FORMAT, "format_version": 2, "data": {}}),
                    encode({"format": "openradioinspector-sweep-comparison", "format_version": 1, "data": {}}),
                    encode({"format": FORMAT, "format_version": 1, "data": {"first": 1}})):
            with self.subTest(head=raw[:50]):
                for reader in (lambda: load_comparison(raw), lambda: export_text(raw), lambda: export_json(raw)):
                    with self.assertRaises(ValueError) as caught:
                        reader()
                    message = str(caught.exception)
                    self.assertRegex(message, "[А-Яа-яЁё]")
                    self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
                    self.assertNotRegex(message, r"[\x00-\x1f\x7f-\x9f]")
        with self.assertRaises(ValueError) as caught:
            load_comparison(b" " * (2_100_000 + 1), SEEN)
        self.assertEqual(str(caught.exception), "Файл превышает 2 100 000 байт")

    def test_a_changed_protocol_of_a_run_is_refused_as_a_protocol(self):
        def unseen(value):
            value["data"]["second"]["protocol"]["transmissions"][0]["ended_at"] = at(7, 0)

        with self.assertRaisesRegex(ValueError, "Объект протокола вне периода записи"):
            load_comparison(rewritten(export_json(MISSED, SEEN), unseen))
        # The same protocols with different conditions compare; a run that does not score is refused before.
        def broken(value):
            value["data"]["second"]["result"]["protocol"]["emitting"] = 0

        with self.assertRaisesRegex(ValueError, "Записанный результат не совпадает с пересчитанным"):
            load_comparison(rewritten(export_json(MISSED, SEEN), broken))

    def test_json_that_could_not_be_read_back_is_refused(self):
        with patch.object(pilot_compare, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
            export_json(MISSED, SEEN)
        self.assertEqual(str(caught.exception), "JSON превышает 2 100 000 байт; сохраните текст или меньшие окна")


class ComparisonCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "first.json").write_bytes(MISSED)
        (self.root / "second.json").write_bytes(SEEN)
        self.errors = io.StringIO()

    def run_command(self, *arguments, source="first.json"):
        with patch("sys.stderr", self.errors):
            code = main([str(self.root / source), *arguments])
        message = self.errors.getvalue()
        self.errors.seek(0)
        self.errors.truncate(0)
        return code, message

    def test_text_is_written_by_default_and_json_with_the_option(self):
        target = self.root / "comparison.txt"
        code, error = self.run_command(str(self.root / "second.json"), "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), export_text(MISSED, SEEN).encode("utf-8"))
        artifact = self.root / "comparison.json"
        code, error = self.run_command(str(self.root / "second.json"), "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), export_json(MISSED, SEEN))
        again = self.root / "again.json"
        code, error = self.run_command("--output", str(again), "--json", source="comparison.json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), artifact.read_bytes())
        check = self.root / "check.txt"
        code, error = self.run_command("--output", str(check), source="comparison.json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), export_text(artifact.read_bytes()).encode("utf-8"))

    def test_a_lone_result_is_refused(self):
        target = self.root / "comparison.txt"
        code, error = self.run_command("--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Нужен и второй прогон: два артефакта результата пилота "
                                            "или один артефакт сравнения\n"))
        (self.root / "other.json").write_bytes(recording()[0])
        code, error = self.run_command(str(self.root / "other.json"), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Второй файл должен быть артефактом результата пилота\n"))
        self.assertFalse(target.exists())

    def test_an_existing_output_is_never_replaced_and_a_failed_write_leaves_nothing(self):
        target = self.root / "comparison.txt"
        target.write_text("хранится", encoding="utf-8")
        arguments = (str(self.root / "second.json"), "--output", str(target))
        code, error = self.run_command(*arguments)
        self.assertEqual(code, 2)
        self.assertEqual(error, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие файлы "
                                "не заменяются\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "хранится")
        target.unlink()
        for name in ("os.link", "os.fsync"):
            with self.subTest(name=name), patch(f"radioinspector.pilot_compare.{name}", side_effect=OSError(name)):
                code, error = self.run_command(*arguments)
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith("Ошибка экспорта: "), error)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["first.json", "second.json"])


if __name__ == "__main__":
    unittest.main()
