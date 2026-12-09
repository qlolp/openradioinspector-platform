"""Pilot metrics for controlled transmissions and their verified export: synthetic data only, no hardware."""
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import pilot_export
from radioinspector.contracts import Sweep, parse_time, to_primitive
from radioinspector.intercept_export import FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, load_window
from radioinspector.occupancy_export import MAX_ARTIFACT_BYTES, MAX_MESSAGE_CHARS
from radioinspector.pilot_export import (
    FORMAT, PROTOCOL_FORMAT, export_json, export_text, load_pilot, load_protocol, main,
)
from radioinspector.pilot_metrics import (
    HOP_TEXT, LIMITS, MAX_EXAMPLES, MAX_TRANSMISSIONS, METHOD, NO_CONDITIONS_TEXT, NO_RATE_TEXT, protocol_durations,
    render_pilot, score_pilot, validate_protocol, wilson_interval,
)
from radioinspector.sweep_context import calculate_sweep_context
from radioinspector.sweep_intercept import summarize_intercept


FIXTURES = Path(__file__).parent / "fixtures"
BASE = datetime(2026, 11, 8, tzinfo=timezone.utc)
GRID = [100_000_000, 100_100_000, 100_200_000]
# (start, end) of each sweep as (seconds, milliseconds) after BASE, and the dBm levels of its three bins.
# The hand-calculated pilot: a carrier on all the time, a packet seen by one sweep, a packet between
# two sweeps, a burst caught by the next sweep, and a sample nobody transmitted.
PILOT_SPECS = [((0, 0), (0, 500)), ((2, 0), (2, 250)), ((3, 0), (4, 0)), ((6, 0), (6, 500))]
PILOT_LEVELS = [[-60.0, -90.0, -90.0], [-60.0, -90.0, -70.0], [-60.0, -90.0, -70.0], [-60.0, -75.0, -90.0]]
PILOT_THRESHOLD = -80
PILOT_TEXT = "\n".join([
    "Метрики пилота по контрольным передачам",
    "",
    "Сравнивает то, что увидел детектор по записи, с тем, что передавалось по протоколу. Относится к этим "
    "передачам в этих условиях и на другие не переносится.",
    "",
    "Запись: с 2026-11-08T00:00:00Z по 2026-11-08T00:00:06.500000Z, 6.5 с; 4 свипа; диапазон 100 МГц–100.2 МГц, "
    "3 частотных отсчёта; уровни в dBm. Детектор — отсчёт строго выше порога -80 dBm. Протокол: 5 объектов, "
    "из них излучают 4.",
    "",
    "Полнота обнаружения по классам.",
    "- burst: обнаружено 1 из 1 (100 %, интервал 95 %: 20.7–100 %); расчёт по времени 0–41.67 %; увидели 1 свип; "
    "задержка от 0.2 до 0.25 с (медианы), наибольшая возможная 0.25 с.",
    "- continuous: обнаружено 1 из 1 (100 %, интервал 95 %: 20.7–100 %); расчёт по времени 100–100 %; увидели "
    "4 свипа; задержка от 0 до 0.5 с (медианы), наибольшая возможная 0.5 с.",
    "- short_packet: обнаружено 1 из 2 (50 %, интервал 95 %: 9.5–90.5 %); расчёт по времени 3.75–46.67 %; "
    'пропущены: "C"; увидели 1 свип; задержка от 0 до 0.1 с (медианы), наибольшая возможная 0.1 с.',
    "",
    "Ложные тревоги. Отсчётов выше порога 7: протокол объясняет 6, без объяснения 1 (100.1 МГц — 1); первые: "
    'свип "sweep-4", 100.1 МГц.',
    "",
    "Отрицательный контроль. Неизлучающих 1 объект; отсчётов выше порога на них без объяснения протоколом — "
    "0 событий.",
    "",
    "Что этим не доказано.",
    *(f"- {text}" for _, text in LIMITS),
    "- " + NO_CONDITIONS_TEXT,
    "- " + NO_RATE_TEXT,
    "",
])
KEYS_TEXT = ("Каждый объект протокола содержит id, class, started_at, ended_at, frequency_hz и emitting "
             "и может содержать ещё level_dbm, position и group")
CONDITIONS_TEXT = ("conditions должен быть объектом с ключами receiver, serial_number, firmware, gain, antenna, "
                   "site, time_source, software и notes")
# By hand, in whole microseconds over the cycles of 2, 1 and 3 s: the same window as the intercept estimates.
UPPER_B = float(Fraction(2_050_000, 6_000_000))
UPPER_C = float(Fraction(3_550_000, 6_000_000))
WILSON_ALL = [0.20654931437723745, 1.0]
WILSON_HALF = [0.09453120573423074, 0.9054687942657693]
FORBIDDEN = ("гарантирован", "устройств нет", "отсутствуют устройства", "безопасн", "чистая эталонная", " p = ", "p=")
REQUIRED = ("Относится к этим передачам в этих условиях", "интервал 95 %", "Задержка дана интервалом")


def at(seconds, milliseconds=0):
    return to_primitive(BASE + timedelta(seconds=seconds, milliseconds=milliseconds))


def recording(specs=PILOT_SPECS, levels=PILOT_LEVELS, grid=GRID, durations=(0.125, 1.0)):
    """An intercept artifact of sweeps recorded (start, end) after BASE, and its data."""
    sweeps = []
    for number, ((start, end), row) in enumerate(zip(specs, levels), start=1):
        sweeps.append(Sweep.from_dict({
            "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
            "interval": {"started_at": at(*start), "ended_at": at(*end)},
            "frequencies_hz": grid, "levels": list(row), "level_unit": "dBm", "settings": {"rbw_hz": 10_000},
        }))
    context = calculate_sweep_context("session", sweeps[0], [], sweeps[1:], before=0, after=len(sweeps) - 1)
    data = dict(context, durations_seconds=list(durations), intercept=summarize_intercept(context, list(durations)))
    return encode({"format": INTERCEPT_FORMAT, "format_version": 1, "data": data}), data


def transmission(name, category, start, end, hz, emitting=True, **extra):
    """An object of the protocol so many (seconds, milliseconds) after BASE, with what else it may say."""
    return {"id": name, "class": category, "started_at": at(*start), "ended_at": at(*end), "frequency_hz": hz,
            "emitting": emitting, **extra}


