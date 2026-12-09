"""Conclusion for a period of a session archive: synthetic recordings only, no hardware."""

from __future__ import annotations

import hashlib
import io
import itertools
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from radioinspector import period_export
from radioinspector.archive_reader import (
    DAMAGED_SWEEP, NOT_ARCHIVE, NO_ORDER, SEVERAL_STREAMS, UNSCHEDULED, ArchiveReader, item, row_digest,
)
from radioinspector.contracts import DeviceStream, MonitoringSession, SessionEvent, Sweep, format_time
from radioinspector.intercept_export import FORMAT as INTERCEPT_FORMAT, load_window
from radioinspector.observation_conclusion import LIMITS, build_conclusion, level_limits
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.report_text import percent_text
from radioinspector.period_conclusion import (
    EDGES_TEXT, MAX_LARGEST, MAX_SHOWN_RUNS, METHOD, RUNS_TEXT, SELECTION_TEXT, VARIED_TEXT, build_period,
    period_bounds, render_period,
)
from radioinspector.period_export import FORMAT, export_json, export_text, from_archive, main, render_listings
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.shift_conclusion import build_shift
from radioinspector.sweep_context import calculate_sweep_context
from radioinspector.sweep_intercept import summarize_intercept

BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
GRID = [100_000_000, 100_100_000, 100_200_000]
OTHER_GRID = [433_920_000, 433_930_000, 433_940_000]
THRESHOLD = -80
DURATIONS = [1.0]
FORBIDDEN = ("гарантирован", "устройств нет", "отсутствуют устройства", "безопасн", " p = ", "p=")
EVENTS = itertools.count(1)
ROOT = Path(__file__).resolve().parents[1]
# Twelve sweeps a second apart and half a second long; the seventh starts twenty seconds late: a pause.
SPECS = [((number + (20 if number >= 7 else 0), 0), (number + (20 if number >= 7 else 0), 500)) for number in range(12)]
LEVELS = [[-95.0, -70.0 if number == 3 else -96.0, -97.0] for number in range(12)]


def at(seconds, milliseconds=0):
    return format_time(BASE + timedelta(seconds=seconds, milliseconds=milliseconds))


def sweep(number, start, end, levels, *, grid=GRID, stream="stream", session="session", settings=None, identifier=None):
    """A sweep recorded (start, end) after BASE; its settings carry the per-sweep metadata of a real record."""
    return Sweep.from_dict({
        "id": identifier or f"sweep-{number:03d}", "session_id": session, "stream_id": stream,
        "interval": {"started_at": at(*start), "ended_at": at(*end)},
        "frequencies_hz": grid, "levels": levels, "level_unit": "dBm",
        "settings": settings if settings is not None else {
            "rbw_hz": 10_000, "sequence": number, "measurement_qualification": {"status": "supported"}},
    })


def fixture():
    return [sweep(number, start, end, levels) for number, ((start, end), levels) in enumerate(zip(SPECS, LEVELS))]


def entries(sweeps):
    """Sweeps as the reader yields them, built without an archive: the same fields and a digest per sweep."""
    return [{
        "id": source.id, "session_id": source.session_id, "stream_id": source.stream_id,
        "interval": {"started_at": format_time(source.interval.started_at),
                     "ended_at": format_time(source.interval.ended_at)},
        "frequencies_hz": list(source.frequencies_hz), "levels": list(source.levels), "level_unit": "dBm",
        "settings": dict(source.settings), "sha256": hashlib.sha256(source.id.encode("utf-8")).digest(),
    } for source in sweeps]


def spaced(idle, levels=(-95.0, -96.0, -97.0)):
    """Sweeps half a second long that follow each other after the given idle intervals."""
    sweeps, moment = [], 0
    for gap in (*idle, 0):
        sweeps.append(sweep(len(sweeps), (moment, 0), (moment, 500), list(levels)))
        moment += 0.5 + gap
    return sweeps


def artifact(context):
    """An intercept artifact of a window the core built: it carries durations and their estimates."""
    return json.dumps({"format": INTERCEPT_FORMAT, "format_version": 1, "data": dict(
        context, durations_seconds=DURATIONS, intercept=summarize_intercept(context, DURATIONS))}).encode("utf-8")


def session_of(*streams):
    return MonitoringSession(name="Смена", id="session", streams=tuple(
        DeviceStream(session_id="session", device="tinySA Ultra", role="spectrum_analyzer", level_unit="dBm", id=name)
        for name in streams))


def recorded(store, sweeps):
    """Arrive in one transaction, in the order given."""
    sweeps = list(sweeps)
    if sweeps:
        store.record_sweeps(sweeps, events=[
            SessionEvent(next(EVENTS), "sweep.received", source.interval.started_at, source.session_id,
                         {"sweep_id": source.id}) for source in sweeps])


class Recording:
    """A session archive on disk, written through the store of the core."""

    def __init__(self, root, streams=("stream",)):
        self.path = Path(root) / "archive.sqlite"
        self.store = SQLiteSessionStore(str(self.path))
        self.store.save_session(session_of(*streams))

    def conclusion(self, **options):
        """The conclusion for the whole record of the stream, or for the period the options name."""
        return from_archive(str(self.path), session_id="session", threshold_dbm=THRESHOLD,
                            durations_seconds=DURATIONS, **options)["conclusion"]

    def damage(self, column, value, identifier="sweep-003"):
        with self.store._connection:
            self.store._connection.execute(f"UPDATE sweeps SET {column} = ? WHERE id = ?", (value, identifier))


def dump(path):
    """Every row of every table of the archive, in one order whatever the physical one."""
    connection = sqlite3.connect(path)
    try:
        rows = []
        for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            rows.extend((name, row) for row in connection.execute(f'SELECT * FROM "{name}"'))
        return sorted(rows, key=repr)
    finally:
        connection.close()


