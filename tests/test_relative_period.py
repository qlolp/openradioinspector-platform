"""The relative threshold over a period of a session archive: synthetic recordings only, no hardware."""

from __future__ import annotations

from datetime import timedelta
import io
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import archive_reader, relative_export, relative_period
from radioinspector.archive_reader import DAMAGED_SWEEP, NOT_ARCHIVE, NO_ORDER, SEVERAL_STREAMS, ArchiveReader
from radioinspector.contracts import SessionEvent
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.period_conclusion import EDGES_TEXT
from radioinspector.relative_export import (
    CARRIED, DAMAGED, FORMAT, OTHER_SOURCE, export_json, export_text, from_archive, main, parse_margin, parse_window,
)
from radioinspector.relative_period import (
    BROAD_TEXT, DEFAULT_MARGIN_DB, DEFAULT_WINDOW_POINTS, EDGE_TEXT, METHOD, NO_SWEEPS, RUNS_TEXT, SETTINGS_TEXT,
    TRACK_TEXT, UNFIT, build_relative, render_relative,
)
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.sweep_settings import same_json
from radioinspector.sweep_threshold import calculate_sweep_threshold
from tests.test_period_conclusion import BASE, FORBIDDEN, ROOT, at, entries, session_of, sweep
from tests.test_session_journal import patch_row

GRID = [100_000_000 + 20_000 * offset for offset in range(11)]
OTHER = [433_920_000 + 10_000 * offset for offset in range(5)]
# The floor of the record has a crest: the six lower bins are 6 dB quieter than the five upper ones.
FLOOR = [-94.0] * 6 + [-88.0] * 5
# What rises above the floor in nine of the thirty sweeps: a signal one bin wide in the quiet valley, a signal two
# bins wide on the crest and a signal four bins wide — as wide as the window of five points.
SIGNALS = {**{number: {2: -80.0} for number in (3, 4, 5)}, **{number: {7: -72.0, 8: -72.0} for number in (12, 13, 14)},
           **{number: {6: -78.0, 7: -78.0, 8: -78.0, 9: -78.0} for number in (20, 21, 22)}}
SETTINGS = {"adapter": "simulator", "rbw_hz": 10_000}
EXAMPLE = """Относительный порог за период по архиву сеанса

Описывает, где за период уровень стоял выше порога своего свипа — локальной медианы соседних отсчётов с запасом. Это не заключение об отсутствии устройств.

Условия. Сеанс "session", поток "stream". Период не ограничен: входят все свипы потока, записанные в архив. Свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:29.500000Z, 29.5 с: 30 свипов в 1 участке с постоянной сеткой частот; учтены свипы, поступившие в архив с порядковым номером не больше 30. Порог каждого свипа — скользящая медиана в окне 5 частотных отсчётов с запасом 6 dB, у краёв сетки окно короче; регистрируется уровень строго выше него.

Участок 1: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:29.500000Z, 29.5 с; диапазон 100 МГц–100.2 МГц, 11 частотных отсчётов, 30 свипов; настройки свипа одинаковы в участке. Порог по свипам участка — от -88 до -72 dBm.
По относительному порогу зарегистрировано 9 отсчётов из 330 (30 свипов × 11 частотных отсчётов) — в 3 частотных отсчётах из 11, 6 областей: 100.04 МГц — 3 из 30 (наибольший запас 8 dB); 100.14 МГц — 3 из 30 (наибольший запас 10 dB); 100.16 МГц — 3 из 30 (наибольший запас 10 dB).

Области превышения (6 областей, 9 отсчётов), широкими первыми.
- свип "sweep-012", участок 1: с 100.14 МГц по 100.16 МГц, 2 частотных отсчёта, наибольший запас 10 dB на частоте 100.14 МГц.
- свип "sweep-013", участок 1: с 100.14 МГц по 100.16 МГц, 2 частотных отсчёта, наибольший запас 10 dB на частоте 100.14 МГц.
- свип "sweep-014", участок 1: с 100.14 МГц по 100.16 МГц, 2 частотных отсчёта, наибольший запас 10 dB на частоте 100.14 МГц.
- свип "sweep-003", участок 1: 100.04 МГц, 1 частотный отсчёт, запас 8 dB.
- свип "sweep-004", участок 1: 100.04 МГц, 1 частотный отсчёт, запас 8 dB.
- свип "sweep-005", участок 1: 100.04 МГц, 1 частотный отсчёт, запас 8 dB.

Зарегистрированное за период. По относительному порогу зарегистрировано 9 отсчётов из 330 — в 3 частотных отсчётах из 11, 6 областей. Наибольший запас за период: 10 dB в свипе "sweep-012" на частоте 100.14 МГц (с 100.14 МГц по 100.16 МГц), участок 1.

Что этим не доказано.
- Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.
- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.
- Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с локальным порогом своего свипа и не моделирует приёмник, отношение сигнал/шум и детектор.
- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.
- Локальная медиана следует фону, но не доказывает, что фон — шум: сигнал шириной в окно или больше поднимает её сам и может порога не превысить.
- Окно задаётся в отсчётах, а не в герцах, и у краёв сетки короче: неравномерный шаг сетки не учитывается, а медиана у краёв считается по меньшему числу отсчётов.
- От свипа к свипу сигнал не прослеживается: время на частоте и скачки частоты не моделировались, область превышения собирается внутри одного свипа.
- Превышение порога — не опознание источника: зарегистрированный сигнал может быть и легальным, и сторонним; отождествление здесь не выполняется.
Источник: архив сеанса, 30 свипов, окно 5 частотных отсчётов с запасом 6 dB, SHA-256 записи: 684569f95d224ff9bd28c01a9168aceb036febc3a3bd64f0a17b02e2120f5481.
"""
OPTIONS = ("--session", "session", "--window-points", "5")
SPOILED = "Записанный период не совпадает с пересчитанным"
BOUNDARY = "Граница поступления должна быть целым неотрицательным числом"
ORDER = "Свипы периода должны идти в порядке времени начала"
WINDOW_MESSAGE = "window_points должен быть нечётным целым от 3 до 101"
MARGIN_MESSAGE = "margin_db должен быть конечным числом от 0 до 120 dB"


def run(argv):
    """The relative threshold command with its arguments as given, its output and its error text."""
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        return main(argv), out.getvalue(), err.getvalue()


def levels(number):
    """The floor of the record with the signals of the sweep ``number``."""
    return [SIGNALS.get(number, {}).get(offset, floor) for offset, floor in enumerate(FLOOR)]


def sweep_of(number, sweep_levels, start=None, *, grid=GRID, **options):
    """A sweep half a second long with the given levels; it starts ``start`` seconds after BASE."""
    start = number if start is None else start
    return sweep(number, (start, 0), (start, 500), list(sweep_levels), grid=grid,
                 settings=options.pop("settings", SETTINGS), **options)


def record():
    """The sweeps of the document: thirty over the floor with the crest."""
    return [sweep_of(number, levels(number)) for number in range(30)]


def arrivals(recording, first=0):
    """The events of the arrival of the sweeps, numbered from ``first`` as the session service numbers them."""
    return [SessionEvent(number + 2, "sweep.received", source.interval.started_at, "session", {"sweep_id": source.id})
            for number, source in enumerate(recording, start=first)]