PILOT_ROWS = [
    transmission("A", "continuous", (0, 0), (6, 500), 100_000_000),
    transmission("B", "short_packet", (2, 100), (2, 200), 100_200_000),
    transmission("C", "short_packet", (2, 300), (2, 900), 100_200_000),
    transmission("D", "burst", (2, 800), (3, 50), 100_200_000),
    transmission("N", "negative", (5, 0), (5, 500), 100_100_000, emitting=False),
]


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def protocol(*rows):
    return encode({"format": PROTOCOL_FORMAT, "format_version": 1, "data": {"transmissions": list(rows)}})


def rewritten(artifact, mutate):
    """The artifact with its parsed value changed by ``mutate`` and encoded again."""
    value = json.loads(artifact)
    mutate(value)
    return encode(value)


def scored(rows=PILOT_ROWS, specs=PILOT_SPECS, levels=PILOT_LEVELS, grid=GRID, threshold=PILOT_THRESHOLD):
    return score_pilot(recording(specs, levels, grid)[1], {"transmissions": list(rows)}, threshold)


def codes(result):
    return [entry["code"] for entry in result["not_established"]]


def fixture_envelope(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


def fixture_carrier(data):
    """A carrier on the first bin of the fixture over its whole recorded period."""
    return {"id": "K", "class": "carrier", "started_at": data["items"][0]["interval"]["started_at"],
            "ended_at": data["items"][-1]["interval"]["ended_at"], "frequency_hz": data["frequencies_hz"][0],
            "emitting": True}


class PilotScoringTests(unittest.TestCase):
    def test_alerts_match_the_hand_calculation(self):
        result = scored()
        self.assertEqual(result["alerts"], {
            "above_threshold": 7, "explained": 6, "false": 1, "per_bin": [0, 1, 0],
            "top_bins": [{"offset": 1, "frequency_hz": 100_100_000, "count": 1}],
            "first": [{"sweep_id": "sweep-4", "frequency_hz": 100_100_000}],
            "observation_seconds": 6.5, "per_day": None,
        })
        self.assertEqual(result["negative_controls"], {"objects": 1, "events": 0})
        self.assertEqual(result["protocol"], {"objects": 5, "emitting": 4})
        self.assertEqual(result["recording"], {
            "started_at": "2026-11-08T00:00:00Z", "ended_at": "2026-11-08T00:00:06.500000Z",
            "duration_seconds": 6.5, "sweeps": 4, "bins": 3, "min_hz": 100_000_000, "max_hz": 100_200_000,
            "level_unit": "dBm",
        })
        self.assertEqual((result["method"], result["threshold_dbm"], result["comparison"]),
                         (METHOD, -80.0, "strictly_greater"))

    def test_completeness_latency_and_duplicates_by_class(self):
        classes = scored()["classes"]
        self.assertEqual(sorted(classes), ["burst", "continuous", "short_packet"])
        self.assertEqual(classes["continuous"], {
            "transmitted": 1, "detected": 1, "pd": 1.0, "wilson_95": WILSON_ALL, "missed": [],
            "detecting_sweeps": {"min": 4, "median": 4, "max": 4},
            "latency_min_seconds": {"min": 0.0, "median": 0.0, "max": 0.0},
            "latency_max_seconds": {"min": 0.5, "median": 0.5, "max": 0.5},
            "timing_at_least_median": 1.0, "timing_at_most_median": 1.0,
        })
        self.assertEqual(classes["short_packet"], {
            "transmitted": 2, "detected": 1, "pd": 0.5, "wilson_95": WILSON_HALF, "missed": ["C"],
            "detecting_sweeps": {"min": 1, "median": 1, "max": 1},
            "latency_min_seconds": {"min": 0.0, "median": 0.0, "max": 0.0},
            "latency_max_seconds": {"min": 0.1, "median": 0.1, "max": 0.1},
            "timing_at_least_median": 0.0375, "timing_at_most_median": (UPPER_B + UPPER_C) / 2,
        })
        # 0.2–0.25 s: the burst starts 0.2 s before the sweep that sees it and ends 0.05 s after its start.
        self.assertEqual(classes["burst"]["latency_min_seconds"], {"min": 0.2, "median": 0.2, "max": 0.2})
        self.assertEqual(classes["burst"]["latency_max_seconds"], {"min": 0.25, "median": 0.25, "max": 0.25})
        self.assertEqual((classes["burst"]["timing_at_least_median"], classes["burst"]["timing_at_most_median"]),
                         (0.0, float(Fraction(2_500_000, 6_000_000))))

    def test_every_transmission_is_reported(self):
        rows = scored()["transmissions"]
        self.assertEqual([(row["id"], row["class"], row["detected"], row["detecting_sweeps"]) for row in rows],
                         [("A", "continuous", True, 4), ("B", "short_packet", True, 1),
                          ("C", "short_packet", False, 0), ("D", "burst", True, 1)])
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(by_id["C"]["latency_min_seconds"], None)
        self.assertEqual(by_id["C"]["latency_max_seconds"], None)
        self.assertEqual([row["duration_seconds"] for row in rows], [6.5, 0.1, 0.6, 0.25])
        # The estimate is the one of the intercept bounds at the duration of each transmission.
        window = recording()[1]
        for row in rows:
            estimate = summarize_intercept(window, [row["duration_seconds"]])["intercept"][0]
            self.assertEqual(row["timing"], {"at_least": estimate["lower"], "at_most": estimate["upper"]})
        self.assertEqual(by_id["B"]["timing"], {"at_least": 0.0, "at_most": UPPER_B})
        self.assertEqual(by_id["C"]["timing"], {"at_least": 0.075, "at_most": UPPER_C})

    def test_a_level_equal_to_the_threshold_is_not_a_detection(self):
        result = scored([transmission("E", "carrier", (0, 0), (0, 100), 100_100_000)],
                        specs=[((0, 0), (0, 500))], levels=[[-80, -80, -80]])
        self.assertEqual(result["classes"]["carrier"]["detected"], 0)
        self.assertEqual(result["alerts"]["above_threshold"], 0)
        self.assertEqual(result["classes"]["carrier"]["wilson_95"][0], 0.0)
        self.assertAlmostEqual(result["classes"]["carrier"]["wilson_95"][1], 0.7934506856227625)

    def test_a_sweep_that_only_touches_the_transmission_counts(self):
        # The sweep ends exactly when the transmission starts: its sample may still fall inside it.
        result = scored([transmission("T", "touch", (0, 500), (0, 600), 100_000_000)])
        row = result["transmissions"][0]
        self.assertEqual((row["detected"], row["detecting_sweeps"]), (True, 1))
        self.assertEqual((row["latency_min_seconds"], row["latency_max_seconds"]), (0.0, 0.0))

    def test_a_repeated_grid_frequency_is_observed_by_each_of_its_bins(self):
        grid = [100_000_000, 100_000_000, 100_200_000]
        result = scored([transmission("R", "repeat", (2, 100), (2, 200), 100_000_000)],
                        specs=PILOT_SPECS[:2], levels=[[-90, -90, -90], [-90, -70, -70]], grid=grid)
        self.assertEqual(result["transmissions"][0]["detected"], True)
        self.assertEqual(result["alerts"], {
            # The sample of the second bin of 100 MHz is explained; the one of 100.2 MHz is not.
            "above_threshold": 2, "explained": 1, "false": 1, "per_bin": [0, 0, 1],
            "top_bins": [{"offset": 2, "frequency_hz": 100_200_000, "count": 1}],
            "first": [{"sweep_id": "sweep-2", "frequency_hz": 100_200_000}],
            "observation_seconds": 2.25, "per_day": None,
        })

    def test_an_event_on_a_silent_object_is_a_false_alarm(self):
        silent = transmission("S", "negative", (6, 0), (6, 500), 100_100_000, emitting=False)
        result = scored([silent])
        self.assertEqual(result["negative_controls"], {"objects": 1, "events": 1})
        # The carrier and the packets are not in this protocol: all seven alerts stand unexplained.
        self.assertEqual((result["alerts"]["explained"], result["alerts"]["false"]), (0, 7))
        self.assertEqual(result["classes"], {})

    def test_a_legitimate_signal_listed_in_the_protocol_is_explained(self):
        legitimate = transmission("AP", "legitimate", (0, 0), (6, 500), 100_100_000)
        alerts = scored([*PILOT_ROWS, legitimate])["alerts"]
        self.assertEqual((alerts["above_threshold"], alerts["explained"], alerts["false"]), (7, 7, 0))
        self.assertNotIn("no_rate", codes(scored([*PILOT_ROWS, legitimate])))

    def test_two_packets_inside_one_sweep_are_credited_together(self):
        # The sweep 2.0–2.25 s holds the sample of the packet B. The packet that follows it inside
        # the same sweep is credited by that sample too: the pilot cannot tell them apart. A packet
        # between two sweeps stays unseen, next to B or without it.
        neighbour = transmission("B2", "short_packet", (2, 210), (2, 240), 100_200_000)
        apart = transmission("B3", "short_packet", (2, 300), (2, 330), 100_200_000)
        self.assertEqual(scored([neighbour, apart])["classes"]["short_packet"]["missed"], ["B3"])
        entry = scored([*PILOT_ROWS, neighbour, apart])["classes"]["short_packet"]
        self.assertEqual((entry["detected"], entry["transmitted"], entry["missed"]), (2, 4, ["C", "B3"]))
        self.assertEqual(entry["detecting_sweeps"], {"min": 1, "median": 1, "max": 1})
        self.assertIn("попавшие в один свип, не различаются", render_pilot(scored([*PILOT_ROWS, neighbour])))

    def test_the_wilson_interval_is_exact_at_the_edges(self):
        # Without a success the lower bound is 0, with all of them the upper bound is 1, not a digit below.
        self.assertEqual(wilson_interval(0, 20)[0], 0.0)
        self.assertEqual(wilson_interval(20, 20)[1], 1.0)
        self.assertEqual(wilson_interval(10, 10)[1], 1.0)
        for total in (1, 2, 3, 7, 20, 40):
            for detected in range(total + 1):
                lower, upper = wilson_interval(detected, total)
                self.assertTrue(0.0 <= lower <= detected / total <= upper <= 1.0, (detected, total, lower, upper))

    def test_the_median_of_two_latencies_is_taken_in_whole_microseconds(self):
        # Two packets seen by one sweep 2.0–2.35 s: the upper bounds of their latency are 0.1 s and 0.05 s.
        # The mean of the two floats is not 0.075, the mean of the microseconds is.
        rows = [transmission("B", "short_packet", (2, 100), (2, 200), 100_200_000),
                transmission("B2", "short_packet", (2, 300), (2, 350), 100_200_000)]
        result = scored(rows, specs=[((2, 0), (2, 350))], levels=[[-90.0, -90.0, -70.0]])
        self.assertEqual(result["classes"]["short_packet"]["latency_max_seconds"],
                         {"min": 0.05, "median": 0.075, "max": 0.1})
        self.assertIn("задержка от 0 до 0.075 с (медианы), наибольшая возможная 0.1 с", render_pilot(result))

    def test_a_rate_per_day_needs_an_hour_of_recording(self):
        long_specs = [((0, 0), (0, 100)), ((3600, 0), (3600, 100))]
        result = scored([transmission("E", "packet", (0, 0), (0, 50), 100_000_000)],
                        specs=long_specs, levels=[[-60.0, -90.0, -90.0], [-90.0, -70.0, -90.0]])
        self.assertEqual(result["alerts"]["false"], 1)
        self.assertEqual(result["alerts"]["observation_seconds"], 3600.1)
        self.assertEqual(result["alerts"]["per_day"], 86400 / 3600.1)
        self.assertNotIn("no_rate", codes(result))
        self.assertNotIn(NO_RATE_TEXT, render_pilot(result))
        self.assertIn("В сутки: 23.99", render_pilot(result))

    def test_without_cycles_there_is_no_timing_estimate(self):
        result = scored([transmission("E", "packet", (0, 100), (0, 200), 100_000_000)],
                        specs=[((0, 0), (0, 500))], levels=[[-60.0, -90.0, -90.0]])
        self.assertEqual(result["transmissions"][0]["timing"], {"at_least": None, "at_most": None})
        self.assertEqual(result["classes"]["packet"]["timing_at_least_median"], None)
        self.assertIn("расчёт по времени не оценивается", render_pilot(result))

    def test_completeness_is_broken_down_by_level_and_by_position(self):
        # By hand on the recording of the pilot: A, B and D are seen, C is missed. The level and the
        # position cut the same transmissions each in its own way; nothing is averaged into one share.
        rows = [dict(row, level_dbm=level, position=place) for row, level, place in (
            (PILOT_ROWS[0], -40.0, "дверь"), (PILOT_ROWS[1], -90, "окно"), (PILOT_ROWS[2], -90, "окно"),
            (PILOT_ROWS[3], -90, "стена"))]
        result = scored(rows)
        counted = lambda groups: [(name, entry["transmitted"], entry["detected"], entry["missed"])
                                  for name, entry in groups.items()]
        self.assertEqual(counted(result["levels"]), [("-90", 3, 2, ["C"]), ("-40", 1, 1, [])])
        self.assertEqual(counted(result["positions"]), [("дверь", 1, 1, []), ("окно", 2, 1, ["C"]), ("стена", 1, 1, [])])
        text = render_pilot(result)
        self.assertIn("\n\nПолнота обнаружения по уровням.\n- уровень -90 dBm: обнаружено 2 из 3 (66.7 %, интервал 95 %: "
                      "20.8–93.9 %)", text)
        self.assertIn("\n- уровень -40 dBm: обнаружено 1 из 1 (100 %, интервал 95 %: 20.7–100 %)", text)
        self.assertIn("\n\nПолнота обнаружения по положениям.\n- положение дверь: обнаружено 1 из 1", text)
        self.assertIn("\n- положение окно: обнаружено 1 из 2 (50 %, интервал 95 %: 9.5–90.5 %)", text)
        self.assertIn("\n- положение стена: обнаружено 1 из 1", text)

    def test_nothing_is_broken_down_where_nothing_is_said(self):
        result = scored()
        self.assertEqual((result["levels"], result["positions"], result["groups"]), (None, None, None))
        text = render_pilot(result)
        for phrase in ("по уровням", "по положениям", "Скачки частоты"):
            self.assertNotIn(phrase, text)
        self.assertNotIn("hop_share", codes(result))

    def test_hops_are_counted_by_transmitter(self):
        # T1 hops from B (2.1–2.2 s, seen by the sweep 2.0–2.25 s) to C (2.3–2.9 s, between the
        # sweeps). T2 is the burst D alone (2.8–3.05 s, seen by the sweep 3.0–4.0 s). The first hop
        # caught is placed from the first hop of its transmitter: 0–0.1 s for T1 and 0.2–0.25 s for T2.
        rows = [PILOT_ROWS[0], dict(PILOT_ROWS[1], group="T1"), dict(PILOT_ROWS[2], group="T1"),
                dict(PILOT_ROWS[3], group="T2")]
        result = scored(rows)
        self.assertEqual(result["groups"], {
            "T1": {"hops": 2, "caught": 1, "share": 0.5, "missed": ["C"],
                   "first_hop_latency_min_seconds": 0.0, "first_hop_latency_max_seconds": 0.1},
            "T2": {"hops": 1, "caught": 1, "share": 1.0, "missed": [],
                   "first_hop_latency_min_seconds": 0.2, "first_hop_latency_max_seconds": 0.25},
        })
        text = render_pilot(result)
        self.assertIn('\n\nСкачки частоты.\n- "T1": поймано 1 из 2 скачков; пропущены: "C"; первый пойман через 0–0.1 с '
                      "после начала первого.", text)
        self.assertIn('\n- "T2": поймано 1 из 1 скачка; первый пойман через 0.2–0.25 с после начала первого.', text)
        self.assertIn("hop_share", codes(result))
        self.assertIn("- " + HOP_TEXT, text)

    def test_the_first_hop_caught_is_placed_from_the_first_hop_and_may_be_none(self):
        # T3 starts with the missed C (2.3–2.9 s) and goes on with a packet of 3.3–3.6 s, seen by the
        # sweep 3.0–4.0 s: a second later. T4 is two packets between the sweeps: nothing is caught.
        later = transmission("E", "burst", (3, 300), (3, 600), 100_200_000, group="T3")
        result = scored([dict(PILOT_ROWS[2], group="T3"), later])
        self.assertEqual((result["groups"]["T3"]["caught"], result["groups"]["T3"]["missed"]), (1, ["C"]))
        self.assertEqual((result["groups"]["T3"]["first_hop_latency_min_seconds"],
                          result["groups"]["T3"]["first_hop_latency_max_seconds"]), (1.0, 1.3))
        second = transmission("C2", "short_packet", (2, 950), (2, 990), 100_200_000, group="T4")
        result = scored([dict(PILOT_ROWS[2], group="T4"), second])
        self.assertEqual((result["groups"]["T4"]["caught"], result["groups"]["T4"]["missed"]), (0, ["C", "C2"]))
        self.assertIsNone(result["groups"]["T4"]["first_hop_latency_min_seconds"])
        self.assertIn('- "T4": поймано 0 из 2 скачков; пропущены: "C", "C2"; ни один скачок не пойман.',
                      render_pilot(result))

    def test_the_hops_of_one_transmitter_do_not_overlap(self):
        # C ends at 2.9 s and D starts at 2.8 s: one transmitter cannot hop both at a time.
        rows = [dict(PILOT_ROWS[2], group="T"), dict(PILOT_ROWS[3], group="T")]
        with self.assertRaises(ValueError) as caught:
            scored(rows)
        self.assertEqual(str(caught.exception), "Скачки одной группы не должны пересекаться по времени")

    def test_conditions_are_reported_and_their_absence_is_a_limit(self):
        conditions = {"antenna": "штырь\n", "receiver": "tinySA Ultra", "serial_number": "SIM-000007", "gain": "auto"}
        protocol = {"transmissions": PILOT_ROWS, "conditions": conditions}
        result = score_pilot(recording()[1], protocol, PILOT_THRESHOLD)
        # In the order of the report, whatever the order of the keys in the file.
        self.assertEqual(result["conditions"], {"receiver": "tinySA Ultra", "serial_number": "SIM-000007",
                                                "gain": "auto", "antenna": "штырь\n"})
        text = render_pilot(result)
        self.assertIn("Условия пилота.\n- Приёмник: tinySA Ultra\n- Серийный номер: SIM-000007\n- Усиление: auto\n"
                      "- Антенна: штырь\\x0a\n\nПолнота обнаружения по классам.", text)
        # The line feed of the antenna name does not become a line of the report.
        self.assertNotIn("штырь\n", text)
        self.assertNotIn("no_conditions", codes(result))
        self.assertIn("no_conditions", codes(scored()))
        self.assertIn(NO_CONDITIONS_TEXT, PILOT_TEXT)
        empty = score_pilot(recording()[1], {"transmissions": PILOT_ROWS, "conditions": {}}, PILOT_THRESHOLD)
        self.assertIsNone(empty["conditions"])
        self.assertIn("no_conditions", codes(empty))

    def test_an_object_the_recording_could_not_see_is_refused(self):
        early = transmission("E", "packet", (-1, 0), (0, 100), 100_000_000)
        late = transmission("L", "packet", (6, 400), (7, 0), 100_000_000)
        for name, row in (("before", early), ("after", late), ("silent before",
                           transmission("N", "negative", (-1, 0), (0, 100), 100_000_000, emitting=False))):
            with self.subTest(case=name), self.assertRaises(ValueError) as caught:
                scored([row])
            self.assertEqual(str(caught.exception),
                             "Объект протокола вне периода записи: вне записи его увидеть не могли")
        off = transmission("F", "packet", (2, 100), (2, 200), 100_150_000)
        with self.assertRaises(ValueError) as caught:
            scored([off])
        self.assertEqual(str(caught.exception),
                         "Объект протокола на частоте вне сетки записи: свип её не измеряет")

    def test_a_threshold_and_a_recording_are_needed(self):
        with self.assertRaises(ValueError) as caught:
            score_pilot(recording()[1], {"transmissions": PILOT_ROWS}, None)
        self.assertEqual(str(caught.exception), "Для метрик пилота нужен порог dBm")
        with self.assertRaises(ValueError) as caught:
            score_pilot(dict(recording()[1], items=[]), {"transmissions": PILOT_ROWS}, -80)
        self.assertEqual(str(caught.exception), "Запись пустая: метрики пилота не считаются")
        for threshold in (float("nan"), float("inf"), "-80", True):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError) as caught:
                score_pilot(recording()[1], {"transmissions": PILOT_ROWS}, threshold)
            self.assertEqual(str(caught.exception), "Порог должен быть конечным числом dBm")

    def test_result_shares_no_mutable_object_with_the_window(self):
        window = recording()[1]
        result = score_pilot(window, {"transmissions": PILOT_ROWS}, -80)
        snapshot = json.loads(encode(result))
        window["items"].clear()
        self.assertEqual(json.loads(encode(result)), snapshot)