class PeriodTests(unittest.TestCase):
    def conclude(self, sweeps, threshold=THRESHOLD, **options):
        return build_period(entries(sweeps), threshold, DURATIONS, **options)

    def codes(self, conclusion):
        return [entry["code"] for entry in conclusion["not_established"]]

    def test_one_run_reports_what_was_registered_and_where_the_record_paused(self):
        sweeps = fixture()
        conclusion = build_period(entries(sweeps), THRESHOLD, DURATIONS, boundary=12)
        self.assertEqual(sorted(conclusion), [
            "between_sweeps", "conditions", "detection_probability", "durations_seconds", "method", "not_established",
            "peak", "registered", "runs", "source"])
        self.assertEqual(conclusion["method"], METHOD)
        self.assertEqual(conclusion["source"], {
            "session_id": "session", "stream_id": "stream", "from": None, "until": None, "boundary": 12,
            "sweeps": 12, "record_sha256": hashlib.sha256(
                b"".join(source["sha256"] for source in entries(sweeps))).hexdigest()})
        self.assertEqual(conclusion["conditions"], {
            "session_id": "session", "stream_id": "stream", "from": None, "until": None,
            "started_at": at(0), "ended_at": at(31, 500), "duration_seconds": 31.5, "before_seconds": None,
            "after_seconds": None, "sweeps": 12, "runs": 1, "boundary": 12})
        run = conclusion["runs"][0]
        self.assertEqual(len(conclusion["runs"]), 1)
        self.assertEqual(sorted(run), [
            "duration_seconds", "ended_at", "first_sweep_id", "last_sweep_id", "max_hz", "min_hz", "peak",
            "period_share", "points", "registered", "settings_variants", "started_at", "sweeps", "timing"])
        self.assertEqual((run["period_share"], "several_runs" in self.codes(conclusion)), (1.0, False))
        self.assertEqual((run["started_at"], run["ended_at"], run["duration_seconds"]), (at(0), at(31, 500), 31.5))
        self.assertEqual((run["first_sweep_id"], run["last_sweep_id"]), ("sweep-000", "sweep-011"))
        self.assertEqual((run["min_hz"], run["max_hz"], run["points"], run["sweeps"]),
                         (100_000_000, 100_200_000, 3, 12))
        # Per-sweep metadata is not a setting: twelve sweeps of one stream are one variant.
        self.assertEqual(run["settings_variants"], 1)
        self.assertEqual(run["registered"], {
            "threshold_dbm": -80.0, "comparison": "strictly_greater", "exceeding_samples": 1, "sample_count": 12,
            "bins_with_exceedance": 1, "bins": 3, "exceedance_counts": [0, 1, 0],
            "top_bins": [{"offset": 1, "frequency_hz": 100_100_000, "exceeding": 1, "samples": 12}]})
        self.assertEqual(run["peak"],
                         {"level": -70.0, "frequency_hz": 100_100_000, "offset": 1, "sweep_id": "sweep-003"})
        # Hand count. The cycles last 1 s ten times and 21 s once, 31 s in all; a sweep lasts 0.5 s and is
        # sampled half a second after its start. Lower: half a second of every cycle reaches its next sample.
        # Sequential: the samples cover 7 s of the first group and 4 s of the second. Upper: a sweep and a half.
        self.assertEqual(run["timing"], {
            "cycle_count": 11,
            "bounds": [{"seconds": 1.0, "at_least": 5.5 / 31, "sequential": 11 / 31, "at_most": 11.5 / 31}],
            "shortest_covering_seconds": 21.5, "blind_median_seconds": 0.5, "blind_max_seconds": 20.5})
        self.assertEqual(conclusion["registered"], {
            "threshold_dbm": -80.0, "comparison": "strictly_greater", "exceeding_samples": 1, "samples": 36,
            "runs_with_exceedance": 1})
        self.assertEqual(conclusion["peak"], dict(run["peak"], run=1))
        # Ten intervals of half a second and the pause of the record, with the sweeps around it.
        between = conclusion["between_sweeps"]
        self.assertEqual(sorted(between), ["count", "largest", "total_seconds"])
        self.assertEqual((between["count"], between["total_seconds"]), (11, 25.5))
        self.assertEqual(between["largest"][0], {
            "after_sweep_id": "sweep-006", "before_sweep_id": "sweep-007", "from": at(6, 500), "until": at(27),
            "seconds": 20.5})
        self.assertEqual([(entry["after_sweep_id"], entry["seconds"]) for entry in between["largest"][1:]],
                         [("sweep-000", 0.5), ("sweep-001", 0.5), ("sweep-002", 0.5), ("sweep-003", 0.5)])
        self.assertEqual((conclusion["detection_probability"], conclusion["durations_seconds"]), (None, DURATIONS))
        self.assertEqual(self.codes(conclusion), ["selection", *(code for code, _ in LIMITS), "identification"])
        self.assertEqual(conclusion["not_established"][0], {"code": "selection", "text": SELECTION_TEXT})
        # The conclusion reads the levels: of a window it does not take the words about the intervals.
        self.assertEqual(conclusion["not_established"][2], level_limits("с одним порогом")[1])
        # The conclusion shares nothing with the sweeps it was built from.
        items = entries(sweeps)
        first = build_period(items, THRESHOLD, DURATIONS, boundary=12)
        items[0]["levels"][1] = 0.0
        items[0]["interval"]["ended_at"] = at(0, 900)
        items[0]["frequencies_hz"][0] = 1
        self.assertEqual(first, conclusion)

    def test_the_same_sweeps_give_the_window_and_the_shift_conclusion(self):
        regular = spaced([0.5] * 5, levels=(-60.0, -90.0, -70.0))
        one = build_conclusion(load_window(artifact(calculate_sweep_context(
            "session", regular[0], [], regular[1:], before=0, after=5))), THRESHOLD)
        run = self.conclude(regular, boundary=6)["runs"][0]
        for key in ("registered", "timing"):
            self.assertEqual(run[key], one[key], key)
        self.assertEqual({key: run[key] for key in ("started_at", "ended_at", "duration_seconds", "min_hz", "max_hz",
                                                    "points")},
                         {key: one["conditions"][key] for key in ("started_at", "ended_at", "duration_seconds", "min_hz",
                                                                  "max_hz", "points")})
        windows = [load_window(artifact(calculate_sweep_context(
            "session", part[0], [], part[1:], before=0, after=2))) for part in (regular[:3], regular[3:])]
        shift = build_shift(windows, [THRESHOLD] * 2, DURATIONS)
        period = self.conclude(regular, boundary=6)
        self.assertEqual((period["registered"]["exceeding_samples"], period["runs"][0]["peak"]),
                         (shift["registered"]["exceeding_samples"], shift["peak"]))
        self.assertEqual(period["runs"][0]["timing"], shift["timing"])
        self.assertEqual(period["runs"][0]["registered"]["exceedance_counts"],
                         shift["registered"]["exceedance_counts"])

    def test_a_change_of_the_grid_splits_the_period_into_runs(self):
        rows = [(-95.0, -96.0, -97.0), (-94.0, -97.0, -98.0), (-60.0, -90.0, -91.0), (-70.0, -75.0, -76.0),
                (-93.0, -99.0, -99.5), (-92.0, -98.0, -98.5)]
        grids = [GRID, GRID, OTHER_GRID, OTHER_GRID, GRID, GRID]
        sweeps = [sweep(number, (number * 2, 0), (number * 2, 500), list(row), grid=grid)
                  for number, (row, grid) in enumerate(zip(rows, grids))]
        conclusion = self.conclude(sweeps, boundary=6)
        self.assertEqual(conclusion["conditions"]["runs"], 3)
        first, second, third = conclusion["runs"]
        self.assertEqual([(run["min_hz"], run["points"], run["sweeps"]) for run in (first, second, third)],
                         [(100_000_000, 3, 2), (433_920_000, 3, 2), (100_000_000, 3, 2)])
        # Each run counts its own sweeps only: a carrier of another grid is not a bin of this one.
        self.assertEqual((first["registered"]["exceedance_counts"], third["registered"]["exceedance_counts"]),
                         ([0, 0, 0], [0, 0, 0]))
        self.assertEqual(second["registered"]["exceedance_counts"], [2, 1, 1])
        self.assertEqual((second["registered"]["exceeding_samples"], second["registered"]["bins_with_exceedance"]), (4, 3))
        self.assertEqual(second["peak"], {"level": -60.0, "frequency_hz": 433_920_000, "offset": 0, "sweep_id": "sweep-002"})
        # A run of two sweeps has one cycle of two seconds.
        self.assertEqual([run["timing"]["cycle_count"] for run in (first, second, third)], [1, 1, 1])
        self.assertEqual([(run["first_sweep_id"], run["last_sweep_id"]) for run in (first, second, third)],
                         [("sweep-000", "sweep-001"), ("sweep-002", "sweep-003"), ("sweep-004", "sweep-005")])
        self.assertEqual(conclusion["registered"], {
            "threshold_dbm": -80.0, "comparison": "strictly_greater", "exceeding_samples": 4, "samples": 18,
            "runs_with_exceedance": 1})
        self.assertEqual(conclusion["peak"], dict(second["peak"], run=2))
        # Each run covers its own part of the period, and its timing is judged inside it only.
        self.assertEqual([run["period_share"] for run in conclusion["runs"]], [2.5 / 10.5] * 3)
        self.assertIn("several_runs", self.codes(conclusion))
        # The intervals are counted across the runs too.
        self.assertEqual(conclusion["between_sweeps"]["count"], 5)
        text = render_period(conclusion)
        self.assertIn(f"Участок 1: с {at(0)} по {at(2, 500)}, 2.5 с (23.81 % времени периода); диапазон "
                      "100 МГц–100.2 МГц, 3 частотных отсчёта, 2 свипа; настройки свипа одинаковы во всех свипах.", text)
        self.assertIn("- " + RUNS_TEXT, text)
        # What the bounds are is explained once, with the first run; every run keeps its own numbers.
        self.assertEqual(text.count("Для непрерывной передачи на одной частоте сетки"), 1)
        # Hand count of a run of two sweeps two seconds apart: half a second of the cycle reaches the next sample.
        self.assertEqual(text.count("- длительность 1 с — не менее чем при 25 %, не более чем при 75 %."), 3)
        self.assertEqual(render_period(self.conclude(spaced([0.5] * 3), boundary=4)).count(
            "Для непрерывной передачи на одной частоте сетки"), 1)
        for number in (1, 2, 3):
            self.assertIn(f"Участок {number}: с ", text)
        self.assertIn("зарегистрировано 4 отсчёта из 18 — в 1 участке из 3;", text)
        self.assertIn("Период не ограничен: входят все свипы потока, записанные в архив. Свипы записаны с " + at(0)
                      + " по " + at(10, 500) + ", 10.5 с: 6 свипов в 3 участках с постоянной сеткой частот;", text)

    def test_the_peak_is_the_first_sweep_of_the_record_among_equals(self):
        rows = [[-96.0, -70.0, -97.0], [-70.0, -70.0, -97.0], [-70.0, -70.0, -70.0]]
        sweeps = [sweep(number, (number, 0), (number, 500), row) for number, row in enumerate(rows)]
        peak = self.conclude(sweeps, threshold=-70.0, boundary=3)["peak"]
        # Strictly above the threshold registers nothing, and the highest level is taken where it first appears.
        self.assertEqual((peak["sweep_id"], peak["offset"], peak["level"], peak["run"]), ("sweep-000", 1, -70.0, 1))
        reached = self.conclude(sweeps, threshold=-71.0, boundary=3)
        self.assertEqual(reached["runs"][0]["registered"]["exceedance_counts"], [2, 3, 1])
        self.assertEqual(reached["runs"][0]["registered"]["top_bins"], [
            {"offset": 1, "frequency_hz": 100_100_000, "exceeding": 3, "samples": 3},
            {"offset": 0, "frequency_hz": 100_000_000, "exceeding": 2, "samples": 3},
            {"offset": 2, "frequency_hz": 100_200_000, "exceeding": 1, "samples": 3}])

    def test_the_five_longest_intervals_come_first_and_ties_keep_the_earlier(self):
        between = self.conclude(spaced([3, 1, 4, 1, 5, 9, 2, 6]), boundary=9)["between_sweeps"]
        self.assertEqual((between["count"], between["total_seconds"]), (8, 31))
        self.assertEqual([(entry["after_sweep_id"], entry["seconds"]) for entry in between["largest"]],
                         [("sweep-005", 9.0), ("sweep-007", 6.0), ("sweep-004", 5.0), ("sweep-002", 4.0), ("sweep-000", 3.0)])
        tied = self.conclude(spaced([2, 2, 2, 1, 2]), boundary=6)["between_sweeps"]
        self.assertEqual([(entry["after_sweep_id"], entry["seconds"]) for entry in tied["largest"]],
                         [("sweep-000", 2.0), ("sweep-001", 2.0), ("sweep-002", 2.0), ("sweep-004", 2.0),
                          ("sweep-003", 1.0)])
        # A long interval that comes after the list is full takes the place of the shortest one.
        late = self.conclude(spaced([0.5] * 6 + [20.5, 0.5]), boundary=9)["between_sweeps"]
        self.assertEqual([(entry["after_sweep_id"], entry["seconds"]) for entry in late["largest"]],
                         [("sweep-006", 20.5), ("sweep-000", 0.5), ("sweep-001", 0.5), ("sweep-002", 0.5),
                          ("sweep-003", 0.5)])
        self.assertEqual((late["count"], late["total_seconds"]), (8, 24.0))
        self.assertEqual(MAX_LARGEST, 5)

    def test_sweeps_that_touch_or_overlap_have_no_interval_between_them(self):
        for sweeps in ([sweep(0, (0, 0), (1, 0), [-95.0] * 3), sweep(1, (1, 0), (2, 0), [-96.0] * 3)],
                       [sweep(0, (0, 0), (2, 0), [-95.0] * 3), sweep(1, (1, 0), (3, 0), [-96.0] * 3)]):
            between = self.conclude(sweeps, boundary=2)["between_sweeps"]
            self.assertEqual((between["count"], between["total_seconds"], between["largest"]), (1, 0.0, []))
        single = self.conclude(sweeps[:1], boundary=1)["between_sweeps"]
        self.assertEqual((single["count"], single["largest"]), (0, []))

    def test_settings_variants_ignore_per_sweep_metadata_and_name_the_varied_runs(self):
        varied = fixture()
        varied[5].settings = {"rbw_hz": 30_000, "sequence": 5, "measurement_qualification": {"status": "supported"}}
        conclusion = self.conclude(varied, boundary=12)
        self.assertEqual(conclusion["runs"][0]["settings_variants"], 2)
        self.assertEqual(self.codes(conclusion)[-1], "different_settings")
        self.assertEqual(conclusion["not_established"][-1]["text"], VARIED_TEXT.format(runs="участка 1 (2 различных набора)"))
        two = [sweep(0, (0, 0), (0, 500), [-95.0] * 3),
               sweep(1, (1, 0), (1, 500), [-96.0] * 3, settings={"rbw_hz": 1}),
               sweep(2, (2, 0), (2, 500), [-90.0] * 3, grid=OTHER_GRID),
               sweep(3, (3, 0), (3, 500), [-90.0] * 3, grid=OTHER_GRID, settings={"rbw_hz": 20_000}),
               sweep(4, (4, 0), (4, 500), [-90.0] * 3, grid=OTHER_GRID, settings={"rbw_hz": 30_000})]
        text = self.conclude(two, boundary=5)["not_established"][-1]["text"]
        self.assertEqual(text, VARIED_TEXT.format(runs="участка 1 (2 различных набора) и участка 2 (3 различных набора)"))
        self.assertIn("- " + text, render_period(self.conclude(two, boundary=5)).split("\n"))
        many = [sweep(number, (number, 0), (number, 500), [-95.0] * 3, grid=GRID if number % 4 < 2 else OTHER_GRID,
                      settings={"rbw_hz": 1_000 * (number + 1)}) for number in range(8)]
        self.assertEqual(self.conclude(many, boundary=8)["not_established"][-1]["text"],
                         VARIED_TEXT.format(runs="4 участков"))
        broken = fixture()
        broken[4].settings = {}
        with self.assertRaisesRegex(ValueError, 'Настройки свипа "sweep-004" в архиве некорректны'):
            self.conclude(broken, boundary=12)

    def test_the_ends_of_the_period_that_the_record_does_not_reach_are_named(self):
        conclusion = self.conclude(fixture(), start=at(-10), until=at(100), boundary=12)
        self.assertEqual((conclusion["conditions"]["from"], conclusion["conditions"]["until"]), (at(-10), at(100)))
        self.assertEqual((conclusion["conditions"]["before_seconds"], conclusion["conditions"]["after_seconds"]),
                         (10.0, 68.5))
        self.assertEqual((conclusion["source"]["from"], conclusion["source"]["until"]), (at(-10), at(100)))
        self.assertEqual(conclusion["not_established"][-1], {
            "code": "period_edges",
            "text": "Период задан шире записи: до первого свипа 10 с и после последнего 68.5 с свипов потока в "
                    "архиве нет, наблюдение в это время не оценивалось."})
        self.assertEqual(conclusion["not_established"][-1]["text"],
                         EDGES_TEXT.format(edges="до первого свипа 10 с и после последнего 68.5 с"))
        # A bound given with an offset comes back in UTC, and a record that starts on the bound has no gap.
        conclusion = self.conclude(fixture(), start="2026-12-07T11:00:00+03:00", boundary=12)
        self.assertEqual((conclusion["conditions"]["from"], conclusion["conditions"]["before_seconds"]), (at(0), 0.0))
        self.assertNotIn("period_edges", self.codes(conclusion))
        # An open start has no gap before the first sweep; the text names the end that is missing only.
        open_start = self.conclude(fixture(), until=at(35), boundary=12)
        self.assertEqual((open_start["conditions"]["before_seconds"], open_start["conditions"]["after_seconds"]),
                         (None, 3.5))
        self.assertEqual(open_start["not_established"][-1]["text"],
                         EDGES_TEXT.format(edges="после последнего 3.5 с"))
        open_end = self.conclude(fixture(), start=at(-2), boundary=12)
        self.assertEqual(open_end["not_established"][-1]["text"], EDGES_TEXT.format(edges="до первого свипа 2 с"))
        self.assertEqual(self.conclude(fixture(), until=at(31.5), boundary=12)["conditions"]["after_seconds"], 0.0)
        self.assertNotIn("period_edges", self.codes(self.conclude(fixture(), until=at(31.5), boundary=12)))
        for start, until in ((at(0), at(0)), (at(5), at(4))):
            with self.assertRaisesRegex(ValueError, "Конец периода должен быть позже начала"):
                period_bounds(start, until)
        with self.assertRaisesRegex(ValueError, "Некорректное время конца периода"):
            period_bounds(None, "завтра")
        self.assertEqual(period_bounds(None, None), (None, None))

    def test_the_order_and_the_owners_of_the_sweeps_are_checked(self):
        sweeps = fixture()[:3]
        items = entries(sweeps)
        mixed = [items[0], dict(items[1], stream_id="other")]
        for bad, message in ((items[::-1], "Свипы периода должны идти в порядке времени начала"),
                             (mixed, "Свипы периода принадлежат разным сеансам или потокам"),
                             ([], "За период нет свипов: заключение не строится")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                build_period(bad, THRESHOLD, DURATIONS, boundary=3)
        for threshold, durations, boundary, message in (
                (None, DURATIONS, 3, "Для заключения за период нужен порог dBm"),
                ("-80", DURATIONS, 3, "Порог должен быть конечным числом dBm"),
                (THRESHOLD, [], 3, "Из длительностей не вышел список для расчёта: задайте длительности ключом --durations"),
                (THRESHOLD, DURATIONS, -1, "Граница поступления должна быть целым неотрицательным числом"),
                (THRESHOLD, DURATIONS, True, "Граница поступления должна быть целым неотрицательным числом"),
                (THRESHOLD, DURATIONS, None, "Граница поступления должна быть целым неотрицательным числом")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                build_period(items, threshold, durations, boundary=boundary)

    def test_text_follows_the_conclusion_and_promises_nothing(self):
        conclusion = self.conclude(fixture(), boundary=12)
        text = render_period(conclusion)
        lines = text.split("\n")
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(lines[:6], [
            "Заключение за период по архиву сеанса", "",
            "Описывает условия наблюдения за период и то, что в нём зарегистрировано, по свипам, которые поток "
            "записал в архив. Это не заключение об отсутствии устройств.", "",
            "Условия. Сеанс \"session\", поток \"stream\". Период не ограничен: входят все свипы потока, записанные в "
            "архив. Свипы записаны с " + at(0) + " по " + at(31, 500) + ", 31.5 с: 12 свипов в 1 участке с постоянной "
            "сеткой частот; учтены свипы, поступившие в архив с порядковым номером не больше 12. Уровни в dBm. "
            "Каждая частота сетки измерена по одному разу за свип.", ""])
        for line in (
                "Участок 1: с " + at(0) + " по " + at(31, 500) + ", 31.5 с; диапазон 100 МГц–100.2 МГц, "
                "3 частотных отсчёта, 12 свипов; настройки свипа одинаковы во всех свипах.",
                "По порогу -80 dBm (строго выше) зарегистрирован 1 отсчёт из 36 (12 свипов × 3 частотных "
                "отсчёта) — в частотном отсчёте из 3: 100.1 МГц — 1 из 12. Наибольший уровень на участке: "
                "-70 dBm на частоте 100.1 МГц, свип \"sweep-003\".",
                "Границы по времени.",
                "- длительность 1 с — не менее чем при 17.74 %, не более чем при 37.1 %.",
                "Передача длительностью не менее 21.5 с совпадает с отсчётом при любом моменте начала; передача "
                "короче могла пройти между отсчётами.",
                "Слепое время циклов (возврат без времени свипа): медиана 0.5 с, наибольшее 20.5 с.",
                "Зарегистрированное за период. По порогу -80 dBm (строго выше) зарегистрирован 1 отсчёт из 36 — "
                "в 1 участке из 1; частоты и числа — в участках выше. Наибольший уровень за период: -70 dBm на "
                "частоте 100.1 МГц, свип \"sweep-003\", участок 1.",
                "Промежутки между свипами. Всего 25.5 с за 11 переходов между свипами. Наибольшие (5): с "
                + at(6, 500) + " по " + at(27) + " (20.5 с) между свипами \"sweep-006\" и \"sweep-007\"; с "
                + at(0, 500) + " по " + at(1) + " (0.5 с) между свипами \"sweep-000\" и \"sweep-001\"; с "
                + at(1, 500) + " по " + at(2) + " (0.5 с) между свипами \"sweep-001\" и \"sweep-002\"; с "
                + at(2, 500) + " по " + at(3) + " (0.5 с) между свипами \"sweep-002\" и \"sweep-003\"; с "
                + at(3, 500) + " по " + at(4) + " (0.5 с) между свипами \"sweep-003\" и \"sweep-004\"."):
            self.assertIn(line, lines)
        tail = ["Что этим не доказано.", *(f"- {entry['text']}" for entry in conclusion["not_established"]), ""]
        self.assertEqual(lines[-len(tail):], tail)
        for phrase in FORBIDDEN:
            self.assertNotIn(phrase, text)

    def test_text_of_a_quiet_period_of_one_sweep_and_of_many_runs(self):
        quiet = render_period(self.conclude(spaced([0.5] * 3), boundary=4))
        self.assertIn("По порогу -80 dBm (строго выше) превышений не зарегистрировано: все 12 отсчётов (4 свипа × "
                      "3 частотных отсчёта) не выше порога. Это не означает отсутствия устройств. Наибольший уровень "
                      "на участке: -95 dBm на частоте 100 МГц, свип \"sweep-000\".", quiet.split("\n"))
        self.assertIn("Зарегистрированное за период. По порогу -80 dBm (строго выше) превышений не зарегистрировано: "
                      "все 12 отсчётов не выше порога. Это не означает отсутствия устройств. Наибольший уровень за "
                      "период: -95 dBm на частоте 100 МГц, свип \"sweep-000\", участок 1.", quiet.split("\n"))
        self.assertIn("Промежутки между свипами. Всего 1.5 с за 3 перехода между свипами. Наибольшие (3): ", quiet)
        # One sweep has no cycle and no interval; the text says so and names the period it was asked for.
        single = render_period(self.conclude(fixture()[:1], start=at(-5), until=at(5), boundary=1))
        for line in ("Период задан с " + at(-5) + " по " + at(5) + ". Свипы записаны с " + at(0) + " по " + at(0, 500)
                     + ", 0.5 с: 1 свип в 1 участке с постоянной сеткой частот; учтены свипы, поступившие в архив с "
                     "порядковым номером не больше 1. Уровни в dBm. Каждая частота сетки измерена по одному разу за свип.",
                     "В участке один свип, циклов обзора нет: границы по времени не оцениваются.",
                     "Промежутки между свипами. В периоде один свип: промежутков между свипами нет.",
                     "- " + EDGES_TEXT.format(edges="до первого свипа 5 с и после последнего 4.5 с")):
            self.assertIn(line, single)
        self.assertIn("Период задан с " + at(-5) + ", конец не ограничен.",
                      render_period(self.conclude(fixture()[:1], start=at(-5), boundary=1)).split("\n")[4])
        self.assertIn("Период задан до " + at(15) + ", начало не ограничено. Свипы записаны с " + at(0) + " по "
                      + at(6, 500) + ", 6.5 с: 7 свипов в 1 участке",
                      render_period(self.conclude(fixture()[:7], until=at(15), boundary=12)).split("\n")[4])
        # More runs than the text describes are counted.
        alternating = [sweep(number, (number * 2, 0), (number * 2, 500), [-95.0] * 3,
                             grid=GRID if number % 2 else OTHER_GRID) for number in range(MAX_SHOWN_RUNS + 2)]
        many = render_period(self.conclude(alternating, boundary=len(alternating))).split("\n")
        # The tenth run is the tenth sweep: the odd sweeps keep the first grid and take 1/45 of the period.
        self.assertIn(f"Участок {MAX_SHOWN_RUNS}: с " + at(18) + " по " + at(18, 500) + ", 0.5 с ("
                      + percent_text(0.5 / 22.5) + " времени периода); диапазон 100 МГц–100.2 МГц, "
                      "3 частотных отсчёта, 1 свип; настройки свипа одинаковы во всех свипах.", many)
        self.assertIn("Ещё 2 участка не показаны; их данные — в артефакте заключения (--json).", many)
        self.assertFalse(any(line.startswith(f"Участок {MAX_SHOWN_RUNS + 1}:") for line in many))
        self.assertIn("12 свипов в 12 участках с постоянной сеткой частот", many[4])


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def recording(self, sweeps=None, streams=("stream",)):
        """An archive with the twelve sweeps of the pause, or with the sweeps given, arrived back to front."""
        recording = Recording(self.root, streams)
        self.addCleanup(recording.store.close)
        recorded(recording.store, list(reversed(fixture() if sweeps is None else sweeps)))
        return recording

    def test_the_archive_is_read_only_and_its_schema_is_left_alone(self):
        recording = self.recording()
        with recording.store._connection:
            recording.store._connection.execute("PRAGMA user_version = 3")
        recording.store.close()
        dump_before = dump(recording.path)
        self.assertEqual(recording.conclusion()["source"]["sweeps"], 12)
        self.assertEqual(dump(recording.path), dump_before)
        # The context manager of a connection ends its transaction; the connection itself is closed by the cleanup.
        connection = sqlite3.connect(recording.path)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
        # A store opened afterwards finds the archive in order and migrates nothing to read it.
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         [])

    def test_the_order_of_arrival_is_not_the_order_of_the_record(self):
        # Recorded back to front: the conclusion still reads the record from its first sweep.
        recording = self.recording()
        conclusion = recording.conclusion()
        self.assertEqual((conclusion["runs"][0]["first_sweep_id"], conclusion["runs"][0]["last_sweep_id"]),
                         ("sweep-000", "sweep-011"))
        self.assertEqual(conclusion["between_sweeps"]["largest"][0]["after_sweep_id"], "sweep-006")
        self.assertEqual(conclusion["source"]["boundary"], 12)
        self.assertEqual(recording.conclusion(stream_id="stream"), conclusion)
        # Sweeps that start together are told apart by their ID, in the UTF-8 order of the core, whatever
        # the encoding of the archive.
        identities = ["\U00010000", "\ue000", "z", "é", "e\u0301", "😀"]
        path = str(self.root / "utf16.sqlite")
        seed = sqlite3.connect(path)
        seed.execute("PRAGMA encoding = 'UTF-16'")
        seed.execute("CREATE TABLE fixture (id INTEGER)")
        seed.commit()
        seed.close()
        store = SQLiteSessionStore(path)
        self.addCleanup(store.close)
        store.save_session(session_of("stream"))
        recorded(store, [sweep(number, (0, 0), (0, 500), [-95.0] * 3, identifier=identity)
                         for number, identity in enumerate(identities)])
        with ArchiveReader(path) as reader:
            sources = list(reader.period("session", boundary=reader.boundary("session")))
        self.assertEqual([source["id"] for source in sources],
                         sorted(identities, key=lambda value: value.encode("utf-8")))
        self.assertIn("UTF-16", store._connection.execute("PRAGMA encoding").fetchone()[0])
        self.assertEqual([source["sha256"] for source in sources], [
            row_digest(row) for row in sorted(store._connection.execute("SELECT * FROM sweeps").fetchall(),
                                              key=lambda row: row["id"].encode("utf-8"))])

    def test_a_running_session_is_read_and_a_late_sweep_stays_outside_the_recorded_boundary(self):
        recording = self.recording()
        first = recording.conclusion()
        artifact = export_json(str(recording.path), session_id="session", threshold_dbm=THRESHOLD,
                               durations_seconds=DURATIONS)
        recorded(recording.store, [sweep(90, (5, 500), (5, 900), [-99.0] * 3, identifier="sweep-late")])
        # The archive grew while the store stayed open; the artifact is checked against the sweeps it was built from.
        self.assertEqual(from_archive(str(recording.path), artifact)["conclusion"], first)
        self.assertEqual(export_text(str(recording.path), artifact), render_period(first)
                         + f"Источник: архив сеанса, 12 свипов, SHA-256 записи: {first['source']['record_sha256']}.\n")
        second = recording.conclusion()
        self.assertEqual((second["source"]["sweeps"], second["source"]["boundary"]), (13, 13))
        self.assertNotEqual(second["source"]["record_sha256"], first["source"]["record_sha256"])
        # The late sweep takes its place in the record, between the sweeps it started among.
        late = [*fixture()[:6], sweep(90, (5, 500), (5, 900), [-99.0] * 3, identifier="sweep-late"), *fixture()[6:]]
        expected = build_period(entries(late), THRESHOLD, DURATIONS, boundary=13)
        self.assertEqual({key: value for key, value in second.items() if key != "source"},
                         {key: value for key, value in expected.items() if key != "source"})
        self.assertEqual([(entry["after_sweep_id"], entry["seconds"]) for entry in second["between_sweeps"]["largest"]],
                         [("sweep-006", 20.5), ("sweep-000", 0.5), ("sweep-001", 0.5), ("sweep-002", 0.5),
                          ("sweep-003", 0.5)])
        # A changed row under the recorded boundary makes the archive another source.
        later = export_json(str(recording.path), session_id="session", threshold_dbm=THRESHOLD, durations_seconds=DURATIONS)
        recording.damage("levels_json", "[-70,-70,-70]")
        for old in (artifact, later):
            with self.assertRaisesRegex(ValueError, period_export.OTHER_SOURCE):
                from_archive(str(recording.path), old)

    def test_the_period_selects_sweeps_by_their_start_and_the_stream_by_name_or_as_the_only_one(self):
        recording = self.recording(
            [*fixture(), sweep(50, (2, 0), (2, 900), [-60.0, -90.0, -90.0], grid=OTHER_GRID, stream="other")],
            streams=("stream", "other"))
        other = recording.conclusion(stream_id="other")
        self.assertEqual((other["source"]["sweeps"], other["runs"][0]["min_hz"]), (1, 433_920_000))
        with self.assertRaisesRegex(ValueError, re.escape(SEVERAL_STREAMS.format(streams="2 потока"))):
            recording.conclusion()
        with self.assertRaisesRegex(ValueError, re.escape(SEVERAL_STREAMS.format(streams="2 потока"))):
            recording.conclusion(start=at(2), until=at(3))
        # Before and after the other stream wrote, one stream only is in the period: it is taken without a name.
        self.assertEqual(recording.conclusion(start=at(3))["source"]["stream_id"], "stream")
        self.assertEqual(recording.conclusion(until=at(1))["source"]["stream_id"], "stream")
        with self.assertRaisesRegex(ValueError, re.escape(f'В потоке "other" за период с {at(3)} нет свипов')):
            recording.conclusion(stream_id="other", start=at(3))
        with self.assertRaisesRegex(ValueError, re.escape(f'В потоке "other" за период до {at(1)} нет свипов')):
            recording.conclusion(stream_id="other", until=at(1))
        # A sweep belongs to the period by its start: the start bound includes, the end bound does not.
        narrow = recording.conclusion(start=at(3), until=at(4))
        self.assertEqual((narrow["source"]["sweeps"], narrow["runs"][0]["first_sweep_id"]), (1, "sweep-003"))
        self.assertEqual(recording.conclusion(stream_id="stream", start=at(0), until=at(31, 500))["source"]["sweeps"], 12)
        self.assertEqual(recording.conclusion(stream_id="stream", start=at(0), until=at(31))["source"]["sweeps"], 11)
        with self.assertRaisesRegex(ValueError, re.escape(f'В сеансе "session" за период с {at(50)} по {at(60)} нет свипов')):
            recording.conclusion(start=at(50), until=at(60))
        with self.assertRaisesRegex(ValueError, re.escape(f'В сеансе "session" за период с {at(50)} нет свипов')):
            recording.conclusion(start=at(50))
        # The offset of a bound is honoured.
        self.assertEqual(recording.conclusion(start="2026-12-07T11:00:03+03:00", until="2026-12-07T11:00:04+03:00")
                         ["source"]["sweeps"], 1)

    def test_more_sweeps_than_one_conclusion_holds_are_refused(self):
        recording = self.recording()
        with patch("radioinspector.archive_reader.MAX_PERIOD_SWEEPS", 5), self.assertRaisesRegex(
                ValueError, "За период записано 12 свипов, это больше 5; разделите период ключами --from и --until"):
            recording.conclusion()
        self.assertEqual(recording.conclusion(until=at(3))["source"]["sweeps"], 3)
        # More than one page of sweeps is read in chunks.
        many = [sweep(number, (number, 0), (number, 500), [-95.0] * 3) for number in range(1_100)]
        long = Recording(self.root / "long")
        self.addCleanup(long.store.close)
        recorded(long.store, many)
        self.assertEqual(long.conclusion()["conditions"], {
            "session_id": "session", "stream_id": "stream", "from": None, "until": None, "started_at": at(0),
            "ended_at": at(1_099, 500), "duration_seconds": 1_099.5, "before_seconds": None, "after_seconds": None,
            "sweeps": 1_100, "runs": 1, "boundary": 1_100})

    def test_archives_that_cannot_be_read_are_refused_in_russian(self):
        recording = self.recording()
        with self.assertRaisesRegex(ValueError, re.escape('Сеанс "missing" не найден в архиве')):
            from_archive(str(recording.path), session_id="missing", threshold_dbm=THRESHOLD, durations_seconds=DURATIONS)
        with recording.store._connection:
            recording.store._connection.execute("DELETE FROM sweep_ingestion WHERE sweep_id = 'sweep-003'")
        with self.assertRaisesRegex(ValueError, UNSCHEDULED):
            recording.conclusion()
        recording.store.close()
        (self.root / "text.txt").write_text("не архив", encoding="utf-8")
        for name in ("text.txt", "missing.sqlite"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "^Архив не открывается для чтения: "):
                with ArchiveReader(self.root / name):
                    pass
        (self.root / "empty.sqlite").write_bytes(b"")
        sqlite3.connect(self.root / "plain.sqlite").close()
        for name in ("empty.sqlite", "plain.sqlite"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, NOT_ARCHIVE):
                with ArchiveReader(self.root / name):
                    pass
        # An archive of a schema without the order of arrival asks to be opened by the program once.
        old = Recording(self.root / "old")
        self.addCleanup(old.store.close)
        with old.store._connection:
            old.store._connection.execute("DROP TABLE sweep_ingestion")
        with self.assertRaisesRegex(ValueError, NO_ORDER):
            old.conclusion()

    def test_damaged_sweeps_are_refused_by_name_and_leave_the_archive_alone(self):
        recording = self.recording()
        for column, value in (("levels_json", '["-50",-50,-50]'), ("levels_json", "[true,-50,-50]"),
                              ("levels_json", "[NaN,-50,-50]"), ("levels_json", "[-50,-50]"),
                              ("levels_json", '{"1":1,"2":2,"3":3}'), ("level_unit", " dBm "), ("settings_json", "[]"),
                              ("frequencies_json", "[true, 200, 300]"), ("frequencies_json", "[300, 200, 100]"),
                              ("frequencies_json", "[100.0, 200, 300]"),
                              ("frequencies_json", "[100, 200, 9007199254740992]"),
                              ("started_at", "no-time"), ("ended_at", "2026-12-07T07:00:00Z")):
            kept = recording.store._connection.execute(
                f"SELECT {column} FROM sweeps WHERE id = 'sweep-003'").fetchone()[0]
            with self.subTest(column=column, value=value):
                recording.damage(column, value)
                with self.assertRaisesRegex(ValueError, re.escape(DAMAGED_SWEEP.format(sweep='"sweep-003"'))) as caught:
                    recording.conclusion()
                self.assertLessEqual(len(str(caught.exception)), MAX_MESSAGE_CHARS)
                recording.damage(column, kept)
            self.assertEqual(recording.conclusion()["source"]["sweeps"], 12)

    def test_the_item_is_the_row_with_its_digest_and_its_times_in_utc(self):
        recording = self.recording(fixture()[:3])
        with recording.store._connection:
            recording.store._connection.execute(
                "UPDATE sweeps SET started_at = ? WHERE id = 'sweep-000'", ("2026-12-07T11:00:00+03:00",))
        with ArchiveReader(recording.path) as reader:
            rows = {row["id"]: row for row in reader.connection.execute("SELECT * FROM sweeps")}
            sources = list(reader.period("session", boundary=reader.boundary("session")))
        self.assertEqual([source["id"] for source in sources], ["sweep-000", "sweep-001", "sweep-002"])
        self.assertEqual(sources[0]["interval"], {"started_at": at(0), "ended_at": at(0, 500)})
        for source in sources:
            digest = hashlib.sha256()
            for name in ("id", "session_id", "stream_id", "started_at", "ended_at", "frequencies_json", "levels_json",
                         "level_unit", "settings_json"):
                text = rows[source["id"]][name].encode("utf-8")
                digest.update(f"{len(text)}:".encode("ascii") + text)
            self.assertEqual(source["sha256"], digest.digest())
            self.assertEqual(item(rows[source["id"]]), source)
            self.assertEqual(source["settings"]["sequence"], int(source["id"][-3:]))
        self.assertEqual(sorted(sources[0]), [
            "frequencies_hz", "id", "interval", "level_unit", "levels", "session_id", "settings", "sha256", "stream_id"])
        conclusion = recording.conclusion()
        self.assertEqual(conclusion["source"]["record_sha256"],
                         hashlib.sha256(b"".join(source["sha256"] for source in sources)).hexdigest())
        self.assertEqual(conclusion["conditions"]["started_at"], at(0))


def run(argv):
    """The command with its arguments as given, its output and its error text."""
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        return main(argv), out.getvalue(), err.getvalue()


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        recording = Recording(self.root)
        self.addCleanup(recording.store.close)
        recorded(recording.store, reversed(fixture()))
        self.archive = str(recording.path)
        self.options = {"session_id": "session", "threshold_dbm": THRESHOLD, "durations_seconds": DURATIONS}
        self.text = export_text(self.archive, **self.options)
        self.artifact = export_json(self.archive, **self.options)
        self.required = ("--session", "session", "--threshold", "-80", "--durations", "1")

    def call(self, *arguments):
        return run([str(self.archive), *arguments])

    def test_text_by_default_json_with_the_option_and_the_artifact_reads_back(self):
        target = self.root / "period.txt"
        code, _, error = self.call(*self.required, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), self.text.encode("utf-8"))
        self.assertTrue(self.text.endswith("Источник: архив сеанса, 12 свипов, SHA-256 записи: "
                                           + json.loads(self.artifact)["data"]["source"]["record_sha256"] + ".\n"))
        artifact = self.root / "period.json"
        code, _, error = self.call(*self.required, "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), self.artifact)
        payload = json.loads(self.artifact)
        self.assertEqual((payload["format"], payload["format_version"]), (FORMAT, 1))
        self.assertEqual(sorted(payload["data"]), ["conclusion", "durations_seconds", "source", "threshold_dbm"])
        self.assertEqual(payload["data"]["conclusion"], json.loads(json.dumps(
            from_archive(self.archive, **self.options)["conclusion"])))
        check = self.root / "check.txt"
        code, _, error = self.call(str(artifact), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), target.read_bytes())
        again = self.root / "again.json"
        code, _, error = self.call(str(artifact), "--output", str(again), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), self.artifact)
        self.assertEqual(sorted(name.name for name in self.root.iterdir()
                                if not name.name.startswith("archive.sqlite")),
                         ["again.json", "check.txt", "period.json", "period.txt"])

    def test_the_artifact_is_checked_against_the_archive(self):
        target = self.root / "out.txt"
        spoiled = self.root / "spoiled.json"
        for change, message in (
                (lambda data: data["conclusion"]["registered"].__setitem__("exceeding_samples", 5),
                 "Записанное заключение не совпадает с пересчитанным"),
                (lambda data: data["conclusion"]["not_established"].pop(), "Записанное заключение не совпадает с пересчитанным"),
                (lambda data: data["source"].__setitem__("record_sha256", "0" * 64), period_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("sweeps", 11), period_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", 10), period_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", -1), period_export.DAMAGED),
                (lambda data: data["source"].__setitem__("boundary", True), period_export.DAMAGED),
                (lambda data: data["source"].__setitem__("stream_id", ""), period_export.DAMAGED),
                (lambda data: data["source"].__setitem__("from", 5), period_export.DAMAGED),
                (lambda data: data["source"].__setitem__("record_sha256", "zz"), period_export.DAMAGED),
                (lambda data: data["source"].__setitem__("extra", 1), period_export.DAMAGED),
                (lambda data: data["source"].pop("until"), period_export.DAMAGED),
                (lambda data: data.__setitem__("threshold_dbm", None), period_export.DAMAGED),
                (lambda data: data.__setitem__("threshold_dbm", "80"), period_export.DAMAGED),
                (lambda data: data.__setitem__("durations_seconds", "1"), period_export.DAMAGED),
                (lambda data: data.__setitem__("durations_seconds", [1, 1]), period_export.DAMAGED),
                (lambda data: data.__setitem__("durations_seconds", []), period_export.DAMAGED),
                (lambda data: data.__setitem__("extra", 1), period_export.DAMAGED),
                (lambda data: data.__setitem__("format_version", 2), period_export.DAMAGED),
                (lambda data: data["conclusion"]["runs"][0].__setitem__("sweeps", 11),
                 "Записанное заключение не совпадает с пересчитанным")):
            with self.subTest(message=message):
                value = json.loads(self.artifact)
                change(value["data"])
                spoiled.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
                code, _, error = self.call(str(spoiled), "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        value = json.loads(self.artifact)
        value["format"] = "openradioinspector-shift-conclusion"
        spoiled.write_text(json.dumps(value), encoding="utf-8")
        code, _, error = self.call(str(spoiled), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Нужен артефакт заключения за период\n"))
        for raw, message in ((b"[]", period_export.DAMAGED), (b"{}", period_export.DAMAGED),
                             (b'{"format": 1, "format_version": 1, "data": {}}', "Нужен артефакт заключения за период"),
                             (b'{"format": "x", "format_version": 1, "data": {}, "extra": 1}', period_export.DAMAGED),
                             (b'{"format": "x", "format_version": 1, "data": {}, "format": "y"}', "Повторяющееся поле JSON"),
                             (b"\xff", "Артефакт должен быть корректным UTF-8"),
                             (b'{"format": NaN}', "Неконечное число JSON"),
                             (b"[", "Артефакт должен быть корректным JSON")):
            with self.subTest(raw=raw):
                spoiled.write_bytes(raw)
                code, _, error = self.call(str(spoiled), "--output", str(target))
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith(f"Ошибка экспорта: {message}"), error)
                self.assertLessEqual(len(error), MAX_MESSAGE_CHARS + 20)
                self.assertFalse(target.exists())

    def test_options_next_to_an_artifact_and_an_oversized_one_are_refused(self):
        target = self.root / "out.txt"
        artifact = self.root / "period.json"
        artifact.write_bytes(self.artifact)
        for option in (("--session", "session"), ("--stream", "stream"), ("--from", at(0)), ("--until", at(1)),
                       ("--threshold", "-80"), ("--durations", "1")):
            with self.subTest(option=option):
                code, _, error = self.call(str(artifact), *option, "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {period_export.CARRIED}\n"))
                self.assertFalse(target.exists())
        oversized = self.root / "big.json"
        oversized.write_bytes(b" " * (2_100_000 + 1))
        code, _, error = self.call(str(oversized), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Файл превышает 2 100 000 байт\n"))
        with patch.object(period_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaisesRegex(
                ValueError, "JSON превышает 2 100 000 байт; сохраните текст или уменьшите период"):
            export_json(self.archive, **self.options)

    def test_refusals_of_the_command(self):
        target = self.root / "out.txt"
        for option, message in (
                (("--session", "session"), "Нужен --output: файл результата"),
                (("--session", "session", "--output", str(target)), "Для заключения за период нужны --threshold, --durations"),
                (("--output", str(target)), "Для заключения за период нужны --session, --threshold, --durations"),
                (("--session", "session", "--threshold", "abc", "--durations", "1", "--output", str(target)),
                 "Порог задаётся одним числом в dBm"),
                (("--session", "session", "--threshold", "-80", "--durations", "1;2", "--output", str(target)),
                 "Длительности задаются числами в секундах через запятую"),
                (("--session", "session", "--threshold", "-80", "--durations", "1,1", "--output", str(target)),
                 "Из длительностей не вышел список для расчёта: задайте длительности ключом --durations"),
                ((*self.required, "--from", "2026-12-07T09:00:00Z", "--until", "2026-12-07T08:00:00Z",
                  "--output", str(target)), "Конец периода должен быть позже начала"),
                ((*self.required, "--from", "сейчас", "--output", str(target)), "Некорректное время начала периода: сейчас"),
                # A long value is not echoed to the terminal.
                ((*self.required, "--from", "с" * 300, "--output", str(target)),
                 "Некорректное время начала периода: значение не показано, оно длиннее 200 символов"),
                ((*self.required, "--session", "missing", "--output", str(target)), 'Сеанс "missing" не найден в архиве'),
                ((*self.required, "--stream", "missing", "--output", str(target)), 'В потоке "missing" нет свипов')):
            with self.subTest(option=option):
                code, _, error = self.call(*option)
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        code, _, error = self.call(*self.required, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        code, _, error = self.call(*self.required, "--output", str(target))
        self.assertEqual((code, error), (2, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие "
                                            "файлы не заменяются\n"))
        self.assertEqual(sorted(name.name for name in self.root.iterdir()
                                if not name.name.startswith("archive.sqlite")), ["out.txt"])

    def test_list_names_the_sessions_and_streams_of_the_archive(self):
        code, out, error = self.call("--list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(out, 'Сеанс "session": 1 поток, 12 свипов\n  поток "stream": 12 свипов\n')
        self.assertEqual(render_listings([]), "В архиве нет записанных свипов\n")
        self.assertEqual(render_listings([("a", "z", 1), ("b", "y", 3), ("b", "x", 5)]),
                         'Сеанс "a": 1 поток, 1 свип\n  поток "z": 1 свип\n'
                         'Сеанс "b": 2 потока, 8 свипов\n  поток "y": 3 свипа\n  поток "x": 5 свипов\n')
        for option in (("--session", "session"), ("--json",), ("--output", str(self.root / "x.txt"))):
            with self.subTest(option=option):
                code, out, error = self.call("--list", *option)
                self.assertEqual((code, out, error),
                                 (2, "", "Ошибка экспорта: С ключом --list другие ключи не задаются\n"))
        # The file is the artifact for the argparse of Python 3.12 and newer; the argparse of 3.11 leaves it
        # unrecognized itself: the same exit code, the usage line of the system instead of the Russian refusal.
        artifact = self.root / "x.json"
        with patch("sys.stdout", io.StringIO()) as out, patch("sys.stderr", io.StringIO()) as err:
            try:
                code = main([str(self.archive), "--list", str(artifact)])
            except SystemExit as exc:
                code = exc.code
        error = err.getvalue()
        self.assertEqual((code, out.getvalue()), (2, ""))
        # The usage line wraps and names the program it was started by; its tail is what tells the two cases apart.
        self.assertTrue(error == "Ошибка экспорта: С ключом --list другие ключи не задаются\n" or (
            error.startswith("usage: ") and error.endswith(f": error: unrecognized arguments: {artifact}\n")), error)
        code, out, error = run([str(self.root / "nowhere.txt"), "--list"])
        self.assertEqual((code, out, error),
                         (2, "", "Ошибка экспорта: Архив не открывается для чтения: unable to open database file\n"))
        quiet = Recording(self.root / "quiet")
        self.addCleanup(quiet.store.close)
        code, out, error = run([str(quiet.path), "--list"])
        self.assertEqual((code, out, error), (0, "В архиве нет записанных свипов\n", ""))

    def test_the_module_runs_as_a_command(self):
        done = subprocess.run([sys.executable, "-m", "radioinspector.period_export", "--help"], capture_output=True,
                              text=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("--from TIME", done.stdout)
        for name in ("--list", "--session ID", "--stream ID", "--until TIME", "--threshold DBM", "--durations DURATIONS",
                     "--output OUTPUT", "--json"):
            self.assertIn(name, done.stdout)
        self.assertIn("Составить заключение за период по архиву сеанса", done.stdout)


class RefusalTexts(unittest.TestCase):
    """Every refusal of the command: one Russian line of at most 200 characters, and the document names it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.recording = Recording(self.root)
        self.addCleanup(self.recording.store.close)
        recorded(self.recording.store, reversed(fixture()))
        self.archive = str(self.recording.path)
        self.base = {"session_id": "session", "threshold_dbm": THRESHOLD, "durations_seconds": DURATIONS}
        self.options = ("--session", "session", "--threshold", "-80", "--durations", "1")
        self.artifact = self.root / "period.json"
        self.artifact.write_bytes(export_json(self.archive, **self.base))
        self.target = self.root / "out.txt"

    def at(self, expected, archive, *arguments):
        """The command refuses this archive with exactly ``expected`` and nothing else on the screen."""
        with patch("sys.stderr", io.StringIO()) as errors:
            self.assertEqual(main([str(archive), *arguments]), 2, arguments)
        self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {expected}\n", arguments)
        return expected

    def cli(self, expected, *arguments):
        return self.at(expected, self.archive, *arguments)

    def library(self, path=None, **changes):
        """The refusal of the library for this archive, as one line."""
        with self.assertRaises(ValueError) as caught:
            from_archive(str(path or self.archive), **dict(self.base, **changes))
        return str(caught.exception)

    def test_every_refusal_is_one_russian_line_and_the_document_names_it(self):
        document = " ".join((ROOT / "docs" / "period-conclusion.md").read_text(encoding="utf-8").split())

        def same(message):
            return message

        def dotted(name):
            """The document keeps the name of the sweep or of the system text, not the value."""
            return lambda message: message.replace(name, "…")

        empty = self.root / "empty.sqlite"
        empty.write_bytes(b"")
        big = self.root / "big.json"
        big.write_bytes(b" " * (2_100_000 + 1))
        written = self.root / "written.txt"
        written.write_text("", encoding="utf-8")
        artifacts = {"wrong": self.root / "wrong.json", "changed": self.root / "changed.json",
                     "foreign": self.root / "foreign.json"}
        # An envelope of another format, and a file that is no envelope at all.
        artifacts["wrong"].write_text(json.dumps({"format": "other", "format_version": 1, "data": {}}), encoding="utf-8")
        artifacts["spoiled"] = self.root / "spoiled.json"
        artifacts["spoiled"].write_text("[]", encoding="utf-8")
        for name, change in (("changed", lambda data: data["conclusion"]["conditions"].__setitem__("sweeps", 11)),
                             ("foreign", lambda data: data["source"].__setitem__("record_sha256", "0" * 64))):
            value = json.loads(self.artifact.read_bytes())
            change(value["data"])
            artifacts[name].write_text(json.dumps(value), encoding="utf-8")
        # Two streams in one period; an archive without the ordinal of one sweep; and an older schema.
        second = Recording(self.root / "second", streams=("stream", "other"))
        self.addCleanup(second.store.close)
        recorded(second.store, [*fixture(), sweep(50, (2, 0), (2, 900), [-90.0] * 3, stream="other")])
        third = Recording(self.root / "third")
        self.addCleanup(third.store.close)
        recorded(third.store, reversed(fixture()))
        with third.store._connection:
            third.store._connection.execute("DELETE FROM sweep_ingestion WHERE sweep_id = 'sweep-003'")
        old = Recording(self.root / "old")
        self.addCleanup(old.store.close)
        with old.store._connection:
            old.store._connection.execute("DROP TABLE sweep_ingestion")
        missing = self.root / "missing.sqlite"
        nowhere = str(self.root / "nowhere" / "x.txt")
        out = str(self.target)

        def no_sweeps():
            # The session and the stream are named with the bounds of the period that has none.
            self.assertEqual(self.library(stream_id="stream", start=at(50), until=at(60)),
                             f'В потоке "stream" за период с {at(50)} по {at(60)} нет свипов')
            # A bound is named as it was given, with its offset.
            self.assertEqual(self.library(start="2026-12-07T11:00:50+03:00"),
                             'В сеансе "session" за период с 2026-12-07T11:00:50+03:00 нет свипов')
            return 'В сеансе "…" … нет свипов'

        def damaged(column, value, identifier, **changes):
            """Damage one sweep, read the refusal it causes, and put the sweep back."""
            kept = self.recording.store._connection.execute(
                f"SELECT {column} FROM sweeps WHERE id = ?", (identifier,)).fetchone()[0]
            self.recording.damage(column, value, identifier)
            try:
                return self.library(stream_id="stream", **changes)
            finally:
                self.recording.damage(column, kept, identifier)

        def capped():
            with patch("radioinspector.archive_reader.MAX_PERIOD_SWEEPS", 5):
                message = self.library(stream_id="stream")
            self.assertEqual(message, "За период записано 12 свипов, это больше 5; разделите период ключами --from "
                                       "и --until или укажите один поток ключом --stream")
            return message.replace("12 свипов, это больше 5", "N свипов, это больше 500 000")

        def too_large():
            with patch.object(period_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
                export_json(self.archive, **self.base)
            return str(caught.exception)

        def existing():
            message = self.cli(f"Не записываю: {written} уже существует; существующие файлы не заменяются",
                               *self.options, "--output", str(written))
            self.assertEqual(written.read_text(encoding="utf-8"), "")
            return message.replace(str(written), "…")

        def system_text():
            """About a missing output directory the command passes the text of the system."""
            with patch("sys.stderr", io.StringIO()) as errors:
                self.assertEqual(main([self.archive, *self.options, "--output", nowhere]), 2)
            self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: "), errors.getvalue())
            self.assertNotIn("\n", errors.getvalue().rstrip("\n"))
            return "о отсутствующем каталоге вывода печатается системный текст после «Ошибка экспорта: »"

        check = self.cli
        needed = "Для заключения за период нужны "
        cases = [
            (lambda: check("Нужен --output: файл результата", "--session", "session"), same),
            (lambda: check(needed + "--threshold, --durations", "--session", "session", "--output", out),
             lambda message: needed + "…"),
            (lambda: check(needed + "--session, --threshold, --durations", "--output", out),
             lambda message: needed + "…"),
            (lambda: self.at(period_export.CARRIED, self.archive, str(self.artifact), "--from", at(0), "--output", out),
             same),
            (lambda: check("С ключом --list другие ключи не задаются", "--list", "--json"), same),
            (lambda: check("Порог задаётся одним числом в dBm", "--session", "session", "--threshold", "abc",
                           "--durations", "1", "--output", out), same),
            (lambda: check("Длительности задаются числами в секундах через запятую", "--session", "session",
                           "--threshold", "-80", "--durations", "1;2", "--output", out), same),
            (lambda: check("Из длительностей не вышел список для расчёта: задайте длительности ключом --durations",
                           "--session", "session", "--threshold", "-80", "--durations", "1,1", "--output", out), same),
            (lambda: check("Некорректное время начала периода: сейчас", *self.options, "--from", "сейчас",
                           "--output", out), dotted("сейчас")),
            (lambda: check("Некорректное время конца периода: потом", *self.options, "--until", "потом",
                           "--output", out), dotted("потом")),
            (lambda: check("Конец периода должен быть позже начала", *self.options, "--from", at(5), "--until", at(4),
                           "--output", out), same),
            (system_text, same),
            (lambda: self.at("Архив не открывается для чтения: unable to open database file", missing, "--list"),
             dotted("unable to open database file")),
            (lambda: self.assertEqual(self.library(empty), NOT_ARCHIVE) or NOT_ARCHIVE, same),
            (lambda: self.assertEqual(self.library(old.path), NO_ORDER) or NO_ORDER, same),
            (lambda: self.assertEqual(self.library(third.path), UNSCHEDULED) or UNSCHEDULED, same),
            (lambda: check('Сеанс "missing" не найден в архиве', "--session", "missing", "--threshold", "-80",
                           "--durations", "1", "--output", out), dotted("missing")),
            (lambda: check('В потоке "missing" нет свипов', *self.options, "--stream", "missing", "--output", out),
             lambda message: 'В потоке "…" … нет свипов'),
            (no_sweeps, same),
            (lambda: self.assertEqual(self.library(second.path), SEVERAL_STREAMS.format(streams="2 потока"))
             or SEVERAL_STREAMS.format(streams="2 потока"), lambda message: message.replace("2 потока", "N потоков")),
            (capped, same),
            (lambda: self.assertEqual(damaged("levels_json", "[-70, -70]", "sweep-003"),
                                      DAMAGED_SWEEP.format(sweep='"sweep-003"'))
             or DAMAGED_SWEEP.format(sweep='"sweep-003"'), dotted("sweep-003")),
            (lambda: self.assertEqual(damaged("settings_json", "{}", "sweep-004", start=at(4), until=at(5)),
                                      'Настройки свипа "sweep-004" в архиве некорректны')
             or 'Настройки свипа "sweep-004" в архиве некорректны', dotted("sweep-004")),
            (lambda: self.at("Нужен артефакт заключения за период", self.archive, str(artifacts["wrong"]),
                             "--output", out), same),
            (lambda: self.at(period_export.DAMAGED, self.archive, str(artifacts["spoiled"]), "--output", out), same),
            (lambda: self.at("Файл превышает 2 100 000 байт", self.archive, str(big), "--output", out), same),
            (lambda: self.at(period_export.OTHER_SOURCE, self.archive, str(artifacts["foreign"]), "--output", out),
             same),
            (lambda: self.at("Записанное заключение не совпадает с пересчитанным", self.archive,
                             str(artifacts["changed"]), "--output", out), same),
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
