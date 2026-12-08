"""A pilot rehearsal on the simulator through the session service: synthetic data, no hardware."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import pilot_rehearsal
from radioinspector.conclusion_export import load_conclusion
from radioinspector.contracts import to_primitive
from radioinspector.intercept_export import export_csv, load_window
from radioinspector.occupancy_export import MAX_ARTIFACT_BYTES, MAX_MESSAGE_CHARS
from radioinspector.pilot_export import PROTOCOL_FORMAT, export_json, export_text, load_pilot, load_protocol
from radioinspector.pilot_export import main as pilot_main
from radioinspector.pilot_rehearsal import (
    FILES, FORMAT, ROW_KEYS, SESSION_ID, STREAM_ID, load_scenario, main, protocol_of, rehearse,
)
from radioinspector.pilot_metrics import LIMITS, NO_CONDITIONS_TEXT, conditions_of

BASE = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
ORIGIN = to_primitive(BASE)
PERIOD = 6.25
THRESHOLD = -80
RECEIVER_TEXT = ("receiver должен содержать только start_hz, stop_hz, points, noise_dbm, noise_sigma_db, seed, "
                 "sweeps, sweep_seconds, pause_seconds и origin")
PERIOD_TEXT = ('Передача "X" выходит за период съёмки сценария: с 2026-12-07T10:00:00Z по '
               "2026-12-07T10:00:06.250000Z")
FORBIDDEN = ("гарантирован", "устройств нет", "отсутствуют устройства", "безопасн", "чистая эталонная")


def at(seconds):
    """A moment of the scenario so many seconds after its origin, as the recording writes it."""
    return to_primitive(BASE + timedelta(seconds=seconds))


def receiver(**changes):
    settings = {"start_hz": 100_000_000, "stop_hz": 100_200_000, "points": 3, "noise_dbm": -100.0,
                "noise_sigma_db": 0.0, "seed": 7, "sweeps": 7, "sweep_seconds": 0.25, "pause_seconds": 0.75,
                "origin": ORIGIN}
    settings.update(changes)
    return settings


def transmission(name, category, start, end, hz, *, bandwidth_hz=20_000, level_dbm=-60.0, emitting=True, **extra):
    """A transmission so many seconds after the origin; one that emits also says its RF."""
    row = {"id": name, "class": category, "started_at": at(start), "ended_at": at(end), "frequency_hz": hz,
           "emitting": emitting, **extra}
    if emitting:
        row.update(bandwidth_hz=bandwidth_hz, level_dbm=level_dbm)
    return row


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def scenario_value(rows=None, head=None):
    return {"format": FORMAT, "format_version": 1,
            "data": {"receiver": receiver() if head is None else head,
                     "transmissions": ROWS if rows is None else rows}}


def scenario(rows=None, head=None):
    return encode(scenario_value(rows, head))


def rewritten(mutate, rows=None):
    """The scenario with its parsed value changed by ``mutate`` and encoded again."""
    value = copy.deepcopy(scenario_value(rows))
    mutate(value)
    return encode(value)


def rehearsed(rows=None, head=None, threshold=THRESHOLD):
    return rehearse(scenario(rows, head), threshold)


def refused_by(raw, refusal):
    """Whether the scenario module refuses ``raw`` with exactly ``refusal``."""
    try:
        load_scenario(raw)
    except ValueError as exc:
        return str(exc) == refusal
    return False


def scored(rows=None, head=None):
    """The pilot metrics of a rehearsal, read back the way the pilot command reads them."""
    done = rehearsed(rows, head)
    return load_pilot(done["window"], done["protocol"])["result"]


def levels(done):
    return [item["levels"] for item in json.loads(done["window"])["data"]["items"]]


# By hand. Sweeps of 0.25 s start every second; the first, the middle and the last bin of a sweep
# are measured at its start, its middle and its end. A carrier on the first bin is seen by all seven
# sweeps. A packet of 0.02 s on the last bin is seen when the end of a sweep falls inside it: the
# sweep ending at 10:00:01.25 misses the packet of 10:00:01.10–10:00:01.12, and the one ending at
# 10:00:03.25 sees the packet of 10:00:03.24–10:00:03.26. Nothing is transmitted on the middle bin.
# The carrier is transmitted at -60 dBm and the packets at -70 dBm: the report breaks the
# completeness down by both levels.
ROWS = [
    transmission("A", "continuous", 0, 6.2, 100_000_000),
    transmission("B", "short_packet", 1.1, 1.12, 100_200_000, level_dbm=-70.0),
    transmission("C", "short_packet", 3.24, 3.26, 100_200_000, level_dbm=-70.0),
    transmission("N", "control", 2, 4, 100_100_000, emitting=False),
]
LEVELS = [[-60.0, -100.0, -100.0]] * 3 + [[-60.0, -100.0, -70.0]] + [[-60.0, -100.0, -100.0]] * 3
# The protocol of the scenario: the same transmissions, with the level of those that emit kept as
# the level they were transmitted with and without the bandwidth.
PROTOCOL_ROWS = [dict({key: row[key] for key in ROW_KEYS},
                      **({"level_dbm": row["level_dbm"]} if row["emitting"] else {})) for row in ROWS]
REPORT = "\n".join([
    "Метрики пилота по контрольным передачам",
    "",
    "Сравнивает то, что увидел детектор по записи, с тем, что передавалось по протоколу. Относится к этим "
    "передачам в этих условиях и на другие не переносится.",
    "",
    "Запись: с 2026-12-07T10:00:00Z по 2026-12-07T10:00:06.250000Z, 6.25 с; 7 свипов; диапазон 100 МГц–100.2 МГц, "
    "3 частотных отсчёта; уровни в dBm. Детектор — отсчёт строго выше порога -80 dBm. Протокол: 4 объекта, "
    "из них излучают 3.",
    "",
    "Полнота обнаружения по классам.",
    "- continuous: обнаружено 1 из 1 (100 %, интервал 95 %: 20.7–100 %); расчёт по времени 100–100 %; увидели "
    "7 свипов; задержка от 0 до 0.25 с (медианы), наибольшая возможная 0.25 с.",
    "- short_packet: обнаружено 1 из 2 (50 %, интервал 95 %: 9.5–90.5 %); расчёт по времени 0–27 %; пропущены: "
    '"B"; увидели 1 свип; задержка от 0 до 0.01 с (медианы), наибольшая возможная 0.01 с.',
    "",
    "Полнота обнаружения по уровням.",
    "- уровень -70 dBm: обнаружено 1 из 2 (50 %, интервал 95 %: 9.5–90.5 %); расчёт по времени 0–27 %; пропущены: "
    '"B"; увидели 1 свип; задержка от 0 до 0.01 с (медианы), наибольшая возможная 0.01 с.',
    "- уровень -60 dBm: обнаружено 1 из 1 (100 %, интервал 95 %: 20.7–100 %); расчёт по времени 100–100 %; увидели "
    "7 свипов; задержка от 0 до 0.25 с (медианы), наибольшая возможная 0.25 с.",
    "",
    "Ложные тревоги. Отсчётов выше порога 8: протокол объясняет 8, без объяснения 0.",
    "",
    "Отрицательный контроль. Неизлучающих 1 объект; отсчётов выше порога на них без объяснения протоколом — "
    "0 событий.",
    "",
    "Что этим не доказано.",
    *(f"- {text}" for _, text in LIMITS),
    "- " + NO_CONDITIONS_TEXT,
    "",
])


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.done = rehearsed()

    def test_the_hand_calculated_scenario(self):
        self.assertEqual(self.done["report"].split("\nИсточник:")[0] + "\n", REPORT)
        window = json.loads(self.done["window"])["data"]
        items = window["items"]
        self.assertEqual([item["levels"] for item in items], LEVELS)
        self.assertEqual([item["id"] for item in items], [f"rehearsal-{number:03d}" for number in range(7)])
        self.assertEqual([item["offset"] for item in items], list(range(-6, 1)))
        self.assertEqual((items[3]["interval"]["started_at"], items[3]["interval"]["ended_at"]), (at(3), at(3.25)))
        self.assertEqual(items[0]["settings"], {"adapter": "pilot-sim", "rbw_hz": 10_000, "sequence": 1,
                                                "simulated": True, "generator_output": "off"})
        self.assertEqual((window["session_id"], window["stream_id"], window["anchor_id"]),
                         (SESSION_ID, STREAM_ID, "rehearsal-006"))
        self.assertEqual((window["requested"], window["complete"], window["missing"]),
                         ({"before": 6, "after": 0}, True, {"before": 0, "after": 0}))
        self.assertEqual(window["occupancy"]["exceedance_counts"], [7, 0, 1])
        self.assertEqual(load_protocol(self.done["protocol"]), {"transmissions": PROTOCOL_ROWS})
        self.assertEqual(self.done["report"].splitlines()[-1], "Источник: openradioinspector-sweep-occupancy, "
                         f"SHA-256 {hashlib.sha256(self.done['window']).hexdigest()}; протокол: SHA-256 "
                         f"{hashlib.sha256(self.done['protocol']).hexdigest()}.")
        for phrase in FORBIDDEN:
            self.assertNotIn(phrase, self.done["report"].lower())
        # Only the line feed of the layout reaches the terminal.
        self.assertNotRegex(self.done["report"], r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

    def test_one_scenario_records_to_the_same_bytes(self):
        self.assertEqual(rehearsed(), self.done)
        other = rehearsed(threshold=-70)
        self.assertEqual(other["protocol"], self.done["protocol"])
        self.assertNotEqual(other["window"], self.done["window"])
        self.assertNotEqual(other["report"], self.done["report"])

    def test_a_bin_is_measured_at_its_own_instant_of_the_sweep(self):
        # 10:00:01.12–10:00:01.13 covers the middle of the sweep 10:00:01–10:00:01.25 and neither of its ends.
        rows = [transmission(f"P{number}", "middle", 1.12, 1.13, hz)
                for number, hz in enumerate((100_000_000, 100_100_000, 100_200_000))]
        done = rehearsed(rows)
        self.assertEqual(levels(done)[1], [-100.0, -60.0, -100.0])
        entry = load_pilot(done["window"], done["protocol"])["result"]["classes"]["middle"]
        self.assertEqual((entry["detected"], entry["transmitted"], entry["missed"]), (1, 3, ["P0", "P2"]))

    def test_the_instant_of_a_bin_counts_with_both_of_its_ends(self):
        # One packet ends exactly at the end of a sweep, and another starts exactly there.
        rows = [transmission("end", "touch", 1.2, 1.25, 100_200_000),
                transmission("start", "touch", 1.25, 1.3, 100_200_000)]
        result = scored(rows)
        self.assertEqual((result["classes"]["touch"]["detected"], result["alerts"]["false"]), (2, 0))

    def test_a_source_raises_the_bins_inside_its_bandwidth_by_the_profile_of_the_simulator(self):
        # Nine bins every 25 kHz and a source 100 kHz wide on the middle one: the simulator takes
        # 30 dB times the squared relative distance, that is 7.5 dB at 25 kHz and 30 dB at 50 kHz.
        rows = [transmission("W", "wide", 0, PERIOD, 100_100_000, bandwidth_hz=100_000)]
        self.assertEqual(levels(rehearsed(rows, receiver(points=9)))[0],
                         [-100.0, -100.0, -90.0, -67.5, -60.0, -67.5, -90.0, -100.0, -100.0])

    def test_what_a_wide_source_raises_around_it_counts_as_false_alarms(self):
        # The protocol knows one frequency per object: the skirt of a source is explained by
        # nothing, and the pilot counts it, as it does with a recording of a real instrument.
        rows = [transmission("W", "wide", 0, PERIOD, 100_100_000, bandwidth_hz=200_000, level_dbm=-40.0)]
        alerts = scored(rows)["alerts"]
        self.assertEqual((alerts["above_threshold"], alerts["explained"], alerts["false"]), (21, 7, 14))
        self.assertEqual(alerts["per_bin"], [7, 0, 7])
        self.assertEqual([(entry["frequency_hz"], entry["count"]) for entry in alerts["top_bins"]],
                         [(100_000_000, 7), (100_200_000, 7)])

    def test_noise_comes_from_the_seeded_generator_of_the_simulator(self):
        changes = {"noise_sigma_db": 3.0, "seed": 11}
        first = rehearsed(head=receiver(**changes))
        self.assertEqual(first, rehearsed(head=receiver(**changes)))
        generator = random.Random(11)
        # The middle and the last bin of the second sweep carry noise alone; the first one the carrier.
        expected = [-100.0 + generator.gauss(0.0, 3.0) for _ in range(6)]
        self.assertEqual(levels(first)[1][1:], expected[4:])
        self.assertNotEqual(levels(rehearsed(head=receiver(noise_sigma_db=3.0, seed=12)))[1], levels(first)[1])

    def test_the_conditions_of_the_scenario_reach_the_report(self):
        # Conditions are passed to the protocol as they are and printed by the pilot report; without
        # them the report says that they are not recorded.
        conditions = {"receiver": "симулятор", "antenna": "виртуальная\n", "site": "репетиция"}
        done = rehearse(rewritten(lambda value: value["data"].update(conditions=conditions)), THRESHOLD)
        self.assertEqual(load_protocol(done["protocol"]), {"transmissions": PROTOCOL_ROWS, "conditions": conditions})
        result = load_pilot(done["window"], done["protocol"])["result"]
        self.assertEqual(result["conditions"], conditions)
        self.assertIn("Условия пилота.\n- Приёмник: симулятор\n- Антенна: виртуальная\\x0a\n- Площадка: репетиция\n\n",
                      done["report"])
        self.assertNotIn("no_conditions", [entry["code"] for entry in result["not_established"]])
        # The line feed of the antenna name does not become a line of the report.
        self.assertNotIn("виртуальная\n", done["report"])
        self.assertTrue(refused_by(rewritten(lambda value: value["data"].update(conditions={"site": " "})),
                                   "Условие site должно быть непустой строкой не длиннее 120 символов"))

    def test_a_transmitter_that_hops_is_counted_hop_by_hop(self):
        # By hand. The first hop of T1 ends before the end of the sweep that covers it and is missed;
        # the second one covers that end at 10:00:03.25 and is caught. It starts 2.14 s after the
        # first hop and is seen within 0.01 s: the first hop caught comes 2.14–2.15 s after the start.
        rows = [transmission("h1", "hop", 1.1, 1.12, 100_200_000, group="T1", position="окно"),
                transmission("h2", "hop", 3.24, 3.26, 100_200_000, group="T1", position="окно")]
        done = rehearsed(rows)
        self.assertEqual(load_protocol(done["protocol"])["transmissions"][0],
                         {"id": "h1", "class": "hop", "started_at": at(1.1), "ended_at": at(1.12),
                          "frequency_hz": 100_200_000, "emitting": True, "level_dbm": -60.0, "position": "окно",
                          "group": "T1"})
        result = load_pilot(done["window"], done["protocol"])["result"]
        self.assertEqual(result["groups"], {
            "T1": {"hops": 2, "caught": 1, "share": 0.5, "missed": ["h1"],
                   "first_hop_latency_min_seconds": 2.14, "first_hop_latency_max_seconds": 2.15}})
        self.assertIn('- "T1": поймано 1 из 2 скачков; пропущены: "h1"; первый пойман через 2.14–2.15 с после '
                      "начала первого.", done["report"])
        self.assertIn("Полнота обнаружения по положениям.\n- положение окно: обнаружено 1 из 2", done["report"])
        self.assertIn("hop_share", [entry["code"] for entry in result["not_established"]])

    def test_the_anchor_holds_every_sweep_and_the_window_is_complete(self):
        rows = [transmission("A", "carrier", 0, 0.2, 100_000_000)]
        for sweeps, requested in ((1, {"before": 0, "after": 0}), (17, {"before": 16, "after": 0}),
                                  (33, {"before": 16, "after": 16})):
            with self.subTest(sweeps=sweeps):
                window = json.loads(rehearsed(rows, receiver(sweeps=sweeps))["window"])["data"]
                self.assertEqual((len(window["items"]), window["requested"], window["complete"]),
                                 (sweeps, requested, True))
                self.assertEqual(window["items"][0]["offset"], -requested["before"])

    def test_spans_are_counted_as_written_in_whole_microseconds(self):
        rows = [transmission("A", "carrier", 0, 0.9, 100_000_000)]
        done = rehearsed(rows, receiver(sweeps=4, sweep_seconds=0.1, pause_seconds=0.2))
        self.assertEqual([(item["interval"]["started_at"], item["interval"]["ended_at"])
                          for item in json.loads(done["window"])["data"]["items"]],
                         [(at(0), at(0.1)), (at(0.3), at(0.4)), (at(0.6), at(0.7)), (at(0.9), at(1.0))])

    def test_sweeps_are_recorded_by_the_session_service(self):
        original = pilot_rehearsal.SessionService.ingest_sweep
        with patch.object(pilot_rehearsal.SessionService, "ingest_sweep", autospec=True,
                          side_effect=original) as ingest:
            rehearsed()
        self.assertEqual({call.args[1].id for call in ingest.call_args_list},
                         {f"rehearsal-{number:03d}" for number in range(7)})

    def test_the_artifacts_are_what_the_commands_read(self):
        window, protocol = self.done["window"], self.done["protocol"]
        self.assertEqual(export_text(window, protocol), self.done["report"])
        artifact = export_json(window, protocol)
        self.assertEqual(load_pilot(artifact)["result"], load_pilot(window, protocol)["result"])
        self.assertEqual(export_json(artifact), artifact)
        durations = [0.02, 6.2]
        conclusion = load_conclusion(window, durations)["conclusion"]
        self.assertEqual(conclusion["registered"]["exceedance_counts"], [7, 0, 1])
        self.assertEqual(len(load_window(window, durations)["items"]), 7)
        self.assertTrue(export_csv(window, durations).startswith("format_version,artifact_sha256"))

    def test_packets_inside_one_sweep_are_credited_together(self):
        # The pilot credits every object that a sweep overlaps once that sweep saw something at the
        # frequency: two packets closer together than a sweep are not told apart. Here the sample
        # at the end of the sweep 10:00:01–10:00:01.25 falls inside the later packet only.
        rows = [transmission("unseen", "packet", 1.05, 1.1, 100_200_000),
                transmission("seen", "packet", 1.2, 1.25, 100_200_000)]
        done = rehearsed(rows)
        self.assertEqual(levels(done)[1], [-100.0, -100.0, -60.0])
        entry = load_pilot(done["window"], done["protocol"])["result"]["classes"]["packet"]
        self.assertEqual((entry["detected"], entry["transmitted"]), (2, 2))

    def test_a_share_measured_on_the_ramp_agrees_with_the_sequential_estimate(self):
        # The last bin of a sweep is measured at its end: the longest delay the sequential estimate
        # stands for, and the one it is exact for. Packets that do not overlap and stay a sweep
        # apart start at seeded moments of the cycles, with random gaps; the share of those seen
        # comes close to the estimate and stays inside the bounds. Dozens of packets leave the
        # share a standard error of a few percent.
        head = receiver(sweeps=33, sweep_seconds=0.02, pause_seconds=0.08)
        for duration, gap in ((0.01, 0.05), (0.02, 0.08), (0.05, 0.15), (0.09, 0.1)):
            with self.subTest(duration=duration):
                spread = random.Random(5)
                starts, start = [], spread.uniform(0, gap)
                # The cycles run from the first sweep to the last one, which starts at 3.2 s and
                # ends at 3.22 s; a packet may end inside the last sweep, not after it.
                while start < 3.2 and start + duration <= 3.22:
                    starts.append(start)
                    start += duration + spread.uniform(0.021, gap)
                rows = [transmission(f"P{number}", "packet", start, start + duration, 100_200_000)
                        for number, start in enumerate(starts)]
                done = rehearsed(rows, head)
                estimate = load_window(done["window"], [duration])["intercept"]["intercept"][0]
                entry = load_pilot(done["window"], done["protocol"])["result"]["classes"]["packet"]
                self.assertGreater(entry["transmitted"], 10)
                self.assertAlmostEqual(entry["pd"], estimate["sequential"], delta=0.15)
                self.assertLessEqual(estimate["lower"] - 0.1, entry["pd"])
                self.assertLessEqual(entry["pd"], estimate["upper"])

    def test_without_a_threshold_nothing_is_rehearsed(self):
        with self.assertRaises(ValueError) as caught:
            rehearsed(threshold=None)
        self.assertEqual(str(caught.exception), "Для репетиции пилота нужен порог dBm")
        for threshold in ("x", float("nan")):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError) as caught:
                rehearsed(threshold=threshold)
            self.assertEqual(str(caught.exception), "Порог должен быть конечным числом dBm")

    def test_a_recording_too_large_to_read_back_is_not_returned(self):
        with patch.object(pilot_rehearsal, "MAX_ARTIFACT_BYTES", 2000), self.assertRaises(ValueError) as caught:
            rehearsed()
        self.assertEqual(str(caught.exception),
                         "Запись репетиции превышает 2 100 000 байт; уменьшите число точек или свипов")


class ScenarioTests(unittest.TestCase):
    def test_the_scenario_is_returned_with_its_grid_and_its_period(self):
        loaded = load_scenario(scenario())
        self.assertEqual(loaded["receiver"]["grid"], (100_000_000, 100_100_000, 100_200_000))
        self.assertEqual((to_primitive(loaded["receiver"]["first"]), to_primitive(loaded["receiver"]["last"])),
                         (ORIGIN, at(PERIOD)))
        self.assertEqual(protocol_of(loaded), {"transmissions": PROTOCOL_ROWS})

    def test_the_protocol_is_canonical_however_the_scenario_writes_it(self):
        row = {"emitting": True, "level_dbm": -70, "bandwidth_hz": 20000, "ended_at": "2026-12-07T12:00:01.12+02:00",
               "started_at": "2026-12-07T10:00:01.1Z", "frequency_hz": 100200000, "class": "short_packet", "id": "B"}
        self.assertEqual(protocol_of(load_scenario(scenario([row]))), {"transmissions": [PROTOCOL_ROWS[1]]})

    def test_a_spoiled_envelope_is_refused_in_one_russian_line(self):
        cases = [
            (b"", "Артефакт должен быть корректным JSON (строка 1, столбец 1)"),
            (b"[]", "Некорректный артефакт сценария"),
            (b"\xff", "Артефакт должен быть корректным UTF-8"),
            (encode({"format": FORMAT, "format_version": 2, "data": {}}), "Некорректный артефакт сценария"),
            (encode({"format": FORMAT, "format_version": 1, "data": []}), "Некорректный артефакт сценария"),
            (encode({"format": PROTOCOL_FORMAT, "format_version": 1, "data": {}}), "Нужен артефакт сценария пилота"),
            (rewritten(lambda value: value["data"].pop("receiver")),
             "Сценарий должен содержать receiver и transmissions и может содержать ещё conditions"),
            (rewritten(lambda value: value["data"].update(note="лишшее")),
             "Сценарий должен содержать receiver и transmissions и может содержать ещё conditions"),
            (b" " * (MAX_ARTIFACT_BYTES + 1), "Файл превышает 2 100 000 байт"),
        ]
        self.assert_refused(cases)

    def test_a_spoiled_receiver_is_refused_in_one_russian_line(self):
        def changed(**changes):
            return rewritten(lambda value: value["data"]["receiver"].update(changes))

        cases = [
            (rewritten(lambda value: value["data"]["receiver"].pop("seed")), RECEIVER_TEXT),
            (rewritten(lambda value: value["data"]["receiver"].pop("origin")), RECEIVER_TEXT),
            (rewritten(lambda value: value["data"]["receiver"].update(extra=1)), RECEIVER_TEXT),
            (changed(start_hz=0), "start_hz должен быть целым числом от 1 до 20000000000"),
            (changed(start_hz=True), "start_hz должен быть целым числом от 1 до 20000000000"),
            (changed(start_hz=100_000_000.5), "start_hz должен быть целым числом от 1 до 20000000000"),
            (changed(stop_hz=100_000_000), "stop_hz должен быть больше start_hz"),
            (changed(stop_hz=1), "stop_hz должен быть целым числом от 2 до 20000000000"),
            (changed(points=1), "points должен быть целым числом от 2 до 4096"),
            (changed(sweeps=0), "sweeps должен быть целым числом от 1 до 33"),
            (changed(sweeps=34), "sweeps должен быть целым числом от 1 до 33"),
            (changed(points=4096, sweeps=33), "Точек сетки, умноженных на число свипов, должно быть не больше 131072"),
            (changed(noise_dbm="тихо"), "noise_dbm должен быть конечным числом"),
            (changed(noise_dbm=True), "noise_dbm должен быть конечным числом"),
            (changed(noise_sigma_db=-1), "noise_sigma_db должен быть конечным числом не меньше 0"),
            (changed(seed=-1), "seed должен быть целым числом от 0 до 2147483647"),
            (changed(sweep_seconds=0), "sweep_seconds должен быть конечным числом секунд от 0.000001 до 86400"),
            (changed(sweep_seconds=1e-9), "sweep_seconds должен быть конечным числом секунд от 0.000001 до 86400"),
            (changed(sweep_seconds=90_000), "sweep_seconds должен быть конечным числом секунд от 0.000001 до 86400"),
            (changed(sweep_seconds="долго"), "sweep_seconds должен быть конечным числом секунд от 0.000001 до 86400"),
            (changed(pause_seconds=-0.5), "pause_seconds должен быть конечным числом секунд от 0 до 86400"),
            (changed(origin="2026-12-07T10:00:00"), "origin должен быть ISO-строкой времени с часовым поясом"),
            (changed(origin=7), "origin должен быть ISO-строкой времени с часовым поясом"),
            (changed(origin="не время, а значение файла"), "origin должен быть ISO-строкой времени с часовым поясом"),
        ]
        self.assert_refused(cases)
        # The spoiled value is not repeated to the reader.
        self.assertNotIn("значение файла", str(self.refusal(changed(origin="не время, а значение файла"))))

    def test_a_spoiled_transmission_is_refused_in_one_russian_line(self):
        silent = transmission("X", "c", 0, 1, 100_000_000)
        narrow = transmission("X", "c", 0, 1, 100_000_000)
        del narrow["bandwidth_hz"]
        many = [transmission(f"T{number}", "c", 0, 0.1, 100_000_000) for number in range(2001)]
        cases = [
            (scenario([]), "transmissions должен быть списком из 1–2000 передач"),
            (scenario(many), "transmissions должен быть списком из 1–2000 передач"),
            (rewritten(lambda value: value["data"].update(transmissions={})), "transmissions должен быть списком из 1–2000 передач"),
            (scenario([7]), "Каждая передача должна быть объектом"),
            (rewritten(lambda value: value["data"]["transmissions"][0].pop("class")),
             "Каждая передача содержит id, class, started_at, ended_at, frequency_hz и emitting"),
            (scenario([ROWS[1], ROWS[1]]), "id объектов протокола должны быть различными"),
            (scenario([transmission("X", "c", 1, 1, 100_000_000)]), "ended_at объекта протокола должен быть позже started_at"),
            (scenario([narrow]), "Излучающая передача содержит ещё bandwidth_hz и level_dbm и может содержать position и group"),
            (scenario([dict(ROWS[0], note="лишшее")]),
             "Излучающая передача содержит ещё bandwidth_hz и level_dbm и может содержать position и group"),
            (scenario([dict(silent, bandwidth_hz=20_000, level_dbm=-60.0, emitting=False)]),
             "Неизлучающая передача не задаёт bandwidth_hz и level_dbm"),
            (scenario([transmission("X", "c", 0, 1, 100_000_000, bandwidth_hz=0)]),
             "bandwidth_hz должен быть целым числом от 1 до 20000000000"),
            (scenario([transmission("X", "c", 0, 1, 100_000_000, level_dbm="громко")]),
             "level_dbm должен быть конечным числом"),
            (scenario([transmission("X", "c", 0, 1, 100_050_000)]), 'Передача "X" на частоте вне сетки приёмника сценария'),
            (scenario([transmission("X", "c", -0.1, 1, 100_000_000)]), PERIOD_TEXT),
            (scenario([transmission("X", "c", 5, 6.3, 100_000_000)]), PERIOD_TEXT),
            (scenario([transmission("X", "c", 5, 6.3, 100_100_000, emitting=False)]), PERIOD_TEXT),
        ]
        self.assert_refused(cases)

    def refusal(self, raw):
        with self.assertRaises(ValueError) as caught:
            load_scenario(raw)
        return caught.exception

    def assert_refused(self, cases):
        for raw, refusal in cases:
            with self.subTest(head=raw[:70]):
                message = str(self.refusal(raw))
                self.assertEqual(message, refusal)
                self.assertRegex(message, "[А-Яа-яЁё]")
                self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
                self.assertNotRegex(message, r"[\x00-\x1f\x7f-\x9f]")


class CommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "scenario.json").write_bytes(scenario())
        self.errors = io.StringIO()
        self.done = rehearsed()

    def run_command(self, *arguments):
        with patch("sys.stderr", self.errors):
            code = main([str(self.root / "scenario.json"), *arguments])
        message = self.errors.getvalue()
        self.errors.seek(0)
        self.errors.truncate(0)
        return code, message

    def test_three_files_are_written_and_read_by_the_pilot_command(self):
        target = self.root / "rehearsed"
        code, error = self.run_command("--threshold=-80", "--output-dir", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(sorted(path.name for path in target.iterdir()), sorted(FILES))
        self.assertEqual((target / "window.json").read_bytes(), self.done["window"])
        self.assertEqual((target / "protocol.json").read_bytes(), self.done["protocol"])
        self.assertEqual((target / "report.txt").read_bytes(), self.done["report"].encode("utf-8"))
        check = self.root / "check.txt"
        with patch("sys.stderr", io.StringIO()):
            code = pilot_main([str(target / "window.json"), "--protocol", str(target / "protocol.json"),
                               "--output", str(check)])
        self.assertEqual(code, 0)
        self.assertEqual(check.read_bytes(), (target / "report.txt").read_bytes())
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["check.txt", "rehearsed", "scenario.json"])

    def test_the_threshold_is_read_after_a_space_and_after_an_equal_sign(self):
        for number, arguments in enumerate((("--threshold", "-80"), ("--threshold=-80",))):
            with self.subTest(arguments=arguments):
                target = self.root / f"rehearsed-{number}"
                code, error = self.run_command(*arguments, "--output-dir", str(target))
                self.assertEqual((code, error), (0, ""))
                self.assertEqual((target / "report.txt").read_bytes(), self.done["report"].encode("utf-8"))

    def test_an_existing_catalogue_is_left_alone(self):
        target = self.root / "rehearsed"
        target.mkdir()
        code, error = self.run_command("--threshold=-80", "--output-dir", str(target))
        self.assertEqual(code, 2)
        self.assertEqual(error, f"Ошибка репетиции: Не записываю: {target} уже существует; выберите новый каталог\n")
        self.assertEqual(list(target.iterdir()), [])
        (target / "хранится.txt").write_text("хранится", encoding="utf-8")
        code, error = self.run_command("--threshold=-80", "--output-dir", str(target))
        self.assertEqual((code, error), (2, f"Ошибка репетиции: Не записываю: {target} уже существует; выберите "
                                            "новый каталог\n"))
        file, link = self.root / "file.txt", self.root / "link"
        file.write_text("хранится", encoding="utf-8")
        link.symlink_to(self.root / "nowhere")
        for path in (file, link):
            with self.subTest(path=path.name):
                code, error = self.run_command("--threshold=-80", "--output-dir", str(path))
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith("Ошибка репетиции: Не записываю: "), error)
        self.assertEqual(file.read_text(encoding="utf-8"), "хранится")
        self.assertTrue(link.is_symlink())
        self.assertEqual([path.name for path in target.iterdir()], ["хранится.txt"])
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["file.txt", "link", "rehearsed", "scenario.json"])

    def test_a_failed_write_leaves_nothing_behind(self):
        target = self.root / "rehearsed"
        for name in ("radioinspector.pilot_rehearsal.os.fsync", "radioinspector.pilot_rehearsal.os.replace"):
            with self.subTest(name=name), patch(name, side_effect=OSError(name)):
                code, error = self.run_command("--threshold=-80", "--output-dir", str(target))
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith("Ошибка репетиции: "), error)
            self.assertEqual([path.name for path in self.root.iterdir()], ["scenario.json"])
        code, error = self.run_command("--threshold=-80", "--output-dir", str(target))
        self.assertEqual((code, error), (0, ""))

    def test_a_refused_input_creates_nothing(self):
        target = self.root / "rehearsed"
        (self.root / "scenario.json").write_bytes(scenario([]))
        code, error = self.run_command("--threshold=-80", "--output-dir", str(target))
        self.assertEqual((code, error), (2, "Ошибка репетиции: transmissions должен быть списком из 1–2000 передач\n"))
        (self.root / "scenario.json").write_bytes(scenario())
        for value in ("nan", "громко"):
            code, error = self.run_command(f"--threshold={value}", "--output-dir", str(target))
            self.assertEqual(code, 2)
            self.assertTrue(error.startswith("Ошибка репетиции: Порог "), error)
        missing = self.root / "missing" / "rehearsed"
        code, error = self.run_command("--threshold=-80", "--output-dir", str(missing))
        self.assertEqual(code, 2)
        self.assertTrue(error.startswith("Ошибка репетиции: "), error)
        self.assertFalse(os.path.lexists(missing))
        self.assertEqual([path.name for path in self.root.iterdir()], ["scenario.json"])


if __name__ == "__main__":
    unittest.main()