class PilotProtocolTests(unittest.TestCase):
    def test_a_protocol_is_a_list_of_objects(self):
        rows = validate_protocol({"transmissions": PILOT_ROWS})
        self.assertEqual([row["id"] for row in rows], ["A", "B", "C", "D", "N"])
        self.assertEqual([row["emitting"] for row in rows], [True, True, True, True, False])
        self.assertEqual(rows[1]["start"].isoformat(), "2026-11-08T00:00:02.100000+00:00")
        self.assertEqual(rows[1]["end"] - rows[1]["start"], timedelta(milliseconds=100))

    def test_the_envelope_of_the_protocol_is_checked(self):
        for data, refusal in (
            ([], "Протокол должен содержать transmissions и может содержать ещё conditions"),
            ({}, "Протокол должен содержать transmissions и может содержать ещё conditions"),
            ({"transmissions": [], "note": "x"}, "Протокол должен содержать transmissions и может содержать ещё conditions"),
            ({"transmissions": [], "conditions": 7}, CONDITIONS_TEXT),
            ({"transmissions": [], "conditions": {"notes": "x", "extra": 1}}, CONDITIONS_TEXT),
            ({"transmissions": [], "conditions": {"gain": " "}}, "Условие gain должно быть непустой строкой не длиннее 120 символов"),
            ({"transmissions": [], "conditions": {"antenna": "x" * 121}},
             "Условие antenna должно быть непустой строкой не длиннее 120 символов"),
            ({"transmissions": [], "conditions": {"site": 7}}, "Условие site должно быть непустой строкой не длиннее 120 символов"),
            ({"transmissions": []}, f"transmissions должен быть списком из 1–{MAX_TRANSMISSIONS} объектов протокола"),
            ({"transmissions": [PILOT_ROWS[0]] * (MAX_TRANSMISSIONS + 1)},
             f"transmissions должен быть списком из 1–{MAX_TRANSMISSIONS} объектов протокола"),
        ):
            with self.subTest(data=data), self.assertRaises(ValueError) as caught:
                validate_protocol(data)
            self.assertEqual(str(caught.exception), refusal)

    def test_every_field_of_an_object_is_checked(self):
        valid = PILOT_ROWS[0]
        cases = [
            ("not an object", ["A"], KEYS_TEXT),
            ("extra field", dict(valid, note="x"), KEYS_TEXT),
            ("no field", {key: value for key, value in valid.items() if key != "class"}, KEYS_TEXT),
            ("level not a number", dict(valid, level_dbm="громко"), "level_dbm должен быть конечным числом dBm"),
            ("boolean level", dict(valid, level_dbm=True), "level_dbm должен быть конечным числом dBm"),
            ("level of a silent object", dict(PILOT_ROWS[4], level_dbm=-90.0),
             "Неизлучающий объект протокола не задаёт level_dbm и group"),
            ("group of a silent object", dict(PILOT_ROWS[4], group="T1"),
             "Неизлучающий объект протокола не задаёт level_dbm и group"),
            ("empty position", dict(valid, position=" "), "position должен быть непустой строкой не длиннее 64 символов"),
            ("long group", dict(valid, group="x" * 65), "group должен быть непустой строкой не длиннее 64 символов"),
            ("position of another type", dict(valid, position=1),
             "position должен быть непустой строкой не длиннее 64 символов"),
            ("empty id", dict(valid, id=" "), "id должен быть непустой строкой не длиннее 128 символов"),
            ("long id", dict(valid, id="x" * 129), "id должен быть непустой строкой не длиннее 128 символов"),
            ("id of another type", dict(valid, id=1), "id должен быть непустой строкой не длиннее 128 символов"),
            ("empty class", dict(valid, **{"class": " "}),
             "class должен быть непустой строкой не длиннее 64 символов"),
            ("long class", dict(valid, **{"class": "x" * 65}),
             "class должен быть непустой строкой не длиннее 64 символов"),
            ("emitting of another type", dict(valid, emitting=1), "emitting должен быть true или false"),
            ("frequency of another type", dict(valid, frequency_hz=100_000_000.0),
             "frequency_hz должен быть целым числом герц в безопасном диапазоне"),
            ("boolean frequency", dict(valid, frequency_hz=True),
             "frequency_hz должен быть целым числом герц в безопасном диапазоне"),
            ("negative frequency", dict(valid, frequency_hz=-1),
             "frequency_hz должен быть целым числом герц в безопасном диапазоне"),
            ("frequency beyond the safe range", dict(valid, frequency_hz=9007199254740992),
             "frequency_hz должен быть целым числом герц в безопасном диапазоне"),
            ("time not a string", dict(valid, started_at=0),
             "Время объекта протокола должно быть ISO-строкой UTC с началом и окончанием"),
            ("time without a zone", dict(valid, started_at="2026-11-08T00:00:00"),
             "Время объекта протокола должно быть ISO-строкой UTC с началом и окончанием"),
            ("spoiled time", dict(valid, started_at="не время " * 40),
             "Время объекта протокола должно быть ISO-строкой UTC с началом и окончанием"),
            ("zero length", dict(valid, ended_at=valid["started_at"]),
             "ended_at объекта протокола должен быть позже started_at"),
            ("ends before it starts", dict(valid, started_at="2026-11-08T00:00:07Z"),
             "ended_at объекта протокола должен быть позже started_at"),
        ]
        for name, row, refusal in cases:
            with self.subTest(case=name), self.assertRaises(ValueError) as caught:
                validate_protocol({"transmissions": [row]})
            self.assertEqual(str(caught.exception), refusal)
            self.assertLessEqual(len(str(caught.exception)), MAX_MESSAGE_CHARS)
        with self.assertRaises(ValueError) as caught:
            validate_protocol({"transmissions": [valid, dict(valid, **{"class": "again"})]})
        self.assertEqual(str(caught.exception), "id объектов протокола должны быть различными")