def build(sweeps, **options):
    """The period over sweeps given without an archive: the window of five points, the margin of 6 dB."""
    options.setdefault("boundary", 30)
    options.setdefault("window_points", 5)
    return build_relative(entries(sweeps), margin_db=options.pop("margin_db", 6), **options)


def codes(relative):
    return [entry["code"] for entry in relative["not_established"]]


def texts(relative):
    return [entry["text"] for entry in relative["not_established"]]


def without_digest(relative):
    return {**relative, "source": {key: value for key, value in relative["source"].items() if key != "record_sha256"}}


class Archive:
    """A session archive written through the store of the core: the example, unless other sweeps are given."""

    def __init__(self, root, recording=None, compact=False, streams=("stream",)):
        self.path = Path(root) / "archive.sqlite"
        self.store = SQLiteSessionStore(str(self.path), compact_sweep_events=compact)
        self.store.save_session(session_of(*streams))
        recording = record() if recording is None else recording
        self.store.record_sweeps(recording, events=arrivals(recording))

    def read(self, **options):
        """The period of the document over all the sweeps of the archive."""
        return from_archive(str(self.path), **dict({"session_id": "session", "window_points": 5}, **options))["relative"]


class OptionsTests(unittest.TestCase):
    def test_the_window_and_the_margin_follow_the_core(self):
        self.assertEqual((parse_window("5"), parse_window("101"), parse_window("3")),
                         (5, 101, 3))
        self.assertEqual((parse_margin("6"), parse_margin("0"), parse_margin("120"), parse_margin("2.5")),
                         (6.0, 0.0, 120.0, 2.5))
        for text, message in (("четыре", "Окно задаётся целым числом точек"), ("5.0", "Окно задаётся целым числом точек"),
                              ("-5", "Окно задаётся целым числом точек"), ("²", "Окно задаётся целым числом точек"),
                              ("4", WINDOW_MESSAGE), ("103", WINDOW_MESSAGE), ("1", WINDOW_MESSAGE)):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, re.escape(message)):
                parse_window(text)
        for text, message in (("шесть", "Запас задаётся одним числом в dB"), ("6 dB", "Запас задаётся одним числом в dB"),
                              ("-6", MARGIN_MESSAGE), ("121", MARGIN_MESSAGE), ("1e999", MARGIN_MESSAGE)):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, message):
                parse_margin(text)
        # Without keys of its own the period takes the first settings of the clients of the core.
        self.assertEqual((DEFAULT_WINDOW_POINTS, DEFAULT_MARGIN_DB), (21, 6.0))
        parameters = build_relative(entries(record()), boundary=30)["parameters"]
        self.assertEqual(parameters["window_points"], 21)
        for window_points, margin_db in ((4, 6), (True, 6), ("5", 6), (5, -1), (5, 121), (5, True), (5, float("nan"))):
            with self.subTest(window_points=window_points, margin_db=margin_db), self.assertRaises(ValueError):
                build_relative(entries(record()[:2]), window_points=window_points, margin_db=margin_db, boundary=30)


