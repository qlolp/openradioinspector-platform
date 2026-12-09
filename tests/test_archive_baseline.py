"""Difference of a period of a session archive from a baseline: synthetic recordings only, no hardware."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from statistics import median
import unittest
from unittest.mock import patch

from radioinspector import archive_baseline, baseline_export
from radioinspector.archive_baseline import (
    BASELINE_EDGES_TEXT, BASELINE_FIRST, BASELINE_ORDER, COMPARISON, INCREASE_TEXT, METHOD, NO_BASELINE, NO_INCREASE,
    NO_OBSERVATION, NO_SWEEPS, OTHER_GRID_TEXT, POLLUTED_TEXT, SETTINGS_TEXT, SOURCE_TEXT,
    STALE_TEXT, SWEEPS_CAP, VALUES_CAP, build_difference, difference_bounds, increase_value, render_difference,
)
from radioinspector.archive_reader import DAMAGED_SWEEP, NOT_ARCHIVE, NO_ORDER, SEVERAL_STREAMS, ArchiveReader
from radioinspector.baseline_export import (
    CARRIED, DAMAGED, FORMAT, OTHER_SOURCE, export_json, export_text, from_archive, main, parse_increase,
)
from radioinspector.contracts import SessionEvent
from radioinspector.observation_conclusion import level_limits
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.period_conclusion import EDGES_TEXT, SELECTION_TEXT
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.sweep_settings import same_json
from tests.test_period_conclusion import BASE, FORBIDDEN, ROOT, at, dump, entries, session_of, sweep
from tests.test_session_journal import patch_row

INCREASE = 6
GRID = [100_000_000, 100_100_000, 100_200_000]
OTHER = [433_920_000, 433_930_000, 433_940_000]
NOISE = [-90.0, -91.0, -92.0]
SETTINGS = {"adapter": "simulator", "rbw_hz": 10_000}
# Levels of the sweeps of the observation of the document that differ from the noise: a signal on 100 MHz in four
# sweeps in a row and two short bursts on 100.1 MHz.
SIGNALS = {14: [-45.0, -91.0, -92.0], 15: [-44.0, -91.0, -92.0], 16: [-46.0, -91.0, -92.0], 17: [-45.0, -91.0, -92.0],
           20: [-90.0, -60.0, -92.0], 25: [-90.0, -62.0, -92.0]}
# The first twelve sweeps of the record are the baseline: it ends at the twelfth second, where the observation begins.
UNTIL = at(12)
UNTIL_MOMENT = datetime(2026, 12, 7, 8, 0, 12, tzinfo=timezone.utc)
EXAMPLE = """Отличия от эталона по архиву сеанса

Описывает, где наблюдение за период отличается от эталона — уровня каждой частоты сетки в эталонном периоде той же записи. Это не заключение об отсутствии устройств.

Условия. Сеанс "session", поток "stream". Эталон: период до 2026-12-07T08:00:12Z, начало не ограничено; свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:11.500000Z, 11.5 с: 12 свипов. Наблюдение: период с 2026-12-07T08:00:12Z, конец не ограничен; свипы записаны с 2026-12-07T08:00:12Z по 2026-12-07T08:00:29.500000Z, 17.5 с: 18 свипов, через 0.5 с после конца эталона; учтены свипы, поступившие в архив с порядковым номером не больше 30. Отличие — уровень частоты не менее чем на 6 dB выше эталона.

Участок 1: с 2026-12-07T08:00:12Z по 2026-12-07T08:00:29.500000Z, 17.5 с; диапазон 100 МГц–100.2 МГц, 3 частотных отсчёта, 18 свипов; эталон — 12 свипов той же сетки; настройки свипа одинаковы в эталоне и наблюдении.
По приросту 6 dB зарегистрировано 6 отсчётов из 54 (18 свипов × 3 частотных отсчёта) — в 2 частотных отсчётах из 3: 100 МГц — 4 из 18 (эталон -90 dBm, наибольший прирост 46 dB, уровень -44 dBm, свип "sweep-015", с 2026-12-07T08:00:14Z по 2026-12-07T08:00:17Z); 100.1 МГц — 2 из 18 (эталон -91 dBm, наибольший прирост 31 dB, уровень -60 dBm, свип "sweep-020", с 2026-12-07T08:00:20Z по 2026-12-07T08:00:25Z).

Зарегистрированное за период. По приросту 6 dB зарегистрировано 6 отсчётов из 54 — в 2 частотных отсчётах сетки. Наибольший прирост за период: 46 dB на частоте 100 МГц — уровень -44 dBm против эталона -90 dBm, свип "sweep-015", участок 1.