class PilotTextTests(unittest.TestCase):
    def test_text_of_the_hand_calculated_pilot(self):
        self.assertEqual(render_pilot(scored()), PILOT_TEXT)

    def test_no_text_claims_what_one_run_does_not_establish(self):
        long_specs = [((0, 0), (0, 100)), ((3600, 0), (3600, 100))]
        results = [
            scored(),
            scored([transmission("E", "packet", (0, 100), (0, 200), 100_000_000)],
                   specs=[((0, 0), (0, 500))], levels=[[-60.0, -90.0, -90.0]]),
            scored([transmission("E", "packet", (0, 0), (0, 50), 100_000_000)],
                   specs=long_specs, levels=[[-60.0, -90.0, -90.0], [-90.0, -70.0, -90.0]]),
            scored([transmission("M", "missed", (5, 0), (5, 100), 100_000_000)]),
            scored([transmission("S", "negative", (6, 0), (6, 500), 100_100_000, emitting=False)]),
        ]
        texts = [render_pilot(result) for result in results]
        for text in texts:
            lowered = text.lower()
            for phrase in FORBIDDEN:
                self.assertNotIn(phrase.lower(), lowered, phrase)
            for phrase in REQUIRED:
                self.assertIn(phrase, text)
            self.assertNotRegex(text, r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
        self.assertIn("Излучающих передач в протоколе нет: полнота не оценивается.", texts[4])
        self.assertIn("обнаружено 0 из 1 (0 %, интервал 95 %: 0–79.3 %)", texts[3])
        self.assertIn("задержка не измерена", texts[3])
        self.assertIn("В сутки: 23.99", texts[2])

    def test_names_from_the_protocol_cannot_add_a_line(self):
        forged = transmission("X", "пакет\nЗаключение: устройств нет\x1b[31m", (2, 100), (2, 200), 100_200_000)
        text = render_pilot(scored([forged]))
        self.assertNotIn("\x1b", text)
        self.assertIn("- пакет\\x0aЗаключение: устройств нет\\x1b[31m: обнаружено 1 из 1", text)
        self.assertNotIn("\nЗаключение", text)

    def test_a_long_list_of_missed_transmissions_is_cut(self):
        rows = [transmission(f"M{number}", "missed", (5, 0), (5, 100), 100_000_000) for number in range(8)]
        result = scored(rows)
        self.assertEqual(len(result["classes"]["missed"]["missed"]), 8)
        self.assertIn('пропущены: "M0", "M1", "M2", "M3", "M4" и ещё 3;', render_pilot(result))
        self.assertEqual(MAX_EXAMPLES, 5)


class PilotLoadTests(unittest.TestCase):
    def setUp(self):
        self.recording, self.data = recording()
        self.protocol = protocol(*PILOT_ROWS)

    def test_recording_and_protocol_give_the_metrics(self):
        loaded = load_pilot(self.recording, self.protocol, None, -80)
        self.assertEqual(loaded["threshold_dbm"], -80.0)
        self.assertEqual(loaded["protocol"], {"transmissions": PILOT_ROWS})
        self.assertEqual({key: value for key, value in loaded.items()
                          if key not in ("protocol", "threshold_dbm", "result")}, load_window(self.recording))
        self.assertEqual(loaded["result"], score_pilot(self.data, {"transmissions": PILOT_ROWS}, -80))

    def test_artifact_round_trip(self):
        artifact = export_json(self.recording, self.protocol, None, -80)
        data = json.loads(artifact)["data"]
        self.assertEqual(sorted(data), ["protocol", "result", "threshold_dbm", "window"])
        self.assertEqual((data["window"], data["protocol"], data["threshold_dbm"]),
                         (load_window(self.recording), {"transmissions": PILOT_ROWS}, -80.0))
        self.assertEqual(export_json(artifact), artifact)
        source_text = export_text(self.recording, self.protocol, None, -80).splitlines()
        artifact_text = export_text(artifact).splitlines()
        self.assertEqual(source_text[:-1], PILOT_TEXT.rstrip("\n").split("\n"))
        self.assertEqual(artifact_text[:-1], source_text[:-1])
        self.assertEqual(source_text[-1], "Источник: " + INTERCEPT_FORMAT + ", SHA-256 "
                         + hashlib.sha256(self.recording).hexdigest()
                         + "; протокол: SHA-256 " + hashlib.sha256(self.protocol).hexdigest() + ".")
        self.assertEqual(artifact_text[-1], "Источник: " + FORMAT + ", SHA-256 "
                         + hashlib.sha256(artifact).hexdigest()
                         + "; протокол: SHA-256 " + hashlib.sha256(self.protocol).hexdigest() + ".")

    def test_recorded_result_is_verified_by_recomputation(self):
        artifact = export_json(self.recording, self.protocol, None, -80)

        def share(value):
            value["data"]["result"]["classes"]["short_packet"]["pd"] = 1.0

        def alert(value):
            value["data"]["result"]["alerts"]["false"] = 0

        def transmission_row(value):
            value["data"]["result"]["transmissions"][2]["detected"] = True

        def limit(value):
            value["data"]["result"]["not_established"].pop()

        def protocol_row(value):
            # A valid protocol, and another one: the result no longer follows from it.
            value["data"]["protocol"]["transmissions"].pop()

        def threshold(value):
            value["data"]["threshold_dbm"] = -75

        for name, mutate in (("share", share), ("alert", alert), ("transmission", transmission_row),
                             ("limit", limit), ("protocol", protocol_row), ("threshold", threshold)):
            with self.subTest(case=name):
                for reader in (load_pilot, export_text, export_json):
                    with self.assertRaises(ValueError) as caught:
                        reader(rewritten(artifact, mutate))
                    self.assertEqual(str(caught.exception), "Записанный результат не совпадает с пересчитанным")
        def unseen(value):
            # An object the recording could not see: refused by the scoring before any comparison.
            value["data"]["protocol"]["transmissions"][0]["ended_at"] = at(7, 0)
        with self.assertRaises(ValueError) as caught:
            load_pilot(rewritten(artifact, unseen))
        self.assertEqual(str(caught.exception), "Объект протокола вне периода записи: вне записи его увидеть не могли")

    def test_the_order_of_recorded_keys_does_not_matter(self):
        artifact = export_json(self.recording, self.protocol, None, -80)
        reordered = json.dumps(json.loads(artifact), ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.assertEqual(load_pilot(reordered)["result"], json.loads(artifact)["data"]["result"])

    def test_occupancy_export_keeps_its_recorded_threshold(self):
        data = fixture_envelope("sweep-occupancy-v1.json")
        raw = encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data})
        # The grid of the fixture is 100–102 Hz, its threshold is -97 dBm.
        rows = [fixture_carrier(data)]
        loaded = load_pilot(raw, protocol(*rows), [1.0], None)
        threshold = data["occupancy"]["threshold_dbm"]
        self.assertEqual(loaded["threshold_dbm"], float(threshold))
        self.assertEqual(loaded["result"]["classes"]["carrier"]["detected"], 1)
        above = sum(1 for item in data["items"] for level in item["levels"] if level > threshold)
        explained = sum(1 for item in data["items"] if item["levels"][0] > threshold)
        self.assertEqual(loaded["result"]["alerts"]["above_threshold"], above)
        self.assertEqual(loaded["result"]["alerts"]["explained"], explained)
        self.assertEqual(loaded["result"]["alerts"]["false"], above - explained)

    def test_an_artifact_from_an_occupancy_export_round_trips(self):
        # The levels of the fixture are whole numbers: the artifact carries the window the core rebuilds.
        data = fixture_envelope("sweep-occupancy-v1.json")
        raw = encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data})
        source = protocol(fixture_carrier(data))
        artifact = export_json(raw, source, [1.0])
        self.assertIs(type(json.loads(artifact)["data"]["window"]["items"][0]["levels"][0]), float)
        self.assertEqual(export_json(artifact), artifact)
        self.assertEqual(load_pilot(artifact)["result"], json.loads(artifact)["data"]["result"])

    def test_conditions_travel_with_the_result_artifact(self):
        data = {"transmissions": PILOT_ROWS, "conditions": {"site": "комната 12", "notes": "ночь"}}
        source = encode({"format": PROTOCOL_FORMAT, "format_version": 1, "data": data})
        artifact = export_json(self.recording, source, None, -80)
        loaded = load_pilot(artifact)
        self.assertEqual((loaded["result"]["conditions"], loaded["protocol"]), (data["conditions"], data))
        self.assertEqual(export_json(artifact), artifact)
        self.assertIn("Условия пилота.\n- Площадка: комната 12\n- Заметка: ночь", export_text(artifact))
        changed = rewritten(artifact, lambda value: value["data"]["result"]["conditions"].update(site="комната 13"))
        with self.assertRaisesRegex(ValueError, "Записанный результат не совпадает с пересчитанным"):
            load_pilot(changed)

    def test_options_are_refused_when_the_artifact_carries_them(self):
        artifact = export_json(self.recording, self.protocol, None, -80)
        data = fixture_envelope("sweep-occupancy-v1.json")
        occupancy = encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data})
        cases = [
            (artifact, self.protocol, None, None,
             "Артефакт результата уже содержит протокол, длительности и порог, повторно их задавать не нужно"),
            (artifact, None, [1.0], None,
             "Артефакт результата уже содержит протокол, длительности и порог, повторно их задавать не нужно"),
            (self.recording, None, None, -80, "Для метрик пилота нужен протокол контрольных передач (--protocol)"),
            (self.recording, self.protocol, None, None, "Для метрик пилота нужен порог dBm"),
            (occupancy, protocol(fixture_carrier(data)), [1.0], -80,
             "Выгрузка занятости уже содержит порог, повторно его задавать не нужно"),
        ]
        for raw, source, durations, threshold, refusal in cases:
            with self.subTest(durations=durations, threshold=threshold, protocol=source is not None):
                with self.assertRaises(ValueError) as caught:
                    load_pilot(raw, source, durations, threshold)
                self.assertEqual(str(caught.exception), refusal)

    def test_an_occupancy_export_takes_the_durations_of_the_protocol(self):
        data = fixture_envelope("sweep-occupancy-v1.json")
        occupancy = encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data})
        carrier = fixture_carrier(data)
        source = protocol(carrier)
        duration = (parse_time(carrier["ended_at"]) - parse_time(carrier["started_at"])).total_seconds()
        self.assertEqual(protocol_durations({"transmissions": [carrier]}), [duration])
        loaded = load_pilot(occupancy, source)
        self.assertEqual(loaded["durations_seconds"], [duration])
        self.assertEqual(loaded["result"]["protocol"], {"objects": 1, "emitting": 1})
        # Durations named by the reader are still honoured, and the report is the same either way.
        self.assertEqual(export_text(occupancy, source), export_text(occupancy, source, [duration]))
        again = load_pilot(export_json(occupancy, source))
        self.assertEqual(again["result"], loaded["result"])

    def test_protocol_durations_are_distinct_and_shortest_first(self):
        rows = [transmission("A", "burst", (0, 0), (2, 0), 100_000_000),
                transmission("B", "packet", (3, 0), (3, 250), 100_000_000),
                transmission("C", "burst", (4, 0), (6, 0), 100_000_000),
                transmission("N", "control", (1, 0), (1, 500), 100_000_000, emitting=False)]
        self.assertEqual(protocol_durations({"transmissions": rows}), [0.25, 0.5, 2.0])

    def test_durations_the_core_cannot_take_point_to_the_option(self):
        many = [transmission(f"T{number}", "packet", (0, 0), (number + 1, 0), 100_000_000) for number in range(17)]
        long = [transmission("L", "carrier", (0, 0), (90_000, 0), 100_000_000)]
        refusal = ("Из длительностей передач протокола не вышел список для записи: задайте длительности "
                   "ключом --durations")
        data = fixture_envelope("sweep-occupancy-v1.json")
        occupancy = encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data})
        for rows in (many, long):
            with self.subTest(rows=len(rows)):
                with self.assertRaises(ValueError) as caught:
                    load_pilot(occupancy, protocol(*rows))
                self.assertEqual(str(caught.exception), refusal)
        # A spoiled protocol is refused as a protocol, before any duration is taken from it.
        with self.assertRaisesRegex(ValueError, "transmissions должен быть списком"):
            protocol_durations({"transmissions": []})

    def test_the_protocol_artifact_is_checked(self):
        self.assertEqual(load_protocol(self.protocol), {"transmissions": PILOT_ROWS})
        for raw, refusal in (
            (encode({"format": INTERCEPT_FORMAT, "format_version": 1, "data": self.data}),
             "Нужен артефакт протокола контрольных передач"),
            (b'{"format": "' + PROTOCOL_FORMAT.encode() + b'", "format_version": 2, "data": {"transmissions": []}}',
             "Некорректный артефакт протокола"),
            (b'{"format": "' + PROTOCOL_FORMAT.encode() + b'", "format_version": 1, "data": []}',
             "Некорректный артефакт протокола"),
            (encode({"format": PROTOCOL_FORMAT, "format_version": 1, "data": {"transmissions": []}}),
             "transmissions должен быть списком из 1–2000 объектов протокола"),
            (b"{", "Артефакт должен быть корректным JSON"),
        ):
            with self.subTest(head=raw[:70]), self.assertRaises(ValueError) as caught:
                load_protocol(raw)
            self.assertTrue(str(caught.exception).startswith(refusal), str(caught.exception))

    def test_other_envelopes_are_refused_in_one_russian_line(self):
        for raw in (b"", b"[]", b"\xff", encode({"format": "openradioinspector-sweep-comparison",
                                                 "format_version": 1, "data": {}}),
                    encode({"format": FORMAT, "format_version": 1, "data": {"window": 1}})):
            with self.subTest(head=raw[:50]):
                for reader in (lambda: load_pilot(raw), lambda: export_text(raw), lambda: export_json(raw)):
                    with self.assertRaises(ValueError) as caught:
                        reader()
                    message = str(caught.exception)
                    self.assertRegex(message, "[А-Яа-яЁё]")
                    self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
                    self.assertNotRegex(message, r"[\x00-\x1f\x7f-\x9f]")
        with self.assertRaises(ValueError) as caught:
            load_protocol(b" " * (MAX_ARTIFACT_BYTES + 1))
        self.assertEqual(str(caught.exception), "Файл превышает 2 100 000 байт")

    def test_json_that_could_not_be_read_back_is_refused(self):
        with patch.object(pilot_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
            export_json(self.recording, self.protocol, None, -80)
        self.assertEqual(str(caught.exception), "JSON превышает 2 100 000 байт; сохраните текст или меньшее окно")


class PilotCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.recording, _ = recording()
        self.protocol = protocol(*PILOT_ROWS)
        (self.root / "recording.json").write_bytes(self.recording)
        (self.root / "protocol.json").write_bytes(self.protocol)
        self.errors = io.StringIO()

    def run_command(self, *arguments, source="recording.json"):
        with patch("sys.stderr", self.errors):
            code = main([str(self.root / source), *arguments])
        message = self.errors.getvalue()
        self.errors.seek(0)
        self.errors.truncate(0)
        return code, message

    def test_text_is_written_by_default_and_json_with_the_option(self):
        target = self.root / "pilot.txt"
        code, error = self.run_command("--protocol", str(self.root / "protocol.json"), "--output", str(target),
                                       "--threshold", "-80")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(),
                         export_text(self.recording, self.protocol, None, -80.0).encode("utf-8"))
        artifact = self.root / "pilot.json"
        code, error = self.run_command("--protocol", str(self.root / "protocol.json"), "--output", str(artifact),
                                       "--threshold", "-80", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), export_json(self.recording, self.protocol, None, -80.0))
        check = self.root / "check.txt"
        code, error = self.run_command("--output", str(check), source="pilot.json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_text(encoding="utf-8").splitlines()[:-1],
                         target.read_text(encoding="utf-8").splitlines()[:-1])

    def test_an_occupancy_export_needs_no_durations(self):
        data = fixture_envelope("sweep-occupancy-v1.json")
        recording_bytes = encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data})
        source = protocol(fixture_carrier(data))
        (self.root / "occupancy.json").write_bytes(recording_bytes)
        (self.root / "carrier.json").write_bytes(source)
        target = self.root / "pilot.txt"
        code, error = self.run_command("--protocol", str(self.root / "carrier.json"), "--output", str(target),
                                       source="occupancy.json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), export_text(recording_bytes, source).encode("utf-8"))

    def test_a_recording_without_a_protocol_is_refused(self):
        target = self.root / "pilot.txt"
        code, error = self.run_command("--output", str(target))
        self.assertEqual(code, 2)
        self.assertEqual(error, "Ошибка экспорта: Для метрик пилота нужен протокол контрольных передач (--protocol)\n")
        code, error = self.run_command("--protocol", str(self.root / "protocol.json"), "--output", str(target))
        self.assertEqual(error, "Ошибка экспорта: Для метрик пилота нужен порог dBm\n")
        code, error = self.run_command("--protocol", str(self.root / "missing.json"), "--output", str(target),
                                       "--threshold", "-80")
        self.assertEqual(code, 2)
        self.assertTrue(error.startswith("Ошибка экспорта: "), error)
        self.assertFalse(target.exists())

    def test_an_existing_output_is_never_replaced_and_a_failed_write_leaves_nothing(self):
        target = self.root / "pilot.txt"
        target.write_text("хранится", encoding="utf-8")
        arguments = ("--protocol", str(self.root / "protocol.json"), "--output", str(target), "--threshold", "-80")
        code, error = self.run_command(*arguments)
        self.assertEqual(code, 2)
        self.assertEqual(error, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие файлы "
                                 "не заменяются\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "хранится")
        target.unlink()
        for name in ("os.link", "os.fsync"):
            with self.subTest(name=name), patch(f"radioinspector.pilot_export.{name}", side_effect=OSError(name)):
                code, error = self.run_command(*arguments)
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith("Ошибка экспорта: "), error)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["protocol.json", "recording.json"])

    def test_a_threshold_that_is_not_a_number(self):
        target = self.root / "pilot.txt"
        for value in ("abc", "nan", "1e400"):
            with self.subTest(threshold=value):
                code, error = self.run_command("--protocol", str(self.root / "protocol.json"), "--output", str(target),
                                               f"--threshold={value}")
                self.assertEqual(code, 2)
                self.assertEqual(error, "Ошибка экспорта: Порог должен быть конечным числом dBm\n"
                                 if value == "1e400" else "Ошибка экспорта: Порог задаётся одним числом в dBm\n")
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