class BuilderTests(unittest.TestCase):
    def test_the_example_in_numbers(self):
        relative = build(record())
        conditions = relative["conditions"]
        self.assertEqual((relative["method"], conditions["from"], conditions["until"], conditions["started_at"],
                          conditions["ended_at"], conditions["duration_seconds"], conditions["sweeps"],
                          conditions["runs"], conditions["boundary"]),
                         (METHOD, None, None, at(0), at(29, 500), 29.5, 30, 1, 30))
        self.assertEqual((conditions["before_seconds"], conditions["after_seconds"]), (None, None))
        self.assertEqual(relative["parameters"], {
            "method": "rolling_median", "window_points": 5, "margin_db": 6.0, "edge_policy": "clip",
            "comparison": "strictly_greater"})
        first = relative["runs"][0]
        self.assertEqual({key: first[key] for key in (
            "started_at", "ended_at", "duration_seconds", "first_sweep_id", "last_sweep_id", "min_hz", "max_hz",
            "points", "sweeps", "settings_variants", "threshold", "registered")}, {
            "started_at": at(0), "ended_at": at(29, 500), "duration_seconds": 29.5, "first_sweep_id": "sweep-000",
            "last_sweep_id": "sweep-029", "min_hz": 100_000_000, "max_hz": 100_200_000, "points": 11, "sweeps": 30,
            "settings_variants": 1, "threshold": {"min_dbm": -88.0, "max_dbm": -72.0},
            "registered": {"exceeding_samples": 9, "samples": 330, "bins_with_exceedance": 3, "regions": 6}})
        self.assertEqual(first["bins"], [
            {"offset": 2, "frequency_hz": 100_040_000, "exceeding": 3, "samples": 30, "max_excess_db": 8.0,
             "sweep_id": "sweep-003", "first_at": at(3), "last_at": at(5)},
            {"offset": 7, "frequency_hz": 100_140_000, "exceeding": 3, "samples": 30, "max_excess_db": 10.0,
             "sweep_id": "sweep-012", "first_at": at(12), "last_at": at(14)},
            {"offset": 8, "frequency_hz": 100_160_000, "exceeding": 3, "samples": 30, "max_excess_db": 10.0,
             "sweep_id": "sweep-012", "first_at": at(12), "last_at": at(14)}])
        # The widest regions first, among equals the earlier by the record.
        self.assertEqual([(entry["sweep_id"], entry["points"], entry["offset_from"], entry["offset_to"],
                           entry["peak_hz"], entry["peak_excess_db"], entry["run"]) for entry in relative["regions"]["list"]],
                         [("sweep-012", 2, 7, 8, 100_140_000, 10.0, 1), ("sweep-013", 2, 7, 8, 100_140_000, 10.0, 1),
                          ("sweep-014", 2, 7, 8, 100_140_000, 10.0, 1), ("sweep-003", 1, 2, 2, 100_040_000, 8.0, 1),
                          ("sweep-004", 1, 2, 2, 100_040_000, 8.0, 1), ("sweep-005", 1, 2, 2, 100_040_000, 8.0, 1)])
        self.assertEqual((relative["regions"]["count"], relative["regions"]["kept"]), (6, 6))
        self.assertEqual((relative["regions"]["list"][3]["from_hz"], relative["regions"]["list"][3]["to_hz"],
                          relative["regions"]["list"][3]["started_at"]), (100_040_000, 100_040_000, at(3)))
        self.assertEqual(relative["registered"], {
            "exceeding_samples": 9, "samples": 330, "bins_with_exceedance": 3, "regions": 6, "region_points": 9})
        # The first of the record among equals keeps the greatest excess.
        self.assertEqual(relative["peak"], dict(relative["regions"]["list"][0]))
        self.assertEqual({key: value for key, value in relative["source"].items() if key != "record_sha256"}, {
            "session_id": "session", "stream_id": "stream", "from": None, "until": None, "boundary": 30, "sweeps": 30})
        self.assertEqual(len(relative["source"]["record_sha256"]), 64)
        self.assertEqual(sorted(relative), ["conditions", "method", "not_established", "parameters", "peak",
                                            "regions", "registered", "runs", "source"])
        self.assertTrue(same_json(relative, json.loads(json.dumps(relative, allow_nan=False))))

    def test_a_broad_signal_lifts_the_median_and_is_lost(self):
        # The four bins of the signal on 100.12–100.18 MHz are the majority of the window of five: they raise the
        # threshold to -72 dBm and do not cross it themselves.
        broad = build([sweep_of(number, levels(number)) for number in (20, 21, 22)])
        self.assertEqual((broad["registered"]["exceeding_samples"], broad["peak"]), (0, None))
        self.assertEqual(broad["runs"][0]["threshold"], {"min_dbm": -88.0, "max_dbm": -72.0})
        core = calculate_sweep_threshold("session", sweep_of(20, levels(20)), window_points=5, margin_db=6)
        # The four bins of the signal stand 6 dB under the threshold they raised.
        self.assertEqual(list(zip(core['sweep']['levels'], core['threshold_levels']))[6:10], [(-78.0, -72.0)] * 4)
        self.assertEqual(codes(broad),
                         ["selection", "absence", "probability", "missed_transmitter", "broad", "edges", "tracking"])
        text = render_relative(broad)
        self.assertIn("По относительному порогу превышений не зарегистрировано: все 33 отсчёта (3 свипа × 11 частотных "
                      "отсчётов) не выше порога своего свипа. Это не означает отсутствия устройств.", text)
        self.assertIn("Зарегистрированное за период. По относительному порогу превышений не зарегистрировано: все 33 "
                      "отсчёта не выше порога своего свипа. Это не означает отсутствия устройств: сигнал шириной в окно "
                      "или больше порога не превышает.", text)
        self.assertNotIn("Области превышения", text)

    def test_the_rule_of_the_core(self):
        grid = [100_000_000 + 10_000 * offset for offset in range(5)]
        floor = [-90.0] * 5
        # A level equal to the threshold of its sweep is not above it ...
        level = build([sweep_of(0, floor, grid=grid), sweep_of(1, [-90.0, -90.0, -84.0, -90.0, -90.0], grid=grid)],
                      window_points=3)
        self.assertEqual((level["registered"]["exceeding_samples"], level["peak"]), (0, None))
        # ... and half a decibel above it is.
        above = build([sweep_of(0, floor, grid=grid), sweep_of(1, [-90.0, -90.0, -83.5, -90.0, -90.0], grid=grid)],
                      window_points=3)
        self.assertEqual((above["runs"][0]["bins"][0]["exceeding"], above["runs"][0]["bins"][0]["max_excess_db"],
                          above["peak"]["peak_excess_db"]), (1, 0.5, 0.5))
        # A window wider than the sweep is the whole sweep: the median follows the majority of the sweep ...
        whole = build([sweep_of(0, [-90.0, -50.0, -90.0, -90.0, -50.0], grid=grid)], window_points=21)
        self.assertEqual((whole["runs"][0]["threshold"], whole["registered"]["exceeding_samples"],
                          whole["peak"]["peak_excess_db"]), ({"min_dbm": -84.0, "max_dbm": -84.0}, 2, 34.0))
        # ... so two quiet bins among three loud ones are not above the threshold either.
        majority = build([sweep_of(0, [-50.0, -50.0, -50.0, -90.0, -90.0], grid=grid)], window_points=21)
        self.assertEqual((majority["registered"]["exceeding_samples"], majority["peak"]), (0, None))
        # A clipped window of an even count takes the mean of its middle pair; the last bin sees three points only,
        # and the loud majority makes its threshold: the second loud bin is not registered.
        edge = build([sweep_of(0, [-94.0, -94.0, -72.0, -72.0], grid=[100_000_000 + 10_000 * offset for offset in range(4)])])
        self.assertEqual([(entry["offset"], entry["exceeding"], entry["max_excess_db"]) for entry in edge["runs"][0]["bins"]],
                         [(2, 1, 5.0)])
        self.assertEqual((edge["regions"]["count"], edge["registered"]["region_points"],
                          edge["regions"]["list"][0]["offset_from"], edge["regions"]["list"][0]["offset_to"]), (1, 1, 2, 2))

    def test_two_runs_keep_their_own_bins(self):
        quiet = [-100.0] * 5
        sweeps = record()[:13] + [sweep_of(13, [-100.0, -100.0, -90.0, -100.0, -100.0], grid=OTHER, identifier="other-1")] + record()[14:]
        relative = build(sweeps)
        self.assertEqual([(run["points"], run["sweeps"], run["min_hz"]) for run in relative["runs"]],
                         [(11, 13, 100_000_000), (5, 1, 433_920_000), (11, 16, 100_000_000)])
        self.assertEqual([(run["registered"]["exceeding_samples"], run["registered"]["regions"]) for run in relative["runs"]],
                         [(5, 4), (1, 1), (2, 1)])
        # The same frequency counted in two runs is not summed: each run has its own region.
        self.assertEqual([(run["run"], run["sweep_id"]) for run in relative["regions"]["list"]],
                         [(1, "sweep-012"), (3, "sweep-014"), (1, "sweep-003"), (1, "sweep-004"), (1, "sweep-005"),
                          (2, "other-1")])
        self.assertIn({"code": "several_runs", "text": RUNS_TEXT}, relative["not_established"])
        self.assertEqual(relative["registered"], {
            "exceeding_samples": 8, "samples": 13 * 11 + 5 + 16 * 11, "bins_with_exceedance": 3 + 1 + 2,
            "regions": 6, "region_points": 8})
        text = render_relative(relative)
        self.assertEqual(text.count("Участок "), 3)
        self.assertIn("- свип \"other-1\", участок 2: 433.94 МГц, 1 частотный отсчёт, запас 4 dB.", text)
        # The threshold of a run is a line; where it never moved, the text names one number.
        self.assertIn("Порог по свипам участка — -94 dBm.", text)
        self.assertEqual(text.count("Порог по свипам участка — от -88 до "), 2)
        self.assertIn("зарегистрировано 8 отсчётов из 324 — в 6 частотных отсчётах из 27, 6 областей. Наибольший запас "
                      "за период: 10 dB в свипе \"sweep-012\" на частоте 100.14 МГц (с 100.14 МГц по 100.16 МГц), "
                      "участок 1.", text)

    def test_bins_are_ranked_by_count_and_then_by_frequency(self):
        quiet = FLOOR
        first = build([sweep_of(0, quiet)] + [sweep_of(number, levels(12)) for number in (1, 2)]
                      + [sweep_of(3, levels(3)), sweep_of(4, levels(3)), sweep_of(5, levels(3))])
        self.assertEqual([(entry["frequency_hz"], entry["exceeding"]) for entry in first["runs"][0]["bins"]],
                         [(100_040_000, 3), (100_140_000, 2), (100_160_000, 2)])
        # The first among equals keeps the excess; the peak of a region is the first bin among equals.
        self.assertEqual((first["runs"][0]["bins"][1]["sweep_id"], first["regions"]["list"][0]["sweep_id"],
                          first["peak"]["peak_hz"]), ("sweep-001", "sweep-001", 100_140_000))

    def test_no_more_than_twenty_regions_are_listed(self):
        relative = build(record())
        with patch.object(relative_period, "MAX_SHOWN_REGIONS", 4):
            text = render_relative(relative)
        self.assertEqual(text.count('- свип "'), 4)
        self.assertIn("Ещё 2 области не показаны; в артефакте (--json) — 6 областей широких.", text)

    def test_no_more_than_a_thousand_regions_are_kept(self):
        sweeps = record() + [sweep_of(30 + number, levels(number), 30 + number) for number in range(30)]
        # Twelve regions were found: all are kept by the cap of the module and all are counted with a lower one.
        twice = build(sweeps)
        self.assertEqual((twice["regions"]["count"], twice["regions"]["kept"],
                          twice["registered"]["region_points"]), (12, 12, 18))
        with patch.object(relative_period, "MAX_KEPT_REGIONS", 4):
            relative = build(sweeps)
        # The four widest are kept and, among equals, the earlier by the record.
        self.assertEqual((relative["regions"]["count"], relative["regions"]["kept"],
                          relative["registered"]["region_points"]), (12, 4, 18))
        self.assertEqual([entry["sweep_id"] for entry in relative["regions"]["list"]],
                         ["sweep-012", "sweep-013", "sweep-014", "sweep-042"])
        self.assertEqual((relative["peak"]["sweep_id"], relative["peak"]["peak_excess_db"]), ("sweep-012", 10.0))
        self.assertEqual((relative_period.MAX_KEPT_REGIONS, relative_period.MAX_SHOWN_REGIONS), (1000, 20))

    def test_no_more_than_ten_bins_and_ten_runs_are_described(self):
        alternating = [-90.0 if offset % 2 == 0 else -50.0 for offset in range(12)]
        grid = [100_000_000 + 10_000 * offset for offset in range(12)]
        relative = build([sweep_of(0, alternating, grid=grid)], window_points=3)
        self.assertEqual(len(relative["runs"][0]["bins"]), 6)
        with patch.object(relative_period, "MAX_SHOWN_BINS", 4):
            text = render_relative(relative)
        self.assertIn("зарегистрировано 6 отсчётов из 12 (1 свип × 12 частотных отсчётов) — в 6 частотных отсчётах из "
                      "12, 6 областей", text)
        self.assertIn("; полный список — в артефакте (--json).", text)
        self.assertEqual(text.count("— 1 из 1 (наибольший запас 34 dB)"), 4)
        # The regions of the sweep are all listed: the last bin with its smaller excess is among them.
        self.assertIn("- свип \"sweep-000\", участок 1: 100.11 МГц, 1 частотный отсчёт, запас 14 dB.", text)
        observed = [sweep_of(number, FLOOR if number % 2 else [-100.0] * 5, number,
                             grid=GRID if number % 2 else OTHER) for number in range(6)]
        with patch.object(relative_period, "MAX_SHOWN_RUNS", 4):
            text = render_relative(build(observed))
        self.assertEqual(text.count("Участок "), 4)
        self.assertIn("Ещё 2 участка не показаны; их данные — в артефакте (--json).", text)

    def test_the_bounds_of_the_period_come_into_the_result(self):
        sweeps = record()
        relative = build(sweeps[2:20], start=at(0.5), until=at(19.5))
        conditions = relative["conditions"]
        self.assertEqual((conditions["from"], conditions["until"], conditions["started_at"], conditions["ended_at"],
                          conditions["sweeps"], conditions["before_seconds"], conditions["after_seconds"]),
                         (at(0.5), at(19.5), at(2), at(19, 500), 18, 1.5, 0.0))
        self.assertEqual({key: value for key, value in relative["source"].items() if key in ("from", "until")},
                         {"from": at(0.5), "until": at(19.5)})
        self.assertIn({"code": "period_edges", "text": EDGES_TEXT.format(edges="до первого свипа 1.5 с")},
                      relative["not_established"])
        # A period without a start and with an end alone is open to the beginning of the record.
        tail = build(sweeps[:26], until=at(26))
        self.assertEqual((tail["conditions"]["from"], tail["conditions"]["until"], tail["conditions"]["after_seconds"]),
                         (None, at(26), 0.5))

    def test_settings_variants_are_counted_inside_a_run(self):
        sweeps = record()
        other = {"adapter": "simulator", "rbw_hz": 25_000}
        same = build([sweep_of(number, levels(number), settings=other) for number in range(30)])
        self.assertEqual(same["runs"][0]["settings_variants"], 1)
        self.assertNotIn("different_settings", codes(same))
        varied = build(sweeps[:3] + [sweep_of(number, levels(number), settings=other) for number in range(3, 30)])
        self.assertEqual(varied["runs"][0]["settings_variants"], 2)
        self.assertIn({"code": "different_settings", "text": SETTINGS_TEXT.format(where="участка 1")},
                      varied["not_established"])
        # Per-sweep metadata is not a setting.
        numbered = [sweep_of(number, levels(number), settings={**SETTINGS, "sequence": number}) for number in range(30)]
        self.assertEqual(build(numbered)["runs"][0]["settings_variants"], 1)
        # Runs with different settings are named while there are three or fewer and counted beyond that.
        observed = []
        for _ in range(4):
            first = len(observed)
            # Two sweeps with different settings on one grid, then one on another grid that ends the run.
            observed += [sweep_of(first, FLOOR, first), sweep_of(first + 1, FLOOR, first + 1, settings=other),
                         sweep_of(first + 2, [-100.0] * 5, first + 2, grid=OTHER)]
        self.assertEqual([(run["points"], run["settings_variants"]) for run in build(observed)["runs"]],
                         [(11, 2), (5, 1)] * 4)
        two = build(observed[:6])
        self.assertIn({"code": "different_settings", "text": SETTINGS_TEXT.format(where="участка 1 и участка 3")},
                      two["not_established"])
        self.assertIn({"code": "different_settings", "text": SETTINGS_TEXT.format(where="4 участков")},
                      build(observed)["not_established"])

    def test_what_the_period_does_not_establish_follows_the_record(self):
        relative = build(record())
        self.assertEqual(codes(relative), ["selection", "absence", "probability", "missed_transmitter", "broad",
                                           "edges", "tracking", "identification"])
        self.assertEqual(texts(relative)[4:7], [BROAD_TEXT, EDGE_TEXT, TRACK_TEXT])
        # The calculation reads the levels; the limit of one frequency of the core does not fit regions.
        self.assertIn("сравнивает записанные уровни с локальным порогом своего свипа", texts(relative)[2])
        self.assertNotIn("одной частоты", " ".join(texts(relative)))
        self.assertNotIn("только интервалы свипов", " ".join(texts(relative)))

    def test_the_text_states_no_more_than_the_period(self):
        relative = build(record())
        text = render_relative(relative)
        for word in FORBIDDEN:
            self.assertNotIn(word, text)
        for line in texts(relative):
            self.assertIn("- " + line, text)
        self.assertTrue(text.startswith("Относительный порог за период по архиву сеанса\n\n"))
        self.assertIn("Условия. Сеанс \"session\", поток \"stream\". Период не ограничен: входят все свипы потока, "
                      "записанные в архив. Свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:29.500000Z, "
                      "29.5 с: 30 свипов в 1 участке с постоянной сеткой частот; учтены свипы, поступившие в архив с "
                      "порядковым номером не больше 30. Порог каждого свипа — скользящая медиана в окне 5 частотных "
                      "отсчётов с запасом 6 dB, у краёв сетки окно короче; регистрируется уровень строго выше него.", text)
        self.assertIn("Участок 1: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:29.500000Z, 29.5 с; диапазон "
                      "100 МГц–100.2 МГц, 11 частотных отсчётов, 30 свипов; настройки свипа одинаковы в участке. "
                      "Порог по свипам участка — от -88 до -72 dBm.", text)
        self.assertIn("По относительному порогу зарегистрировано 9 отсчётов из 330 (30 свипов × 11 частотных "
                      "отсчётов) — в 3 частотных отсчётах из 11, 6 областей: 100.04 МГц — 3 из 30 (наибольший запас "
                      "8 dB); 100.14 МГц — 3 из 30 (наибольший запас 10 dB); 100.16 МГц — 3 из 30 (наибольший запас "
                      "10 dB).", text)
        self.assertIn("Области превышения (6 областей, 9 отсчётов), широкими первыми.", text)
        self.assertIn("- свип \"sweep-012\", участок 1: с 100.14 МГц по 100.16 МГц, 2 частотных отсчёта, наибольший "
                      "запас 10 dB на частоте 100.14 МГц.", text)
        self.assertIn("- свип \"sweep-003\", участок 1: 100.04 МГц, 1 частотный отсчёт, запас 8 dB.", text)
        self.assertIn("Зарегистрированное за период. По относительному порогу зарегистрировано 9 отсчётов из 330 — в "
                      "3 частотных отсчётах из 11, 6 областей. Наибольший запас за период: 10 dB в свипе "
                      "\"sweep-012\" на частоте 100.14 МГц (с 100.14 МГц по 100.16 МГц), участок 1.", text)
        # A period with bounds is named by them; settings that differ are named by their count.
        bounded = render_relative(build(record()[2:20], start=at(0.5), until=at(19.5)))
        self.assertIn("Период задан с 2026-12-07T08:00:00.500000Z по 2026-12-07T08:00:19.500000Z.", bounded)
        varied = render_relative(build(record()[:3] + [sweep_of(number, levels(number), settings={"adapter": "simulator",
                                                    "rbw_hz": 25_000}) for number in range(3, 30)]))
        self.assertIn("настройки свипа различаются: 2 различных набора. Порог по свипам участка", varied)
        # The defaults of the clients of the core are the defaults of the command.
        default = render_relative(build_relative(entries(record()), boundary=30))
        self.assertIn("в окне 21 частотный отсчёт с запасом 6 dB", default)

    def test_order_owner_and_boundary_are_checked(self):
        sweeps = record()
        for given, message in (
                ([sweeps[1], sweeps[0]], ORDER),
                ([sweeps[0], sweep_of(1, FLOOR, stream="other")], "Свипы периода принадлежат разным сеансам или потокам")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                build(given)
        for boundary in (None, -1, True, "30", 30.0):
            with self.subTest(boundary=boundary), self.assertRaisesRegex(ValueError, BOUNDARY):
                build(sweeps[:2], boundary=boundary)
        with self.assertRaisesRegex(ValueError, NO_SWEEPS):
            build([])
        with self.assertRaisesRegex(ValueError, "Некорректное время начала периода: сейчас"):
            build(sweeps[:2], start="сейчас")

    def test_a_sweep_the_core_cannot_take_is_named(self):
        thin = sweep_of(1, [-90.0, -80.0], grid=[100_000_000, 100_100_000])
        with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(
                sweep='"sweep-001"', reason="Для адаптивного порога нужны хотя бы 3 точки"))):
            build([record()[0], thin])
        bare = sweep_of(1, FLOOR, settings={})
        with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(
                sweep='"sweep-001"', reason="В свипе не записаны настройки измерения"))):
            build([record()[0], bare])
        # A setting the calculation does not read makes a sweep no less fit; one that is not a finite number does.
        strange = build([record()[0], sweep_of(1, FLOOR, settings={"adapter": "simulator", "rbw_hz": "широкий"})])
        self.assertEqual(strange["conditions"]["sweeps"], 2)
        infinite = sweep_of(1, FLOOR, settings={"adapter": "simulator", "rbw_hz": float("nan")})
        with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(
                sweep='"sweep-001"', reason="Настройки содержат неконечное число"))):
            build([record()[0], infinite])

    def test_the_result_shares_nothing_with_the_sweeps(self):
        items = entries(record())
        relative = build_relative(items, window_points=5, margin_db=6, boundary=30)
        kept = json.dumps(relative, sort_keys=True)
        items[3]["levels"][2] = -1.0
        items[0]["frequencies_hz"].append(100_300_000)
        self.assertEqual(json.dumps(relative, sort_keys=True), kept)

    def test_the_period_is_what_the_core_gives_sweep_by_sweep(self):
        """The counts are those of the adaptive threshold of the core over every sweep on its own."""
        relative = build(record())
        counted, regions = 0, 0
        for source in record():
            result = calculate_sweep_threshold("session", source, window_points=5, margin_db=6)
            counted += result["exceedance_points"]
            regions += result["region_count"]
        self.assertEqual((relative["registered"]["exceeding_samples"], relative["registered"]["regions"]), (counted, regions))
        self.assertEqual(relative["peak"]["peak_excess_db"], max(
            region["peak_excess_db"] for source in record()
            for region in calculate_sweep_threshold("session", source, window_points=5, margin_db=6)["regions"]))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = Archive(self.root)
        self.addCleanup(self.archive.store.close)

    def library(self, path=None, **options):
        return from_archive(str(path or self.archive.path), **dict({"session_id": "session", "window_points": 5}, **options))

    def test_the_archive_of_the_store_gives_the_period_of_the_sweeps(self):
        loaded = self.library()
        self.assertEqual(sorted(loaded), ["margin_db", "relative", "source", "window_points"])
        self.assertTrue(same_json(without_digest(loaded["relative"]), without_digest(build(record()))))
        self.assertEqual((loaded["window_points"], loaded["margin_db"], loaded["source"]["boundary"]),
                         (5, 6.0, 30))
        self.assertEqual(export_text(str(self.archive.path), session_id="session", window_points=5), EXAMPLE)
        source = loaded["source"]
        self.assertTrue(EXAMPLE.endswith("Источник: архив сеанса, 30 свипов, окно 5 частотных отсчётов с запасом 6 dB, "
                                         "SHA-256 записи: " + source["record_sha256"] + ".\n"))

    def test_the_archive_is_read_only(self):
        before = self.root.joinpath("archive.sqlite").read_bytes()
        self.library()
        export_json(str(self.archive.path), session_id="session", window_points=5)
        self.assertEqual(self.root.joinpath("archive.sqlite").read_bytes(), before)
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.listings(), [("session", "stream", 30)])

    def test_the_compact_archive_and_an_archive_without_a_journal_give_the_same_period(self):
        compact = Archive(self.root / "compact", compact=True)
        self.addCleanup(compact.store.close)
        self.assertEqual(self.library(compact.path)["relative"], self.archive.read())
        with self.archive.store._connection:
            self.archive.store._connection.execute("DROP TABLE events")
        self.assertEqual(self.archive.read(), self.library(compact.path)["relative"])

    def test_a_sweep_that_arrived_later_stays_outside_the_recorded_boundary(self):
        raw = export_json(str(self.archive.path), session_id="session", window_points=5)
        self.archive.store.record_sweeps([sweep_of(30, levels(12), 30)], events=arrivals([sweep_of(30, levels(12), 30)], first=30))
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.boundary("session"), 31)
        self.assertEqual((self.archive.read()["source"]["sweeps"], self.archive.read()["registered"]["exceeding_samples"]),
                         (31, 11))
        # The artifact of the thirty sweeps is checked against the archive as it was, and reads the same again.
        self.assertEqual(export_text(str(self.archive.path), raw), EXAMPLE)
        self.assertEqual(export_json(str(self.archive.path), raw), raw)

    def test_a_changed_sweep_of_the_record_is_another_source(self):
        raw = export_json(str(self.archive.path), session_id="session", window_points=5)
        with patch_row(self.archive.store, "sweeps", "levels_json", json.dumps(levels(12)), "id", "sweep-017"):
            with self.assertRaisesRegex(ValueError, re.escape(OTHER_SOURCE)):
                from_archive(str(self.archive.path), raw)
        self.assertEqual(from_archive(str(self.archive.path), raw)["relative"], self.archive.read())

    def test_the_stream_is_the_one_given_or_the_only_one_of_the_period(self):
        two = Archive(self.root / "two", streams=("stream", "other"))
        self.addCleanup(two.store.close)
        # The second stream recorded one sweep three seconds into the record of the first.
        two.store.record_sweeps([sweep_of(50, FLOOR, 3, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=3), "session", {"sweep_id": "sweep-050"})])
        with self.assertRaisesRegex(ValueError, re.escape(SEVERAL_STREAMS.format(streams="2 потока"))):
            two.read()
        # In a period where only the first stream recorded no key is needed.
        later = two.read(start=at(10))
        self.assertEqual((later["source"]["stream_id"], later["conditions"]["sweeps"]), ("stream", 20))
        self.assertTrue(same_json(without_digest(later), without_digest(build(record()[10:], boundary=31, start=at(10)))))
        # The stream given is read even where it is the only one ...
        alone = two.read(stream_id="other")
        self.assertEqual((alone["source"]["stream_id"], alone["conditions"]["sweeps"],
                          alone["registered"]["exceeding_samples"]), ("other", 1, 0))
        # ... and named where its period has no sweeps.
        with self.assertRaisesRegex(ValueError, re.escape(f'В потоке "other" за период с {at(10)} нет свипов')):
            two.read(stream_id="other", start=at(10))

    def test_a_damaged_sweep_is_refused_by_name(self):
        with patch_row(self.archive.store, "sweeps", "levels_json", "[-50,-50]", "id", "sweep-003"):
            with self.assertRaisesRegex(ValueError, re.escape(DAMAGED_SWEEP.format(sweep='"sweep-003"'))):
                self.archive.read()
        with patch_row(self.archive.store, "sweeps", "frequencies_json", json.dumps(GRID[:2]), "id", "sweep-015"):
            with self.assertRaisesRegex(ValueError, re.escape(DAMAGED_SWEEP.format(sweep='"sweep-015"'))):
                self.archive.read()
        with patch_row(self.archive.store, "sweeps", "settings_json", "{}", "id", "sweep-015"):
            with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(
                    sweep='"sweep-015"', reason="В свипе не записаны настройки измерения"))):
                self.archive.read()
        self.assertEqual(self.archive.read()["registered"]["exceeding_samples"], 9)

    def test_a_session_of_the_service_on_the_simulator_is_read_by_the_command(self):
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
        relative = from_archive(str(self.root / "service.sqlite"), session_id="session")["relative"]
        self.assertEqual((relative["parameters"]["window_points"], relative["conditions"]["sweeps"],
                          relative["runs"][0]["points"]), (21, 6, 3))
        connection = sqlite3.connect(self.root / "service.sqlite")
        self.addCleanup(connection.close)
        rows = connection.execute("SELECT frequencies_json, levels_json, settings_json FROM sweeps ORDER BY started_at, id").fetchall()
        counted = sum(calculate_sweep_threshold("session", sweep(
            number, (number, 0), (number, 500), json.loads(row[1]), grid=json.loads(row[0]), settings=json.loads(row[2])),
            window_points=21, margin_db=6)["exceedance_points"] for number, row in enumerate(rows))
        self.assertEqual(relative["registered"]["exceeding_samples"], counted)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        recording = Archive(self.root)
        self.addCleanup(recording.store.close)
        self.archive = str(recording.path)
        self.text = export_text(self.archive, session_id="session", window_points=5)
        self.artifact = export_json(self.archive, session_id="session", window_points=5)

    def call(self, *arguments):
        return run([self.archive, *arguments])

    def test_text_by_default_json_with_the_option_and_the_artifact_reads_back(self):
        target = self.root / "relative.txt"
        code, _, error = self.call(*OPTIONS, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), self.text.encode("utf-8"))
        artifact = self.root / "relative.json"
        code, _, error = self.call(*OPTIONS, "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), self.artifact)
        payload = json.loads(self.artifact)
        self.assertEqual((payload["format"], payload["format_version"]), (FORMAT, 1))
        self.assertEqual(sorted(payload["data"]), ["margin_db", "relative", "source", "window_points"])
        self.assertEqual((payload["data"]["window_points"], payload["data"]["margin_db"]), (5, 6.0))
        check = self.root / "check.txt"
        code, _, error = self.call(str(artifact), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), target.read_bytes())
        again = self.root / "again.json"
        code, _, error = self.call(str(artifact), "--output", str(again), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), self.artifact)
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["again.json", "check.txt", "relative.json", "relative.txt"])

    def test_the_window_and_the_margin_travel_with_the_artifact(self):
        narrow = self.root / "narrow.json"
        code, _, error = self.call("--session", "session", "--window-points", "3", "--margin-db", "10", "--output",
                                   str(narrow), "--json")
        self.assertEqual((code, error), (0, ""))
        data = json.loads(narrow.read_text(encoding="utf-8"))["data"]
        self.assertEqual((data["window_points"], data["margin_db"]), (3, 10.0))
        self.assertNotEqual(data["relative"]["registered"], json.loads(self.artifact)["data"]["relative"]["registered"])
        check = self.root / "narrow-check.txt"
        code, _, error = self.call(str(narrow), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        direct = self.root / "narrow.txt"
        code, _, error = self.call("--session", "session", "--window-points", "3", "--margin-db", "10", "--output", str(direct))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), direct.read_bytes())
        self.assertIn("в окне 3 частотных отсчёта с запасом 10 dB", direct.read_text(encoding="utf-8"))
        # Without keys of their own the window and the margin are those of the clients of the core.
        default = self.root / "default.txt"
        code, _, error = self.call("--session", "session", "--output", str(default))
        self.assertEqual((code, error), (0, ""))
        self.assertIn("в окне 21 частотный отсчёт с запасом 6 dB", default.read_text(encoding="utf-8"))

    def test_the_artifact_is_checked_against_the_archive(self):
        target, spoiled = self.root / "out.txt", self.root / "spoiled.json"
        for change, message in (
                (lambda data: data["relative"]["registered"].__setitem__("exceeding_samples", 5), SPOILED),
                (lambda data: data["relative"]["runs"][0]["bins"].pop(), SPOILED),
                (lambda data: data["relative"]["runs"][0]["bins"][0].__setitem__("max_excess_db", 7.0), SPOILED),
                (lambda data: data["relative"]["runs"][0]["threshold"].__setitem__("max_dbm", -70.0), SPOILED),
                (lambda data: data["relative"]["runs"][0].__setitem__("settings_variants", 2), SPOILED),
                (lambda data: data["relative"]["regions"]["list"].pop(), SPOILED),
                (lambda data: data["relative"]["regions"].__setitem__("count", 5), SPOILED),
                (lambda data: data["relative"]["peak"].__setitem__("run", 2), SPOILED),
                (lambda data: data["relative"]["not_established"].pop(), SPOILED),
                (lambda data: data["relative"]["conditions"].__setitem__("sweeps", 29), SPOILED),
                (lambda data: data["relative"]["parameters"].__setitem__("window_points", 7), SPOILED),
                (lambda data: data.__setitem__("window_points", 7), SPOILED),
                (lambda data: data.__setitem__("margin_db", 5), SPOILED),
                (lambda data: data["source"].__setitem__("record_sha256", "0" * 64), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("sweeps", 29), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", 29), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", -1), DAMAGED),
                (lambda data: data["source"].__setitem__("boundary", True), DAMAGED),
                (lambda data: data["source"].__setitem__("sweeps", 0), DAMAGED),
                (lambda data: data["source"].__setitem__("stream_id", ""), DAMAGED),
                (lambda data: data["source"].__setitem__("from", 12), DAMAGED),
                (lambda data: data["source"].__setitem__("record_sha256", "zz"), DAMAGED),
                (lambda data: data["source"].pop("until"), DAMAGED),
                (lambda data: data["source"].__setitem__("extra", 1), DAMAGED),
                (lambda data: data.__setitem__("window_points", 4), DAMAGED),
                (lambda data: data.__setitem__("window_points", True), DAMAGED),
                (lambda data: data.__setitem__("window_points", "5"), DAMAGED),
                (lambda data: data.__setitem__("margin_db", -1), DAMAGED),
                (lambda data: data.__setitem__("margin_db", 121), DAMAGED),
                (lambda data: data.__setitem__("margin_db", True), DAMAGED),
                (lambda data: data.__setitem__("margin_db", None), DAMAGED),
                (lambda data: data.pop("margin_db"), DAMAGED),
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
        value["format"] = "openradioinspector-baseline-difference"
        spoiled.write_text(json.dumps(value), encoding="utf-8")
        code, _, error = self.call(str(spoiled), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Нужен артефакт относительного порога\n"))
        for raw, message in ((b"[]", DAMAGED), (b"{}", DAMAGED),
                             (b'{"format": 1, "format_version": 1, "data": {}}', "Нужен артефакт относительного порога"),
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
        target, artifact = self.root / "out.txt", self.root / "relative.json"
        artifact.write_bytes(self.artifact)
        for option in (("--session", "session"), ("--stream", "stream"), ("--from", at(0)), ("--until", at(20)),
                       ("--window-points", "5"), ("--margin-db", "6")):
            with self.subTest(option=option):
                code, _, error = self.call(str(artifact), *option, "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {CARRIED}\n"))
                self.assertFalse(target.exists())
        oversized = self.root / "big.json"
        oversized.write_bytes(b" " * (2_100_000 + 1))
        code, _, error = self.call(str(oversized), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Файл превышает 2 100 000 байт\n"))
        with patch.object(relative_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaisesRegex(
                ValueError, "JSON превышает 2 100 000 байт; сохраните текст или сузьте период"):
            export_json(self.archive, session_id="session", window_points=5)

    def test_refusals_of_the_command(self):
        target = self.root / "out.txt"
        for option, message in (
                (OPTIONS, "Нужен --output: файл результата"),
                (("--output", str(target)), "Для относительного порога нужны --session"),
                ((*OPTIONS[:2], "--window-points", "четыре", "--output", str(target)), "Окно задаётся целым числом точек"),
                ((*OPTIONS[:2], "--window-points", "4", "--output", str(target)), WINDOW_MESSAGE),
                ((*OPTIONS[:2], "--margin-db", "шесть", "--output", str(target)), "Запас задаётся одним числом в dB"),
                ((*OPTIONS[:2], "--margin-db", "121", "--output", str(target)), MARGIN_MESSAGE),
                ((*OPTIONS[:2], "--from", "сейчас", "--output", str(target)), "Некорректное время начала периода: сейчас"),
                ((*OPTIONS[:2], "--until", "п" * 300, "--output", str(target)),
                 "Некорректное время конца периода: значение не показано, оно длиннее 200 символов"),
                ((*OPTIONS[:2], "--from", at(20), "--until", at(12), "--output", str(target)), "Конец периода должен быть позже начала"),
                (("--session", "missing", "--output", str(target)), 'Сеанс "missing" не найден в архиве'),
                ((*OPTIONS, "--stream", "missing", "--output", str(target)), 'В потоке "missing" нет свипов'),
                ((*OPTIONS, "--stream", "missing", "--output", str(target)), 'В потоке "missing" нет свипов'),
                # Without --stream the reader speaks of the session ...
                ((*OPTIONS, "--from", at(60), "--output", str(target)), f'В сеансе "session" за период с {at(60)} нет свипов'),
                # ... with it, of the stream; a sweep that starts at the end of the period stays outside it.
                ((*OPTIONS, "--stream", "stream", "--from", at(60), "--until", at(70), "--output", str(target)),
                 f'В потоке "stream" за период с {at(60)} по {at(70)} нет свипов'),
                ((*OPTIONS, "--until", at(0), "--output", str(target)), f'В сеансе "session" за период до {at(0)} нет свипов'),
                ((*OPTIONS, "--stream", "stream", "--until", at(0), "--output", str(target)),
                 f'В потоке "stream" за период до {at(0)} нет свипов')):
            with self.subTest(option=option):
                code, _, error = self.call(*option)
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        # A sweep the core cannot take stops the command by its name.
        thin = Archive(self.root / "thin", recording=[record()[0], sweep_of(1, [-90.0, -80.0], grid=[100_000_000, 100_100_000])])
        self.addCleanup(thin.store.close)
        code, _, error = run([str(thin.path), "--session", "session", "--window-points", "5", "--output", str(target)])
        self.assertEqual((code, error), (2, "Ошибка экспорта: " + UNFIT.format(
            sweep='"sweep-001"', reason="Для адаптивного порога нужны хотя бы 3 точки") + "\n"))
        code, _, error = self.call(*OPTIONS, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        code, _, error = self.call(*OPTIONS, "--output", str(target))
        self.assertEqual((code, error), (2, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие "
                                            "файлы не заменяются\n"))
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["out.txt", "thin"])

    def test_list_names_the_sessions_and_streams_of_the_archive(self):
        code, out, error = self.call("--list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(out, 'Сеанс "session": 1 поток, 30 свипов\n  поток "stream": 30 свипов\n')
        for option in (("--session", "session"), ("--window-points", "5"), ("--output", str(self.root / "x.txt"))):
            with self.subTest(option=option):
                code, out, error = self.call("--list", *option)
                self.assertEqual((code, out, error), (2, "", "Ошибка экспорта: С ключом --list другие ключи не задаются\n"))
        code, out, error = run([str(self.root / "nowhere.txt"), "--list"])
        self.assertEqual((code, out, error),
                         (2, "", "Ошибка экспорта: Архив не открывается для чтения: unable to open database file\n"))

    def test_the_module_runs_as_a_command(self):
        done = subprocess.run([sys.executable, "-m", "radioinspector.relative_export", "--help"], capture_output=True,
                              text=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("Найти за период архива сеанса", done.stdout)
        for name in ("--list", "--session ID", "--stream ID", "--from TIME", "--until TIME", "--window-points N",
                     "--margin-db DB", "--output OUTPUT", "--json"):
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
        self.artifact = self.root / "relative.json"
        self.artifact.write_bytes(export_json(self.archive, session_id="session", window_points=5))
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
            from_archive(str(path or self.archive), **dict({"session_id": "session", "window_points": 5}, **options))
        return str(caught.exception)

    def test_every_refusal_is_one_russian_line_and_the_document_names_it(self):
        document = " ".join((ROOT / "docs" / "relative-threshold.md").read_text(encoding="utf-8").split())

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
        for name, edit in (("changed", lambda data: data["relative"]["conditions"].__setitem__("sweeps", 29)),
                           ("foreign", lambda data: data["source"].__setitem__("record_sha256", "0" * 64))):
            value = json.loads(self.artifact.read_bytes())
            edit(value["data"])
            (self.root / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
        # Two streams in the period; an archive without the order of arrival.
        second = Archive(self.root / "second", streams=("stream", "other"))
        self.addCleanup(second.store.close)
        second.store.record_sweeps([sweep_of(50, FLOOR, 3, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=3), "session", {"sweep_id": "sweep-050"})])
        old = Archive(self.root / "old")
        self.addCleanup(old.store.close)
        with old.store._connection:
            old.store._connection.execute("DROP TABLE sweep_ingestion")
        missing, nowhere = self.root / "missing.sqlite", str(self.root / "nowhere" / "x.txt")
        thin = Archive(self.root / "thin", recording=[record()[0], sweep_of(1, [-90.0, -80.0], grid=[100_000_000, 100_100_000])])
        self.addCleanup(thin.store.close)
        out = str(self.target)
        options = OPTIONS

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

        def too_large():
            with patch.object(relative_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
                export_json(self.archive, session_id="session", window_points=5)
            return str(caught.exception)

        def too_many():
            """More sweeps in the period than the reader takes: its cap, lowered for the test."""
            with patch.object(archive_reader, "MAX_PERIOD_SWEEPS", 20):
                return self.cli("За период записано 30 свипов, это больше 20; разделите период ключами --from и "
                                "--until или укажите один поток ключом --stream", *options, "--output", out)

        def unscheduled():
            """A sweep of the session that has no ordinal of arrival: its own archive, damaged for good."""
            broken = Archive(self.root / "unscheduled")
            self.addCleanup(broken.store.close)
            with broken.store._connection:
                broken.store._connection.execute("DELETE FROM sweep_ingestion WHERE sweep_id = 'sweep-003'")
            return self.library(broken.path)

        def existing():
            message = self.cli(f"Не записываю: {written} уже существует; существующие файлы не заменяются",
                               *options, "--output", str(written))
            self.assertEqual(written.read_text(encoding="utf-8"), "")
            return message.replace(str(written), "…")

        cases = [
            (lambda: self.cli("Нужен --output: файл результата", *options), same),
            (lambda: self.cli("Для относительного порога нужны --session", "--output", out), same),
            (lambda: self.at_(CARRIED, self.archive, str(self.artifact), "--window-points", "5", "--output", out), same),
            (lambda: self.cli("С ключом --list другие ключи не задаются", "--list", "--json"), same),
            (lambda: self.cli("Окно задаётся целым числом точек", *options[:2], "--window-points", "четыре",
                              "--output", out), same),
            (lambda: self.cli(WINDOW_MESSAGE, *options[:2], "--window-points", "4", "--output", out), same),
            (lambda: self.cli("Запас задаётся одним числом в dB", *options, "--margin-db", "шесть", "--output", out), same),
            (lambda: self.cli(MARGIN_MESSAGE, *options, "--margin-db", "121", "--output", out), same),
            (lambda: self.cli("Некорректное время начала периода: сейчас", *options, "--from", "сейчас", "--output", out),
             dotted("сейчас")),
            (lambda: self.cli("Некорректное время конца периода: потом", *options, "--until", "потом", "--output", out),
             dotted("потом")),
            (lambda: self.cli("Конец периода должен быть позже начала", *options, "--from", at(20), "--until", at(12),
                              "--output", out), same),
            (system_text, same),
            (lambda: self.at_("Архив не открывается для чтения: unable to open database file", missing, "--list"),
             dotted("unable to open database file")),
            (lambda: self.assertEqual(self.library(empty), NOT_ARCHIVE) or NOT_ARCHIVE, same),
            (lambda: self.assertEqual(self.library(old.path), NO_ORDER) or NO_ORDER, same),
            (unscheduled, same),
            (too_many, lambda message: message.replace("30 свипов, это больше 20", "N свипов, это больше 500 000")),
            (lambda: self.cli('Сеанс "missing" не найден в архиве', "--session", "missing", "--output", out),
             dotted("missing")),
            (lambda: self.cli('В потоке "missing" нет свипов', *options, "--stream", "missing", "--output", out),
             dotted("missing")),
            (lambda: self.cli(f'В потоке "stream" за период с {at(60)} нет свипов', *options, "--stream", "stream",
                              "--from", at(60), "--output", out), dotted("stream", at(60))),
            (lambda: self.cli(f'В потоке "stream" за период с {at(60)} по {at(70)} нет свипов', *options, "--stream",
                              "stream", "--from", at(60), "--until", at(70), "--output", out),
             dotted("stream", at(60), at(70))),
            (lambda: self.cli(f'В сеансе "session" за период до {at(0)} нет свипов', *options, "--until", at(0),
                              "--output", out), dotted("session", at(0))),
            (lambda: self.assertEqual(self.library(second.path), SEVERAL_STREAMS.format(streams="2 потока"))
             or SEVERAL_STREAMS.format(streams="2 потока"), lambda message: message.replace("2 потока", "N потоков")),
            (lambda: self.at_(UNFIT.format(sweep='"sweep-001"', reason="Для адаптивного порога нужны хотя бы 3 точки"),
                              thin.path, "--session", "session", "--window-points", "5", "--output", out),
             dotted("sweep-001")),
            (lambda: self.assertEqual(damaged("levels_json", "[-50,-50]"), DAMAGED_SWEEP.format(sweep='"sweep-003"'))
             or DAMAGED_SWEEP.format(sweep='"sweep-003"'), dotted("sweep-003")),
            (lambda: self.at_("Нужен артефакт относительного порога", self.archive, str(wrong), "--output", out), same),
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