Что этим не доказано.
- Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.
- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.
- Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с эталоном той же записи и не моделирует приёмник, отношение сигнал/шум и детектор.
- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.
- Эталон — медиана по свипам эталонного периода: передатчик, который работал больше чем в половине этих свипов, в эталон вошёл и отличием не станет.
- Эталон мог устареть: новое легальное оборудование, смена фона и условий измерения дают отличие, которое не является признаком закладки.
- Отличие от эталона — не опознание источника: сигнал выше эталона может быть и легальным, и сторонним; отождествление здесь не выполняется.
- Период эталона задан шире записи: после последнего 0.5 с свипов потока в архиве нет, эталон по ним не строился.
Источник: архив сеанса, эталон — 12 свипов, наблюдение — 18 свипов, SHA-256 записи эталона: 84fa3bfe000e8cf90b9952b729baf304ea53b706256c572bdc2f82a5552cf966, SHA-256 записи наблюдения: bf897cd1a2a68965f45413c1a03e4ee02bea8da0b944620fc44ce64944db3cca.
"""
OPTIONS = ("--session", "session", "--baseline-until", UNTIL, "--increase", "6")
SPOILED = "Записанные отличия не совпадают с пересчитанными"
BOUNDARY = "Граница поступления должна быть целым неотрицательным числом"
ORDER = "Свипы периода должны идти в порядке времени начала"


def run(argv):
    """The baseline command with its arguments as given, its output and its error text."""
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        return main(argv), out.getvalue(), err.getvalue()


def quiet(number, levels=NOISE, start=None, *, grid=GRID, **options):
    """A sweep half a second long with the given levels; it starts ``start`` seconds after BASE."""
    start = number if start is None else start
    return sweep(number, (start, 0), (start, 500), list(levels), grid=grid,
                 settings=options.pop("settings", SETTINGS), **options)


def record():
    """The sweeps of the document: thirty, the first twelve the baseline, the rest the observation."""
    return [quiet(number, SIGNALS.get(number, NOISE)) for number in range(30)]


def arrivals(record, first=0):
    """The events of the arrival of the sweeps, numbered from ``first`` as the session service numbers them."""
    return [SessionEvent(number + 2, "sweep.received", source.interval.started_at, "session", {"sweep_id": source.id})
            for number, source in enumerate(record, start=first)]


class Archive:
    """A session archive written through the store of the core: the example, unless other sweeps are given."""

    def __init__(self, root, recording=None, compact=False, streams=("stream",)):
        self.path = Path(root) / "archive.sqlite"
        self.store = SQLiteSessionStore(str(self.path), compact_sweep_events=compact)
        self.store.save_session(session_of(*streams))
        recording = record() if recording is None else recording
        self.store.record_sweeps(recording, events=arrivals(recording))

    def read(self, **options):
        """The difference of the document over the baseline up to its end and all the sweeps after it."""
        return from_archive(str(self.path), **dict({"session_id": "session", "baseline_until": UNTIL,
                                                    "increase_db": INCREASE}, **options))["difference"]


def build(baseline, observed, **options):
    """The difference over sweeps given without an archive: the baseline ends at the twelfth second."""
    options.setdefault("boundary", 30)
    options.setdefault("baseline_until", UNTIL)
    return build_difference(entries(baseline), entries(observed), options.pop("increase_db", INCREASE), **options)


def codes(difference):
    return [entry["code"] for entry in difference["not_established"]]


def texts(difference):
    return [entry["text"] for entry in difference["not_established"]]


def without_digests(difference):
    source = {key: value for key, value in difference["source"].items()
              if key not in ("record_sha256", "baseline_sha256")}
    return {**difference, "source": source}


class BoundsTests(unittest.TestCase):
    def test_the_baseline_ends_before_the_observation_begins(self):
        self.assertEqual(difference_bounds(at(2), at(12), None, at(20)), (BASE + timedelta(seconds=2), UNTIL_MOMENT,
                                                                         UNTIL_MOMENT, BASE + timedelta(seconds=20)))
        # Without a start the observation begins where the baseline ends.
        self.assertEqual(difference_bounds(None, UNTIL, None, None)[2:], (UNTIL_MOMENT, None))
        # A baseline without an end of its own ends where the observation begins.
        self.assertEqual(difference_bounds(None, None, at(10), None),
                         (None, BASE + timedelta(seconds=10), BASE + timedelta(seconds=10), None))
        self.assertEqual(difference_bounds(at(2), None, at(10), None)[::3], (BASE + timedelta(seconds=2), None))
        for baseline_start, baseline_until, start, until, message in (
                (None, None, None, None, NO_OBSERVATION),
                (at(2), at(12), at(11), None, BASELINE_FIRST),
                (at(12), at(12), None, None, BASELINE_ORDER),
                (at(12), at(10), None, None, BASELINE_ORDER),
                (at(11), None, at(10), None, BASELINE_ORDER),
                (at(10), None, at(10), None, BASELINE_ORDER),
                ("сейчас", at(12), None, None, "Некорректное время начала эталона: сейчас"),
                (None, "потом", None, None, "Некорректное время конца эталона: потом"),
                (None, UNTIL, "сейчас", None, "Некорректное время начала периода: сейчас"),
                (None, UNTIL, at(20), at(19), "Конец периода должен быть позже начала")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, re.escape(message)):
                difference_bounds(baseline_start, baseline_until, start, until)
        # A long spoiled value is passed on as the core writes it: the command is what cuts it.
        with self.assertRaises(ValueError) as caught:
            difference_bounds(None, UNTIL, None, "п" * 300)
        self.assertEqual(str(caught.exception), "Некорректное время конца периода: " + "п" * 300)

    def test_the_increase_is_a_finite_number_of_decibels(self):
        self.assertEqual((increase_value(None), increase_value(0), increase_value(120), increase_value(6)),
                         (None, 0.0, 120.0, 6.0))
        for value in (-1, 121, True, "6", float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, INCREASE_TEXT):
                increase_value(value)



class BuilderTests(unittest.TestCase):
    def test_the_example_in_numbers(self):
        sweeps = record()
        difference = build(sweeps[:12], sweeps[12:])
        conditions = difference["conditions"]
        self.assertEqual((difference["method"], conditions["increase_db"], conditions["comparison"]),
                         (METHOD, 6.0, COMPARISON))
        self.assertEqual((conditions["from"], conditions["until"], conditions["started_at"], conditions["ended_at"],
                          conditions["duration_seconds"], conditions["sweeps"]),
                         (UNTIL, None, at(12), at(29, 500), 17.5, 18))
        # The first sweep of the observation begins half a second after the last one of the baseline has ended.
        self.assertEqual((conditions["before_seconds"], conditions["after_seconds"], conditions["between_seconds"]),
                         (0.0, None, 0.5))
        self.assertEqual(conditions["baseline"], {
            "from": None, "until": UNTIL, "started_at": at(0), "ended_at": at(11, 500), "duration_seconds": 11.5,
            "before_seconds": None, "after_seconds": 0.5, "sweeps": 12})
        first = difference["runs"][0]
        self.assertEqual({key: first[key] for key in (
            "started_at", "ended_at", "duration_seconds", "first_sweep_id", "last_sweep_id", "min_hz", "max_hz",
            "points", "sweeps", "compared", "baseline_sweeps", "settings_variants", "baseline_levels")}, {
            "started_at": at(12), "ended_at": at(29, 500), "duration_seconds": 17.5, "first_sweep_id": "sweep-012",
            "last_sweep_id": "sweep-029", "min_hz": 100_000_000, "max_hz": 100_200_000, "points": 3, "sweeps": 18,
            "compared": True, "baseline_sweeps": 12, "settings_variants": 1, "baseline_levels": NOISE})
        self.assertEqual(first["registered"], {"increase_db": 6.0, "comparison": "at_least", "exceeding_samples": 6,
                                               "samples": 54, "bins_with_exceedance": 2})
        self.assertEqual(first["bins"], [
            {"offset": 0, "frequency_hz": 100_000_000, "baseline_dbm": -90.0, "exceeding": 4, "samples": 18,
             "increase_db": 46.0, "level_dbm": -44.0, "sweep_id": "sweep-015", "first_at": at(14), "last_at": at(17)},
            {"offset": 1, "frequency_hz": 100_100_000, "baseline_dbm": -91.0, "exceeding": 2, "samples": 18,
             "increase_db": 31.0, "level_dbm": -60.0, "sweep_id": "sweep-020", "first_at": at(20), "last_at": at(25)}])
        self.assertEqual(difference["registered"], {"increase_db": 6.0, "comparison": "at_least", "exceeding_samples": 6,
                                                    "samples": 54, "runs_compared": 1, "runs_without_baseline": 0})
        self.assertEqual(difference["peak"], dict(first["bins"][0], run=1))
        self.assertEqual(sorted(difference), ["conditions", "method", "not_established", "peak", "registered",
                                              "runs", "source"])
        self.assertTrue(same_json(difference, json.loads(json.dumps(difference, allow_nan=False))))

    def test_the_baseline_is_the_median_of_a_bin(self):
        # A burst in fewer than half of the sweeps of the baseline leaves the baseline where the noise is ...
        burst = [quiet(0), quiet(1, [-90.0, -40.0, -90.0]), quiet(2), quiet(3)]
        self.assertEqual(build(burst, [quiet(4)], baseline_until=at(4))["runs"][0]["baseline_levels"], NOISE)
        # ... and a signal in more than half of them is the baseline: the same signal later is no difference.
        always = [quiet(0, [-40.0, -90.0, -90.0]), quiet(1, [-40.0, -90.0, -90.0]), quiet(2),
                  quiet(3, [-40.0, -90.0, -90.0])]
        difference = build(always, [quiet(4, [-40.0, -90.0, -90.0])], baseline_until=at(4))
        self.assertEqual(difference["runs"][0]["baseline_levels"], [-40.0, -90.0, -90.0])
        self.assertIsNone(difference["peak"])
        self.assertEqual(difference["registered"]["exceeding_samples"], 0)

    def test_the_median_of_an_even_count_is_between_the_middle_two(self):
        baseline = [quiet(0, [-92.0, -91.0, -93.0]), quiet(1, [-88.0, -91.0, -89.0])]
        self.assertEqual(build(baseline, [quiet(2)], baseline_until=at(2))["runs"][0]["baseline_levels"],
                         [-90.0, -91.0, -91.0])

    def test_a_difference_is_at_least_the_increase(self):
        baseline = [quiet(0), quiet(1)]
        at_least = build(baseline, [quiet(2, [-84.0, -91.0, -85.5])], baseline_until=at(2))
        self.assertEqual([(entry["offset"], entry["exceeding"]) for entry in at_least["runs"][0]["bins"]],
                         [(0, 1), (2, 1)])
        # A rise of five and a half decibels is below an increase of six.
        below = build(baseline, [quiet(2, [-84.5, -85.0, -92.0])], baseline_until=at(2))
        self.assertEqual([(entry["offset"], entry["exceeding"]) for entry in below["runs"][0]["bins"]], [(1, 1)])
        # Without an increase every rise counts, and a fall never does.
        any_rise = build(baseline, [quiet(2, [-89.5, -90.5, -93.0])], baseline_until=at(2), increase_db=0)
        self.assertEqual([(entry["offset"], entry["exceeding"]) for entry in any_rise["runs"][0]["bins"]],
                         [(0, 1), (1, 1)])
        # A level equal to the baseline is not below it: without an increase it counts too.
        level = build(baseline, [quiet(2, [-90.0, -91.5, -92.0])], baseline_until=at(2), increase_db=0)
        self.assertEqual([(entry["offset"], entry["exceeding"]) for entry in level["runs"][0]["bins"]], [(0, 1), (2, 1)])

    def test_a_run_without_a_baseline_is_counted_and_not_compared(self):
        sweeps = record()
        observed = sweeps[12:14] + [quiet(14, NOISE, grid=OTHER)] + sweeps[15:]
        difference = build(sweeps[:12], observed)
        self.assertEqual([(run["compared"], run["sweeps"]) for run in difference["runs"]],
                         [(True, 2), (False, 1), (True, 15)])
        alone = difference["runs"][1]
        self.assertEqual({key: alone[key] for key in (
            "baseline_sweeps", "settings_variants", "registered", "baseline_levels", "bins", "min_hz", "max_hz")},
            {"baseline_sweeps": None, "settings_variants": None, "registered": None, "baseline_levels": None,
             "bins": None, "min_hz": OTHER[0], "max_hz": OTHER[-1]})
        # The signal on 100 MHz began in the fourteenth sweep, which is not compared: three are left.
        self.assertEqual(difference["registered"], {"increase_db": 6.0, "comparison": "at_least", "exceeding_samples": 5,
                                                    "samples": 51, "runs_compared": 2, "runs_without_baseline": 1})
        self.assertEqual(difference["peak"]["exceeding"], 3)
        self.assertIn({"code": "other_grid", "text": OTHER_GRID_TEXT.format(runs="1 участке", points="3 отсчёта")},
                      difference["not_established"])
        self.assertIn("1 свип; сетки в эталоне нет, участок не сравнивался.", render_difference(difference))

    def test_a_grid_of_the_baseline_that_the_observation_lacks_is_unused(self):
        sweeps = record()
        baseline = sweeps[:12] + [quiet(11, NOISE, 11.5, grid=OTHER, identifier="other")]
        difference = build(baseline, sweeps[12:])
        self.assertEqual(difference["source"]["baseline_sweeps"], 13)
        self.assertEqual([(run["compared"], run["baseline_sweeps"]) for run in difference["runs"]], [(True, 12)])
        self.assertNotIn("other_grid", codes(difference))

    def test_every_grid_of_the_baseline_serves_its_own_runs(self):
        sweeps = record()
        baseline = sweeps[:12] + [quiet(11, NOISE, 11.5, grid=OTHER)]
        observed = [sweeps[12], quiet(13, [-50.0, -91.0, -92.0], grid=OTHER, identifier="other-1"), sweeps[14]]
        difference = build(baseline, observed)
        # Each run is judged against the baseline of its own grid: -50 dBm is a rise of 40 dB on both.
        self.assertEqual([(run["compared"], run["sweeps"], run["baseline_sweeps"]) for run in difference["runs"]],
                         [(True, 1, 12), (True, 1, 1), (True, 1, 12)])
        self.assertNotIn("other_grid", codes(difference))
        self.assertEqual([(entry["frequency_hz"], entry["baseline_dbm"], entry["exceeding"], entry["increase_db"])
                          for run in difference["runs"] for entry in run["bins"]],
                         [(433_920_000, -90.0, 1, 40.0), (100_000_000, -90.0, 1, 45.0)])
        self.assertEqual((difference["peak"]["run"], difference["registered"]["samples"]), (3, 9))

    def test_the_first_among_equals_keeps_the_rise(self):
        baseline = [quiet(0), quiet(1)]
        observed = [quiet(2, [-50.0, -91.0, -92.0]), quiet(3, [-50.0, -91.0, -92.0]), quiet(4)]
        entry = build(baseline, observed, baseline_until=at(2))["runs"][0]["bins"][0]
        self.assertEqual((entry["exceeding"], entry["increase_db"], entry["sweep_id"], entry["first_at"],
                          entry["last_at"]), (2, 40.0, "sweep-002", at(2), at(3)))

    def test_bins_are_ranked_by_count_and_then_by_frequency(self):
        baseline = [quiet(0), quiet(1)]
        observed = [quiet(number, [-50.0, -50.0, -92.0]) for number in (2, 3)] + [quiet(4, [-92.0, -50.0, -50.0])]
        difference = build(baseline, observed, baseline_until=at(2))
        self.assertEqual([(entry["offset"], entry["exceeding"]) for entry in difference["runs"][0]["bins"]],
                         [(1, 3), (0, 2), (2, 1)])
        # The greatest rise, not the greatest count, is the peak of the period.
        self.assertEqual((difference["peak"]["offset"], difference["peak"]["increase_db"], difference["peak"]["exceeding"]),
                         (2, 42.0, 1))

    def test_settings_variants_join_the_baseline_and_the_observation(self):
        sweeps = record()
        other = {"adapter": "simulator", "rbw_hz": 25_000}
        same = build(sweeps[:12], [quiet(number, SIGNALS.get(number, NOISE), settings=other) for number in range(12, 30)])
        self.assertEqual(same["runs"][0]["settings_variants"], 2)
        self.assertIn({"code": "different_settings", "text": SETTINGS_TEXT.format(where="участка 1")},
                      same["not_established"])
        self.assertEqual(codes(same)[-2:], ["different_settings", "baseline_edges"])
        alike = build(sweeps[:12], sweeps[12:])
        self.assertEqual(alike["runs"][0]["settings_variants"], 1)
        self.assertNotIn("different_settings", codes(alike))
        # Per-sweep metadata is not a setting.
        numbered = [quiet(number, NOISE, settings={"adapter": "simulator", "rbw_hz": 10_000, "sequence": number})
                    for number in range(12)]
        self.assertEqual(build(numbered, [quiet(12, NOISE)])["runs"][0]["settings_variants"], 1)
        # More than three compared runs with different settings are counted, not listed.
        mixed = [quiet(12 + number, NOISE, 12 + number, grid=OTHER if number % 2 else GRID, settings=other)
                 for number in range(8)]
        many = build(sweeps[:12], mixed)
        self.assertEqual([(run["compared"], run["settings_variants"]) for run in many["runs"]],
                         [(True, 2), (False, None)] * 4)
        self.assertIn({"code": "different_settings", "text": SETTINGS_TEXT.format(where="4 участков")},
                      many["not_established"])

    def test_not_more_than_ten_bins_are_described(self):
        grid = [100_000_000 + 10_000 * offset for offset in range(12)]
        baseline = [quiet(0, [-90.0] * 12, grid=grid), quiet(1, [-90.0] * 12, grid=grid)]
        observed = [quiet(2, [-50.0] * 12, grid=grid)]
        difference = build(baseline, observed, baseline_until=at(2))
        self.assertEqual(len(difference["runs"][0]["bins"]), 12)
        text = render_difference(difference)
        self.assertEqual(text.count("— 1 из 1"), 10)
        self.assertIn("; полный список — в артефакте отличий (--json).", text)
        with patch.object(archive_baseline, "MAX_SHOWN_BINS", 12):
            self.assertNotIn("полный список", render_difference(difference))

    def test_not_more_than_ten_runs_are_described(self):
        baseline = [quiet(0), quiet(1)]
        observed = [quiet(2 + number, NOISE, grid=OTHER if number % 2 else GRID) for number in range(6)]
        with patch.object(archive_baseline, "MAX_SHOWN_RUNS", 3):
            text = render_difference(build(baseline, observed, baseline_until=at(2)))
        self.assertEqual(text.count("Участок "), 3)
        self.assertIn("Ещё 3 участка не показаны; их данные — в артефакте отличий (--json).", text)

    def test_nothing_above_the_baseline(self):
        sweeps = record()
        difference = build(sweeps[:12], [quiet(number) for number in range(12, 30)])
        first = difference["runs"][0]
        self.assertEqual((first["registered"], first["bins"]), (
            {"increase_db": 6.0, "comparison": "at_least", "exceeding_samples": 0, "samples": 54,
             "bins_with_exceedance": 0}, []))
        self.assertEqual((difference["peak"], difference["registered"]["exceeding_samples"]), (None, 0))
        self.assertNotIn("identification", codes(difference))
        text = render_difference(difference)
        self.assertIn("По приросту 6 dB отличий не зарегистрировано: все 54 отсчёта (18 свипов × 3 частотных отсчёта) "
                      "не выше эталона на этот прирост. Это не означает отсутствия устройств.", text)
        self.assertIn("Зарегистрированное за период. По приросту 6 dB отличий не зарегистрировано: все 54 отсчёта не "
                      "выше эталона на этот прирост.", text)

    def test_nothing_compared_at_all(self):
        text = render_difference(build([quiet(0)], [quiet(1, NOISE, grid=OTHER)], baseline_until=at(1)))
        self.assertIn("Зарегистрированное за период. Ни один участок наблюдения не сравнивался с эталоном: их сетки в "
                      "эталоне нет.", text)

    def test_the_bounds_of_both_periods_come_into_the_difference(self):
        sweeps = record()
        # The baseline begins a second and a half before its first sweep and ends where its last one does; the
        # observation is given both bounds and ends where its last sweep does.
        difference = build(sweeps[2:12], sweeps[12:20], baseline_start=at(0.5), baseline_until=at(11.5), start=at(12),
                           until=at(19.5))
        recorded = difference["conditions"]["baseline"]
        self.assertEqual((recorded["from"], recorded["until"], recorded["started_at"], recorded["before_seconds"],
                          recorded["after_seconds"], recorded["sweeps"]), (at(0.5), at(11.5), at(2), 1.5, 0.0, 10))
        conditions = difference["conditions"]
        self.assertEqual((conditions["from"], conditions["until"], conditions["ended_at"], conditions["after_seconds"],
                          conditions["sweeps"], conditions["between_seconds"]),
                         (at(12), at(19.5), at(19, 500), 0.0, 8, 0.5))
        self.assertIn({"code": "baseline_edges", "text": BASELINE_EDGES_TEXT.format(edges="до первого свипа 1.5 с")},
                      difference["not_established"])
        self.assertNotIn("period_edges", codes(difference))
        # Both ends of the baseline without a sweep are named in one line.
        wider = build(sweeps[2:12], sweeps[12:14], baseline_start=at(0.5))
        self.assertIn({"code": "baseline_edges", "text": BASELINE_EDGES_TEXT.format(
            edges="до первого свипа 1.5 с и после последнего 0.5 с")}, wider["not_established"])
        self.assertNotIn("period_edges", codes(wider))
        # The observation may begin later than the baseline ends: the time between them is named.
        later = build(sweeps[:12], sweeps[20:26], start=at(20), until=at(26))
        self.assertEqual((later["conditions"]["from"], later["conditions"]["between_seconds"],
                          later["conditions"]["after_seconds"]), (at(20), 8.5, 0.5))
        self.assertIn({"code": "period_edges", "text": EDGES_TEXT.format(edges="после последнего 0.5 с")},
                      later["not_established"])

    def test_a_baseline_without_an_end_of_its_own_ends_where_the_observation_begins(self):
        sweeps = record()
        open_ = build(sweeps[:12], sweeps[12:], baseline_until=None, start=UNTIL)
        self.assertEqual((open_["conditions"]["baseline"]["until"], open_["source"]["baseline_until"],
                          open_["conditions"]["from"]), (UNTIL, UNTIL, UNTIL))
        self.assertTrue(same_json(open_, build(sweeps[:12], sweeps[12:])))
        # The end of the baseline still has to come before the observation.
        with self.assertRaisesRegex(ValueError, BASELINE_FIRST):
            build(sweeps[:12], sweeps[12:], start=at(11))

    def test_a_start_of_the_observation_of_its_own(self):
        sweeps = record()
        difference = build(sweeps[:12], sweeps[14:], start=at(14))
        self.assertEqual((difference["conditions"]["from"], difference["conditions"]["started_at"],
                          difference["conditions"]["sweeps"]), (at(14), at(14), 16))
        self.assertEqual(texts(difference)[-1], BASELINE_EDGES_TEXT.format(edges="после последнего 0.5 с"))

    def test_order_owner_and_boundary_are_checked(self):
        sweeps = record()
        for baseline, observed, message in (
                ([sweeps[1], sweeps[0]], sweeps[12:14], ORDER),
                (sweeps[:2], [sweeps[13], sweeps[12]], ORDER),
                ([sweeps[0], quiet(1, stream="other")], sweeps[12:14], "Свипы периода принадлежат разным сеансам или потокам"),
                (sweeps[:2], [sweeps[12], quiet(13, stream="other")], "Свипы периода принадлежат разным сеансам или потокам"),
                (sweeps[:2], [quiet(12, stream="other")], "Свипы эталона и наблюдения принадлежат разным сеансам или потокам")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                build(baseline, observed)
        for boundary in (None, -1, True, "30", 30.0):
            with self.subTest(boundary=boundary), self.assertRaisesRegex(ValueError, BOUNDARY):
                build(sweeps[:2], sweeps[12:14], boundary=boundary)
        for baseline, observed, message in (([], sweeps[12:14], NO_BASELINE), (sweeps[:2], [], NO_SWEEPS)):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                build(baseline, observed)
        with self.assertRaisesRegex(ValueError, NO_INCREASE):
            build(sweeps[:2], sweeps[12:14], increase_db=None)

    def test_the_baseline_is_bounded(self):
        sweeps = record()
        with patch.object(archive_baseline, "MAX_BASELINE_SWEEPS", 3), self.assertRaisesRegex(
                ValueError, re.escape(SWEEPS_CAP.format(count=4, most="3"))):
            build(sweeps[:4], sweeps[12:14])
        with patch.object(archive_baseline, "MAX_BASELINE_VALUES", 9), self.assertRaisesRegex(
                ValueError, re.escape(VALUES_CAP.format(count="12", most="9"))):
            build(sweeps[:4], sweeps[12:14])
        self.assertEqual((archive_baseline.MAX_BASELINE_SWEEPS, archive_baseline.MAX_BASELINE_VALUES),
                         (10_000, 16_000_000))

    def test_damaged_settings_are_refused_by_name(self):
        sweeps = record()
        for baseline, observed, name in ((sweeps[:1] + [quiet(1, settings={})], sweeps[12:14], "sweep-001"),
                                         (sweeps[:2], [quiet(12, settings={})], "sweep-012")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f'Настройки свипа "{name}" в архиве некорректны'):
                build(baseline, observed)

    def test_the_digests_are_those_of_the_two_records(self):
        sweeps = record()
        difference = build(sweeps[:12], sweeps[12:])
        source = difference["source"]
        self.assertEqual({key: source[key] for key in (
            "session_id", "stream_id", "from", "until", "baseline_from", "baseline_until", "boundary", "sweeps",
            "baseline_sweeps")}, {"session_id": "session", "stream_id": "stream", "from": UNTIL, "until": None,
                                  "baseline_from": None, "baseline_until": UNTIL, "boundary": 30, "sweeps": 18,
                                  "baseline_sweeps": 12})
        self.assertEqual([len(source[key]) for key in ("record_sha256", "baseline_sha256")], [64, 64])
        self.assertNotEqual(source["record_sha256"], source["baseline_sha256"])

    def test_what_the_difference_does_not_establish_follows_the_record(self):
        sweeps = record()
        difference = build(sweeps[:12], sweeps[12:])
        self.assertEqual(codes(difference), ["selection", "absence", "probability", "missed_transmitter", "polluted",
                                             "stale", "identification", "baseline_edges"])
        reference = {entry["code"]: entry["text"] for entry in level_limits("с эталоном той же записи")}
        self.assertEqual(texts(difference)[:7], [
            SELECTION_TEXT, reference["absence"], reference["probability"], reference["missed_transmitter"],
            POLLUTED_TEXT, STALE_TEXT, SOURCE_TEXT])
        # The calculation compares levels: it does not borrow the words of the conclusions over intervals.
        self.assertIn("сравнивает записанные уровни с эталоном", reference["probability"])
        self.assertNotIn("только интервалы свипов", " ".join(texts(difference)))
        # The baseline ends half a second after its last sweep: its edge is named after the edges of the period.
        loose = build(sweeps[:11], sweeps[12:], baseline_until=at(11))
        self.assertEqual(codes(loose), ["selection", "absence", "probability", "missed_transmitter", "polluted",
                                        "stale", "identification", "period_edges", "baseline_edges"])
        self.assertEqual(texts(loose)[-2:], [EDGES_TEXT.format(edges="до первого свипа 1 с"),
                                             BASELINE_EDGES_TEXT.format(edges="после последнего 0.5 с")])
        # The baseline ends where its last sweep does: only the edge of the period is left ...
        tight = build(sweeps[:11], sweeps[12:], baseline_until=at(10.5))
        self.assertEqual(codes(tight), ["selection", "absence", "probability", "missed_transmitter", "polluted",
                                        "stale", "identification", "period_edges"])
        # ... and without a difference there is nothing to identify either.
        quiet_ = build(sweeps[:11], [quiet(number) for number in range(12, 30)], baseline_until=at(10.5))
        self.assertEqual(codes(quiet_), ["selection", "absence", "probability", "missed_transmitter", "polluted",
                                         "stale", "period_edges"])

    def test_the_text_states_no_more_than_the_difference(self):
        difference = build(record()[:12], record()[12:])
        text = render_difference(difference)
        for word in FORBIDDEN:
            self.assertNotIn(word, text)
        for line in texts(difference):
            self.assertIn("- " + line, text)
        self.assertTrue(text.startswith("Отличия от эталона по архиву сеанса\n\n"))
        self.assertIn("Эталон: период до 2026-12-07T08:00:12Z, начало не ограничено; свипы записаны с "
                      "2026-12-07T08:00:00Z по 2026-12-07T08:00:11.500000Z, 11.5 с: 12 свипов. Наблюдение: период с "
                      "2026-12-07T08:00:12Z, конец не ограничен; свипы записаны с 2026-12-07T08:00:12Z по "
                      "2026-12-07T08:00:29.500000Z, 17.5 с: 18 свипов, через 0.5 с после конца эталона;", text)
        self.assertIn("Отличие — уровень частоты не менее чем на 6 dB выше эталона.", text)
        self.assertIn("18 свипов; эталон — 12 свипов той же сетки; настройки свипа одинаковы в эталоне и наблюдении.",
                      text)
        self.assertIn("100 МГц — 4 из 18 (эталон -90 dBm, наибольший прирост 46 dB, уровень -44 dBm, свип "
                      '"sweep-015", с 2026-12-07T08:00:14Z по 2026-12-07T08:00:17Z)', text)
        self.assertIn("6 отсчётов из 54 — в 2 частотных отсчётах сетки. Наибольший прирост за период: 46 dB на частоте "
                      "100 МГц — уровень -44 dBm против эталона -90 dBm, свип \"sweep-015\", участок 1.", text)
        self.assertIn("настройки свипа одинаковы в эталоне и наблюдении.", text)
        split = render_difference(build(record()[:12], record()[12:14] + [quiet(14, NOISE, grid=OTHER)] + record()[15:]))
        self.assertIn("; сетки в эталоне нет, участок не сравнивался.", split)
        varied = render_difference(build(record()[:12], [quiet(number, settings={"adapter": "simulator", "rbw_hz": 25_000})
                                                         for number in range(12, 30)]))
        self.assertIn("эталон — 12 свипов той же сетки; настройки свипа различаются: 2 различных набора.", varied)
        self.assertIn("зарегистрирован 1 отсчёт из 3 (1 свип × 3 частотных отсчёта) — в 1 частотном отсчёте из 3",
                      render_difference(build([quiet(0), quiet(1)], [quiet(2, [-50.0, -91.0, -92.0])], baseline_until=at(2))))

    def test_the_result_shares_nothing_with_the_sweeps(self):
        baseline, observed = entries(record()[:12]), entries(record()[12:])
        difference = build_difference(baseline, observed, INCREASE, baseline_until=UNTIL, boundary=30)
        kept = json.dumps(difference, sort_keys=True)
        baseline[0]["levels"][0] = -1.0
        observed[0]["frequencies_hz"].append(100_300_000)
        self.assertEqual(json.dumps(difference, sort_keys=True), kept)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = Archive(self.root)
        self.addCleanup(self.archive.store.close)

    def library(self, path=None, **options):
        return from_archive(str(path or self.archive.path), **dict(
            {"session_id": "session", "baseline_until": UNTIL, "increase_db": INCREASE}, **options))

    def test_the_archive_of_the_store_gives_the_difference_of_the_sweeps(self):
        loaded = self.library()
        self.assertEqual(sorted(loaded), ["difference", "increase_db", "source"])
        self.assertTrue(same_json(without_digests(loaded["difference"]), without_digests(build(record()[:12], record()[12:]))))
        self.assertEqual((loaded["source"]["boundary"], loaded["source"]["sweeps"], loaded["source"]["baseline_sweeps"]),
                         (30, 18, 12))
        self.assertEqual(export_text(str(self.archive.path), session_id="session", baseline_until=UNTIL,
                                     increase_db=INCREASE), EXAMPLE)
        source = loaded["source"]
        self.assertTrue(EXAMPLE.endswith("SHA-256 записи эталона: " + source["baseline_sha256"] + ", SHA-256 записи "
                                         "наблюдения: " + source["record_sha256"] + ".\n"))

    def test_the_archive_is_read_only(self):
        before = dump(self.archive.path)
        self.library()
        export_json(str(self.archive.path), session_id="session", baseline_until=UNTIL, increase_db=INCREASE)
        self.assertEqual(dump(self.archive.path), before)
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.listings(), [("session", "stream", 30)])

    def test_the_compact_archive_keeps_the_same_difference(self):
        compact = Archive(self.root / "compact", compact=True)
        self.addCleanup(compact.store.close)
        self.assertEqual(self.library(compact.path)["difference"], self.archive.read())

    def test_an_archive_without_a_journal_still_gives_the_difference(self):
        with self.archive.store._connection:
            self.archive.store._connection.execute("DROP TABLE events")
        self.assertTrue(same_json(without_digests(self.archive.read()),
                                  without_digests(build(record()[:12], record()[12:]))))

    def test_a_sweep_that_arrived_later_stays_outside_the_recorded_boundary(self):
        raw = export_json(str(self.archive.path), session_id="session", baseline_until=UNTIL, increase_db=INCREASE)
        self.archive.store.record_sweeps([quiet(30, [-50.0, -91.0, -92.0], 30)], events=arrivals([quiet(30)], first=30))
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.boundary("session"), 31)
        self.assertEqual((self.archive.read()["source"]["sweeps"], self.archive.read()["peak"]["exceeding"]),
                         (19, 5))
        # The artifact of the thirty sweeps is checked against the archive as it was, and reads the same again.
        self.assertEqual(export_text(str(self.archive.path), raw), EXAMPLE)
        self.assertEqual(export_json(str(self.archive.path), raw), raw)

    def test_the_observation_takes_the_stream_of_the_baseline(self):
        # Another stream recorded in the observation only: without a key the observation stays with the stream of
        # the baseline.
        self.archive.store.save_session(session_of("stream", "other"))
        self.archive.store.record_sweeps([quiet(50, NOISE, 13, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=13), "session", {"sweep_id": "sweep-050"})])
        difference = self.archive.read()
        self.assertEqual((difference["source"]["stream_id"], difference["conditions"]["sweeps"]), ("stream", 18))
        other = Archive(self.root / "two", streams=("stream", "other"))
        self.addCleanup(other.store.close)
        other.store.record_sweeps([quiet(50, NOISE, 3, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=3), "session", {"sweep_id": "sweep-050"})])
        with self.assertRaisesRegex(ValueError, re.escape(SEVERAL_STREAMS.format(streams="2 потока"))):
            self.library(other.path)
        # Named by the key, the other stream is a record of its own: nothing of it after its only sweep ...
        with self.assertRaisesRegex(ValueError, re.escape(f'В потоке "other" за период с {UNTIL} нет свипов')):
            self.library(other.path, stream_id="other")
        # ... and with a sweep after the baseline it is compared with its own baseline.
        other.store.record_sweeps([quiet(51, NOISE, 13, stream="other")], events=[
            SessionEvent(43, "sweep.received", BASE + timedelta(seconds=13), "session", {"sweep_id": "sweep-051"})])
        alone = self.library(other.path, stream_id="other")["difference"]
        self.assertEqual((alone["conditions"]["baseline"]["sweeps"], alone["conditions"]["sweeps"],
                          alone["source"]["stream_id"], alone["registered"]["exceeding_samples"]), (1, 1, "other", 0))

    def test_a_changed_sweep_of_either_record_is_another_source(self):
        raw = export_json(str(self.archive.path), session_id="session", baseline_until=UNTIL, increase_db=INCREASE)
        # A sweep of the observation with another level is another record of the observation ...
        with patch_row(self.archive.store, "sweeps", "levels_json", "[-45.0, -91.0, -92.0]", "id", "sweep-015"):
            with self.assertRaisesRegex(ValueError, re.escape(OTHER_SOURCE)):
                from_archive(str(self.archive.path), raw)
        # ... and a sweep of the baseline with another level is another record of the baseline, even where the
        # median, and with it every difference, stays the same.
        with patch_row(self.archive.store, "sweeps", "levels_json", "[-89.0, -91.0, -92.0]", "id", "sweep-001"):
            with self.assertRaisesRegex(ValueError, re.escape(OTHER_SOURCE)):
                from_archive(str(self.archive.path), raw)
        self.assertEqual(from_archive(str(self.archive.path), raw)["difference"], self.archive.read())

    def test_a_damaged_sweep_is_refused_by_name(self):
        with patch_row(self.archive.store, "sweeps", "levels_json", "[-50,-50]", "id", "sweep-003"):
            with self.assertRaisesRegex(ValueError, re.escape(DAMAGED_SWEEP.format(sweep='"sweep-003"'))):
                self.archive.read()
        with patch_row(self.archive.store, "sweeps", "settings_json", "{}", "id", "sweep-015"):
            with self.assertRaisesRegex(ValueError, 'Настройки свипа "sweep-015" в архиве некорректны'):
                self.archive.read()
        self.assertEqual(self.archive.read()["registered"]["exceeding_samples"], 6)

    def test_a_session_of_the_service_on_the_simulator_is_compared_with_its_own_baseline(self):
        from radioinspector.device_workers import TinySASimulator
        from radioinspector.session_service import SessionService

        now = [BASE]
        store = SQLiteSessionStore(str(self.root / "service.sqlite"))
        self.addCleanup(store.close)
        service = SessionService(clock=lambda: now[0], store=store)
        try:
            session = service.create_session({
                "id": "session", "name": "Смена", "streams": [{
                    "id": "stream", "device": "tinySA Ultra", "role": "spectrum_analyzer", "level_unit": "dBm",
                    "port": "sim://tinysa", "capabilities": ["sweep"], "settings": {
                        "adapter": "tinysa-sim", "start_hz": 100_000_000, "stop_hz": 100_200_000, "points": 3,
                        "noise_dbm": -95.0, "noise_sigma_db": 1.0, "seed": 7, "period_s": 0, "emitters": []}}]})
            service.start_session(session.id)
            adapter = TinySASimulator(session.streams[0], clock=lambda: now[0])
            for _ in range(6):
                now[0] += timedelta(seconds=1)
                service.ingest_sweep(adapter.poll())
            service.stop_session(session.id)
        finally:
            service.close()
        # The difference, counted by hand over the rows of the archive: three sweeps of the baseline, three after.
        connection = sqlite3.connect(self.root / "service.sqlite")
        self.addCleanup(connection.close)
        rows = connection.execute("SELECT started_at, levels_json FROM sweeps ORDER BY started_at, id").fetchall()
        levels = [json.loads(row[1]) for row in rows]
        baseline = [median(column) for column in zip(*levels[:3])]
        counted = sum(level - middle >= 6 for sweep in levels[3:] for level, middle in zip(sweep, baseline))
        fourth = rows[3][0]
        difference = from_archive(str(self.root / "service.sqlite"), session_id="session", baseline_until=fourth,
                                  increase_db=6)["difference"]
        self.assertEqual((difference["conditions"]["baseline"]["sweeps"], difference["conditions"]["sweeps"]), (3, 3))
        run_ = difference["runs"][0]
        self.assertEqual((run_["compared"], run_["registered"]["samples"], run_["registered"]["exceeding_samples"]),
                         (True, 9, counted))
        self.assertTrue(all(abs(a - b) < 1e-9 for a, b in zip(run_["baseline_levels"], baseline)))


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        recording = Archive(self.root)
        self.addCleanup(recording.store.close)
        self.archive = str(recording.path)
        self.text = export_text(self.archive, session_id="session", baseline_until=UNTIL, increase_db=INCREASE)
        self.artifact = export_json(self.archive, session_id="session", baseline_until=UNTIL, increase_db=INCREASE)

    def call(self, *arguments):
        return run([self.archive, *arguments])

    def difference(self, **options):
        return from_archive(self.archive, **dict({"session_id": "session", "baseline_until": UNTIL,
                                                  "increase_db": INCREASE}, **options))["difference"]

    def test_text_by_default_json_with_the_option_and_the_artifact_reads_back(self):
        target = self.root / "difference.txt"
        code, _, error = self.call(*OPTIONS, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), self.text.encode("utf-8"))
        source = json.loads(self.artifact)["data"]["source"]
        self.assertTrue(self.text.endswith("Источник: архив сеанса, эталон — 12 свипов, наблюдение — 18 свипов, SHA-256 "
                                           "записи эталона: " + source["baseline_sha256"] + ", SHA-256 записи "
                                           "наблюдения: " + source["record_sha256"] + ".\n"))
        artifact = self.root / "difference.json"
        code, _, error = self.call(*OPTIONS, "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), self.artifact)
        payload = json.loads(self.artifact)
        self.assertEqual((payload["format"], payload["format_version"]), (FORMAT, 1))
        self.assertEqual(sorted(payload["data"]), ["difference", "increase_db", "source"])
        self.assertEqual(payload["data"]["increase_db"], 6.0)
        self.assertEqual(payload["data"]["difference"], json.loads(json.dumps(self.difference())))
        check = self.root / "check.txt"
        code, _, error = self.call(str(artifact), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), target.read_bytes())
        again = self.root / "again.json"
        code, _, error = self.call(str(artifact), "--output", str(again), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), self.artifact)
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["again.json", "check.txt", "difference.json", "difference.txt"])

    def test_the_bounds_travel_with_the_artifact(self):
        bounded = self.root / "bounded.json"
        code, _, error = self.call("--session", "session", "--baseline-from", at(2), "--baseline-until", at(10),
                                   "--from", at(14), "--until", at(20), "--increase", "0", "--output", str(bounded), "--json")
        self.assertEqual((code, error), (0, ""))
        data = json.loads(bounded.read_text(encoding="utf-8"))["data"]
        self.assertEqual((data["increase_db"], data["source"]["baseline_from"], data["source"]["baseline_until"],
                          data["source"]["from"], data["source"]["until"]), (0.0, at(2), at(10), at(14), at(20)))
        self.assertEqual((data["difference"]["conditions"]["baseline"]["sweeps"], data["difference"]["conditions"]["sweeps"]),
                         (8, 6))
        code, _, error = self.call(str(bounded), "--output", str(self.root / "bounded-check.txt"))
        self.assertEqual((code, error), (0, ""))
        direct = self.root / "bounded.txt"
        code, _, error = self.call("--session", "session", "--baseline-from", at(2), "--baseline-until", at(10),
                                   "--from", at(14), "--until", at(20), "--increase", "0", "--output", str(direct))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual((self.root / "bounded-check.txt").read_bytes(), direct.read_bytes())
        self.assertNotEqual(direct.read_bytes(), self.text.encode("utf-8"))

    def test_the_baseline_is_everything_before_the_observation(self):
        # Without its own end the baseline is the twenty sweeps before the observation: the signal on 100 MHz is in
        # four of them, fewer than half, and leaves no trace in the median.
        target = self.root / "open.json"
        code, _, error = self.call("--session", "session", "--from", at(20), "--until", at(26), "--increase", "6",
                                   "--output", str(target), "--json")
        self.assertEqual((code, error), (0, ""))
        data = json.loads(target.read_bytes())["data"]
        self.assertEqual((data["source"]["baseline_sweeps"], data["source"]["baseline_until"],
                          data["difference"]["registered"]["exceeding_samples"]), (20, at(20), 2))
        self.assertEqual(data["difference"]["runs"][0]["baseline_levels"], NOISE)
        check = self.root / "open.txt"
        code, _, error = self.call(str(target), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Эталон: период до 2026-12-07T08:00:20Z, начало не ограничено; свипы записаны с "
                      "2026-12-07T08:00:00Z по 2026-12-07T08:00:19.500000Z, 19.5 с: 20 свипов.", check.read_text(encoding="utf-8"))

    def test_the_artifact_is_checked_against_the_archive(self):
        target, spoiled = self.root / "out.txt", self.root / "spoiled.json"
        for change, message in (
                (lambda data: data["difference"]["registered"].__setitem__("exceeding_samples", 5), SPOILED),
                (lambda data: data["difference"]["runs"][0]["bins"].pop(), SPOILED),
                (lambda data: data["difference"]["runs"][0]["bins"][0].__setitem__("increase_db", 45.0), SPOILED),
                (lambda data: data["difference"]["runs"][0]["baseline_levels"].__setitem__(0, -89.0), SPOILED),
                (lambda data: data["difference"]["runs"][0].__setitem__("settings_variants", 2), SPOILED),
                (lambda data: data["difference"]["peak"].__setitem__("run", 2), SPOILED),
                (lambda data: data["difference"]["not_established"].pop(), SPOILED),
                (lambda data: data["difference"]["conditions"].__setitem__("between_seconds", 1.0), SPOILED),
                (lambda data: data["difference"]["conditions"]["baseline"].__setitem__("sweeps", 11), SPOILED),
                (lambda data: data.__setitem__("increase_db", 5), SPOILED),
                (lambda data: (data["source"].__setitem__("from", at(12)), data.__setitem__("increase_db", 5)), SPOILED),
                (lambda data: data["source"].__setitem__("record_sha256", "0" * 64), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("baseline_sha256", "0" * 64), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("sweeps", 17), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("baseline_sweeps", 11), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("baseline_until", at(11)), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("until", at(20)), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", 29), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", -1), DAMAGED),
                (lambda data: data["source"].__setitem__("boundary", True), DAMAGED),
                (lambda data: data["source"].__setitem__("sweeps", 0), DAMAGED),
                (lambda data: data["source"].__setitem__("baseline_sweeps", 0), DAMAGED),
                (lambda data: data["source"].__setitem__("stream_id", ""), DAMAGED),
                (lambda data: data["source"].__setitem__("from", 12), DAMAGED),
                (lambda data: data["source"].__setitem__("baseline_from", 5), DAMAGED),
                (lambda data: data["source"].__setitem__("baseline_until", None), DAMAGED),
                (lambda data: data["source"].__setitem__("record_sha256", "zz"), DAMAGED),
                (lambda data: data["source"].pop("until"), DAMAGED),
                (lambda data: data["source"].__setitem__("extra", 1), DAMAGED),
                (lambda data: data.__setitem__("increase_db", -1), DAMAGED),
                (lambda data: data.__setitem__("increase_db", 121), DAMAGED),
                (lambda data: data.__setitem__("increase_db", "6"), DAMAGED),
                (lambda data: data.__setitem__("increase_db", True), DAMAGED),
                (lambda data: data.__setitem__("increase_db", None), DAMAGED),
                (lambda data: data.pop("increase_db"), DAMAGED),
                (lambda data: data.__setitem__("extra", 1), DAMAGED),
                (lambda data: data.__setitem__("format_version", 2), DAMAGED)):
            with self.subTest(message=message):
                value = json.loads(self.artifact)
                change(value["data"])
                spoiled.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
                code, _, error = self.call(str(spoiled), "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        value = json.loads(self.artifact)
        value["format"] = "openradioinspector-candidate-dossier"
        spoiled.write_text(json.dumps(value), encoding="utf-8")
        code, _, error = self.call(str(spoiled), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Нужен артефакт отличий от эталона\n"))
        for raw, message in ((b"[]", DAMAGED), (b"{}", DAMAGED),
                             (b'{"format": 1, "format_version": 1, "data": {}}', "Нужен артефакт отличий от эталона"),
                             (b'{"format": "x", "format_version": 1, "data": {}, "extra": 1}', DAMAGED),
                             (b"\xff", "Артефакт должен быть корректным UTF-8"),
                             (b"[", "Артефакт должен быть корректным JSON")):
            with self.subTest(raw=raw):
                spoiled.write_bytes(raw)
                code, _, error = self.call(str(spoiled), "--output", str(target))
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith(f"Ошибка экспорта: {message}"), error)
                self.assertFalse(target.exists())

    def test_options_next_to_an_artifact_and_an_oversized_one_are_refused(self):
        target, artifact = self.root / "out.txt", self.root / "difference.json"
        artifact.write_bytes(self.artifact)
        for option in (("--session", "session"), ("--stream", "stream"), ("--baseline-from", at(0)),
                       ("--baseline-until", at(12)), ("--from", at(12)), ("--until", at(20)), ("--increase", "6")):
            with self.subTest(option=option):
                code, _, error = self.call(str(artifact), *option, "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {CARRIED}\n"))
                self.assertFalse(target.exists())
        oversized = self.root / "big.json"
        oversized.write_bytes(b" " * (2_100_000 + 1))
        code, _, error = self.call(str(oversized), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Файл превышает 2 100 000 байт\n"))
        with patch.object(baseline_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaisesRegex(
                ValueError, "JSON превышает 2 100 000 байт; сохраните текст или сузьте периоды"):
            export_json(self.archive, session_id="session", baseline_until=UNTIL, increase_db=INCREASE)

    def test_the_increase_is_a_number_of_decibels(self):
        self.assertEqual((parse_increase("6"), parse_increase("0"), parse_increase("120"), parse_increase("2.5")),
                         (6.0, 0.0, 120.0, 2.5))
        for text, message in (("шесть", "Прирост задаётся одним числом в dB"), ("6 dB", "Прирост задаётся одним числом в dB"),
                              ("-6", "Прирост должен быть конечным числом от 0 до 120 dB"),
                              ("121", "Прирост должен быть конечным числом от 0 до 120 dB"),
                              ("1e999", "Прирост должен быть конечным числом от 0 до 120 dB")):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, message):
                parse_increase(text)

    def test_refusals_of_the_command(self):
        target = self.root / "out.txt"
        named = ("--session", "session", "--increase", "6")
        for option, message in (
                (OPTIONS, "Нужен --output: файл результата"),
                (("--output", str(target)), "Для отличий от эталона нужны --session, --increase"),
                (("--session", "session", "--output", str(target)), "Для отличий от эталона нужны --increase"),
                (("--increase", "6", "--output", str(target)), "Для отличий от эталона нужны --session"),
                ((*OPTIONS[:2], "--increase", "шесть", "--output", str(target)), "Прирост задаётся одним числом в dB"),
                ((*OPTIONS[:2], "--increase", "121", "--output", str(target)), INCREASE_TEXT),
                ((*named, "--output", str(target)), NO_OBSERVATION),
                ((*named, "--baseline-until", "2026-12-07T08:00:12Z", "--from", "2026-12-07T08:00:10Z",
                  "--output", str(target)), BASELINE_FIRST),
                ((*OPTIONS, "--baseline-from", "2026-12-07T08:00:12Z", "--output", str(target)), BASELINE_ORDER),
                ((*OPTIONS, "--baseline-from", "сейчас", "--output", str(target)),
                 "Некорректное время начала эталона: сейчас"),
                ((*named, "--baseline-until", "п" * 300, "--output", str(target)),
                 "Некорректное время конца эталона: значение не показано, оно длиннее 200 символов"),
                ((*OPTIONS, "--from", "2026-12-07T08:00:20Z", "--until", "2026-12-07T08:00:12Z", "--output", str(target)),
                 "Конец периода должен быть позже начала"),
                ((*OPTIONS, "--until", "сейчас", "--output", str(target)), "Некорректное время конца периода: сейчас"),
                (("--session", "missing", "--increase", "6", "--baseline-until", UNTIL, "--output", str(target)),
                 'Сеанс "missing" не найден в архиве'),
                ((*OPTIONS, "--stream", "missing", "--output", str(target)),
                 f'В потоке "missing" за период до {UNTIL} нет свипов'),
                ((*OPTIONS, "--from", at(60), "--output", str(target)), f'В потоке "stream" за период с {at(60)} нет свипов'),
                ((*named, "--baseline-from", at(60), "--baseline-until", at(70), "--output", str(target)),
                 f'В сеансе "session" за период с {at(60)} по {at(70)} нет свипов')):
            with self.subTest(option=option):
                code, _, error = self.call(*option)
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        code, _, error = self.call(*OPTIONS, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        code, _, error = self.call(*OPTIONS, "--output", str(target))
        self.assertEqual((code, error), (2, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие "
                                            "файлы не заменяются\n"))
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["out.txt"])

    def test_list_names_the_sessions_and_streams_of_the_archive(self):
        code, out, error = self.call("--list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(out, 'Сеанс "session": 1 поток, 30 свипов\n  поток "stream": 30 свипов\n')
        for option in (("--session", "session"), ("--increase", "6"), ("--output", str(self.root / "x.txt"))):
            with self.subTest(option=option):
                code, out, error = self.call("--list", *option)
                self.assertEqual((code, out, error), (2, "", "Ошибка экспорта: С ключом --list другие ключи не задаются\n"))
        code, out, error = run([str(self.root / "nowhere.txt"), "--list"])
        self.assertEqual((code, out, error),
                         (2, "", "Ошибка экспорта: Архив не открывается для чтения: unable to open database file\n"))

    def test_the_module_runs_as_a_command(self):
        done = subprocess.run([sys.executable, "-m", "radioinspector.baseline_export", "--help"], capture_output=True,
                              text=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("Найти отличия наблюдения от эталона", done.stdout)
        for name in ("--list", "--session ID", "--stream ID", "--baseline-from TIME", "--baseline-until TIME",
                     "--from TIME", "--until TIME", "--increase DB", "--output OUTPUT", "--json"):
            self.assertIn(name, done.stdout)


class RefusalTexts(unittest.TestCase):
    """Every refusal of the command: one Russian line of at most 200 characters, and the document names it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.recording = Archive(self.root)
        self.addCleanup(self.recording.store.close)
        self.archive = str(self.recording.path)
        self.artifact = self.root / "difference.json"
        self.artifact.write_bytes(export_json(self.archive, session_id="session", baseline_until=UNTIL,
                                              increase_db=INCREASE))
        self.target = self.root / "out.txt"

    def at_(self, expected, archive, *arguments):
        """The command refuses this archive with exactly ``expected`` and nothing else on the screen."""
        with patch("sys.stderr", io.StringIO()) as errors:
            self.assertEqual(main([str(archive), *arguments]), 2, arguments)
        self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {expected}\n", arguments)
        return expected

    def cli(self, expected, *arguments):
        return self.at_(expected, self.archive, *arguments)

    def library(self, path=None, **options):
        """The refusal of the library for this archive, as one line."""
        with self.assertRaises(ValueError) as caught:
            from_archive(str(path or self.archive), **dict(
                {"session_id": "session", "baseline_until": UNTIL, "increase_db": INCREASE}, **options))
        return str(caught.exception)

    def test_every_refusal_is_one_russian_line_and_the_document_names_it(self):
        document = " ".join((ROOT / "docs" / "baseline-difference.md").read_text(encoding="utf-8").split())

        def same(message):
            return message

        def dotted(*names):
            """The document keeps the name of the sweep, of the session or of the system text, not the value."""
            def replace(message):
                for name in names:
                    message = message.replace(name, "…")
                return message
            return replace

        empty = self.root / "empty.sqlite"
        empty.write_bytes(b"")
        big = self.root / "big.json"
        big.write_bytes(b" " * (2_100_000 + 1))
        written = self.root / "written.txt"
        written.write_text("", encoding="utf-8")
        wrong, spoiled = self.root / "wrong.json", self.root / "spoiled.json"
        wrong.write_text(json.dumps({"format": "other", "format_version": 1, "data": {}}), encoding="utf-8")
        spoiled.write_text("[]", encoding="utf-8")
        changed, foreign = self.root / "changed.json", self.root / "foreign.json"
        for name, edit in (("changed", lambda data: data["difference"]["conditions"].__setitem__("sweeps", 17)),
                           ("foreign", lambda data: data["source"].__setitem__("baseline_sha256", "0" * 64))):
            value = json.loads(self.artifact.read_bytes())
            edit(value["data"])
            (self.root / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
        # Two streams in the baseline period; an archive without the order of arrival.
        second = Archive(self.root / "second", streams=("stream", "other"))
        self.addCleanup(second.store.close)
        second.store.record_sweeps([quiet(50, NOISE, 3, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=3), "session", {"sweep_id": "sweep-050"})])
        old = Archive(self.root / "old")
        self.addCleanup(old.store.close)
        with old.store._connection:
            old.store._connection.execute("DROP TABLE sweep_ingestion")
        missing, nowhere = self.root / "missing.sqlite", str(self.root / "nowhere" / "x.txt")
        out = str(self.target)
        options = OPTIONS
        named = ("--session", "session", "--increase", "6")
        needed = "Для отличий от эталона нужны "

        def no_sweeps():
            self.assertEqual(self.library(start=at(60)), f'В потоке "stream" за период с {at(60)} нет свипов')
            return 'В потоке "…" за период с … нет свипов'

        def heavy():
            with patch.object(archive_baseline, "MAX_BASELINE_VALUES", 9):
                message = self.library()
            self.assertEqual(message, VALUES_CAP.format(count="12", most="9"))
            return message.replace("12 значений, это больше 9", "N значений, это больше 16 000 000")

        def system_text():
            """About a missing output directory the command passes the text of the system."""
            with patch("sys.stderr", io.StringIO()) as errors:
                self.assertEqual(main([self.archive, *options, "--output", nowhere]), 2)
            self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: "), errors.getvalue())
            self.assertNotIn("\n", errors.getvalue().rstrip("\n"))
            return "о отсутствующем каталоге вывода печатается системный текст после «Ошибка экспорта: »"

        def damaged(column, value):
            """Damage one sweep of the record, read the refusal it causes, and put the row back."""
            with patch_row(self.recording.store, "sweeps", column, value, "id", "sweep-003"):
                return self.library()

        def capped():
            with patch.object(archive_baseline, "MAX_BASELINE_SWEEPS", 5):
                message = self.library()
            self.assertEqual(message, SWEEPS_CAP.format(count=6, most="5"))
            return message.replace("6 свипов с одной сеткой, это больше 5", "N свипов с одной сеткой, это больше 10 000")

        def too_large():
            with patch.object(baseline_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
                export_json(self.archive, session_id="session", baseline_until=UNTIL, increase_db=INCREASE)
            return str(caught.exception)

        def existing():
            message = self.cli(f"Не записываю: {written} уже существует; существующие файлы не заменяются",
                               *options, "--output", str(written))
            self.assertEqual(written.read_text(encoding="utf-8"), "")
            return message.replace(str(written), "…")

        cases = [
            (lambda: self.cli("Нужен --output: файл результата", *options), same),
            (lambda: self.cli(needed + "--session, --increase", "--output", out), same),
            (lambda: self.cli(needed + "--increase", "--session", "session", "--output", out), same),
            (lambda: self.at_(CARRIED, self.archive, str(self.artifact), "--increase", "6", "--output", out), same),
            (lambda: self.cli("С ключом --list другие ключи не задаются", "--list", "--json"), same),
            (lambda: self.cli("Прирост задаётся одним числом в dB", *options[:2], "--increase", "шесть", "--output", out),
             same),
            (lambda: self.cli(INCREASE_TEXT, *options[:2], "--increase", "121", "--output", out), same),
            (lambda: self.cli(NO_OBSERVATION, *named, "--output", out), same),
            (lambda: self.cli(BASELINE_FIRST, *options, "--from", at(11), "--output", out), same),
            (lambda: self.cli(BASELINE_ORDER, *options, "--baseline-from", UNTIL, "--output", out), same),
            (lambda: self.cli("Некорректное время начала эталона: сейчас", *options, "--baseline-from", "сейчас",
                              "--output", out), dotted("сейчас")),
            (lambda: self.cli("Некорректное время конца эталона: потом", *named, "--baseline-until", "потом",
                              "--output", out), dotted("потом")),
            (lambda: self.cli("Конец периода должен быть позже начала", *options, "--from", at(20), "--until", at(12),
                              "--output", out), same),
            (lambda: self.cli("Некорректное время начала периода: сейчас", *options, "--from", "сейчас", "--output", out),
             dotted("сейчас")),
            (system_text, same),
            (lambda: self.at_("Архив не открывается для чтения: unable to open database file", missing, "--list"),
             dotted("unable to open database file")),
            (lambda: self.assertEqual(self.library(empty), NOT_ARCHIVE) or NOT_ARCHIVE, same),
            (lambda: self.assertEqual(self.library(old.path), NO_ORDER) or NO_ORDER, same),
            (lambda: self.cli('Сеанс "missing" не найден в архиве', "--session", "missing", "--increase", "6",
                              "--baseline-until", UNTIL, "--output", out), dotted("missing")),
            (lambda: self.cli(f'В потоке "missing" за период до {UNTIL} нет свипов', *options, "--stream", "missing",
                              "--output", out),
             lambda message: message.replace("missing", "…").replace(f" за период до {UNTIL}", " …")),
            (lambda: self.cli(f'В сеансе "session" за период с {at(60)} по {at(70)} нет свипов', *named,
                              "--baseline-from", at(60), "--baseline-until", at(70), "--output", out),
             lambda message: message.replace(f'"session" за период с {at(60)} по {at(70)}', '"…" …')),
            (no_sweeps, same),
            (lambda: self.assertEqual(self.library(second.path), SEVERAL_STREAMS.format(streams="2 потока"))
             or SEVERAL_STREAMS.format(streams="2 потока"), lambda message: message.replace("2 потока", "N потоков")),
            (capped, same),
            (heavy, same),
            (lambda: self.assertEqual(damaged("levels_json", "[-50,-50]"), DAMAGED_SWEEP.format(sweep='"sweep-003"'))
             or DAMAGED_SWEEP.format(sweep='"sweep-003"'), dotted("sweep-003")),
            (lambda: self.assertEqual(damaged("settings_json", "{}"), 'Настройки свипа "sweep-003" в архиве некорректны')
             or 'Настройки свипа "sweep-003" в архиве некорректны', dotted("sweep-003")),
            (lambda: self.at_("Нужен артефакт отличий от эталона", self.archive, str(wrong), "--output", out), same),
            (lambda: self.at_(DAMAGED, self.archive, str(spoiled), "--output", out), same),
            (lambda: self.at_("Файл превышает 2 100 000 байт", self.archive, str(big), "--output", out), same),
            (lambda: self.at_(OTHER_SOURCE, self.archive, str(foreign), "--output", out), same),
            (lambda: self.at_(SPOILED, self.archive, str(changed), "--output", out), same),
            (too_large, same),
            (existing, same),
        ]
        messages = []
        for number, (refuse, in_document) in enumerate(cases):
            with self.subTest(number=number):
                message = refuse()
                self.assertRegex(message, "[А-Яа-яЁё]")
                self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
                self.assertNotIn("\n", message)
                self.assertIn(in_document(message), document)
                messages.append(message)
        self.assertEqual(len(set(messages)), len(messages))


if __name__ == "__main__":
    unittest.main()
