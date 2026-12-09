"""Dossier of a candidate frequency over a session archive: synthetic recordings only, no hardware."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import candidate_dossier, dossier_export
from radioinspector.archive_reader import DAMAGED_SWEEP, NOT_ARCHIVE, NO_ORDER, SEVERAL_STREAMS, ArchiveReader
from radioinspector.candidate_dossier import (
    BREAKS_TEXT, EPISODE_DURATION_TEXT, FREQUENCY_TEXT, METHOD, NO_THRESHOLD, SETTINGS_TEXT, UNCOVERED, WIDTH_TEXT,
    build_dossier, frequency_value, render_dossier,
)
from radioinspector.contracts import DeviceStream, MonitoringSession, SessionEvent
from radioinspector.dossier_export import (
    CARRIED, DAMAGED, FORMAT, OTHER_SOURCE, export_json, export_text, from_archive, main, parse_frequency,
)
from radioinspector.observation_conclusion import IDENTIFICATION_TEXT, level_limits
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.period_conclusion import EDGES_TEXT, SELECTION_TEXT, build_period
from radioinspector.session_journal import OPTION_TEXT, RULE_TEXT, build_journal
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.sweep_context import MAX_FREQUENCY_HZ
from radioinspector.sweep_settings import same_json
from tests.test_period_conclusion import BASE, FORBIDDEN, ROOT, at, dump, entries, session_of, sweep
from tests.test_session_journal import patch_row

CANDIDATE = 100_000_000
THRESHOLD = -60
GRID = [99_980_000, 99_990_000, 100_000_000, 100_010_000, 100_020_000]
NOISE = [-90.0] * 5
SETTINGS = {"adapter": "simulator", "rbw_hz": 10_000}
# Levels of the sweeps with energy above the candidate of the document, 100 MHz: five sweeps with a signal three
# bins wide at its widest, one sweep alone, one sweep before the break of the record and two after it.
SIGNALS = {
    3: [-90.0, -90.0, -50.0, -90.0, -90.0], 4: [-90.0, -90.0, -45.0, -58.0, -90.0],
    5: [-90.0, -55.0, -40.0, -52.0, -90.0], 6: [-90.0, -90.0, -47.0, -90.0, -90.0],
    7: [-90.0, -90.0, -52.0, -90.0, -90.0], 15: [-90.0, -90.0, -55.0, -90.0, -90.0],
    29: [-90.0, -90.0, -58.0, -90.0, -90.0], 30: [-90.0, -90.0, -44.0, -57.0, -90.0],
    31: [-90.0, -90.0, -49.0, -90.0, -90.0],
}
# Forty sweeps a second apart; after the thirtieth the record has a break of ten seconds.
STARTS = [number if number < 30 else number + 10 for number in range(40)]
EXAMPLE = """Карточка кандидата по архиву сеанса

Описывает одну частоту сетки за период: в скольких свипах её уровень был выше порога, как эти свипы складываются в эпизоды и как эпизоды повторяются. Это не опознание источника.

Условия. Сеанс "session", поток "stream". Период не ограничен: входят все свипы потока, записанные в архив. Свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:49.200000Z, 49.2 с: 40 свипов; учтены свипы, поступившие в архив с порядковым номером не больше 40. Кандидат — частота 100 МГц; порог -60 dBm, регистрируется уровень строго выше него.

Наблюдение частоты. Отсчёт 100 МГц есть в сетке 40 из 40 свипов периода. Медианный цикл записи 1 с.
Разрыв записи — промежуток между свипами длиннее 3 с (3 медианных цикла записи).

По порогу. Уровень на частоте строго выше порога в 9 отсчётах из 40 свипов: 4 эпизода, вместе 5.8 с из 49.2 с записи (11.79 %). Уровень в этих свипах: наименьший -58 dBm, медианный -49 dBm, наибольший -40 dBm (свип "sweep-005").
Эпизоды (4 эпизода), длиннее первыми. 2 эпизода — из одного свипа.
- с 2026-12-07T08:00:03Z по 2026-12-07T08:00:07.200000Z (4.2 с): 5 свипов, от свипа "sweep-003" до "sweep-007"; уровень от -52 до -40 dBm, наибольший в свипе "sweep-005"; ширина 3 частотных отсчёта подряд (от 99.99 МГц до 100.01 МГц), свип "sweep-005".
- с 2026-12-07T08:00:40Z по 2026-12-07T08:00:41.200000Z (1.2 с): 2 свипа, от свипа "sweep-030" до "sweep-031"; уровень от -49 до -44 dBm, наибольший в свипе "sweep-030"; ширина 2 частотных отсчёта подряд (от 100 МГц до 100.01 МГц), свип "sweep-030".
- с 2026-12-07T08:00:15Z по 2026-12-07T08:00:15.200000Z (0.2 с): 1 свип "sweep-015"; уровень -55 dBm; ширина 1 частотный отсчёт подряд (100 МГц), свип "sweep-015".
- с 2026-12-07T08:00:29Z по 2026-12-07T08:00:29.200000Z (0.2 с): 1 свип "sweep-029"; уровень -58 dBm; ширина 1 частотный отсчёт подряд (100 МГц), свип "sweep-029".

Повторение. Интервалы между началами эпизодов (3 интервала): наименьший 11 с, медианный 12 с, наибольший 14 с; отличаются от медианы больше чем на 10 % — 1 из 3.

Что этим не доказано.
- Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.
- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.
- Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с одним порогом и не моделирует приёмник, отношение сигнал/шум и детектор.
- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.
- Оценки даны для одной частоты сетки: время на частоте, скачки частоты и сигналы шире шага сетки не моделировались.
- Превышение порога — не опознание источника: зарегистрированный сигнал может быть и легальным, и сторонним; отождествление здесь не выполняется.
- Длительность эпизода — от начала первого свипа с превышением до конца последнего: передача могла быть короче. Передачи короче промежутка между отсчётами этой частоты могли пройти незамеченными, их число не оценивается.
- Ширина посчитана по отсчётам сетки строго выше того же порога рядом с частотой: уже шага сетки не различается, слабые края и излучение за краями сетки не видны.
- Разрывы записи длиннее 3 с разделяют эпизоды: по обе стороны разрыва могла быть одна передача.
- Порог разрыва посчитан по медианному циклу записи, а не по модели прибора: пропуски не длиннее порога разрывом не считаются.
Источник: архив сеанса, 40 свипов, SHA-256 записи: c299772157cc9b85f651680269d24f329c478351e3c5696bddeeaaf8cfa51918.
"""
OPTIONS = ("--session", "session", "--frequency", "100000000", "--threshold", "-60")
SPOILED = "Записанная карточка не совпадает с пересчитанной"


def run(argv):
    """The dossier command with its arguments as given, its output and its error text."""
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        return main(argv), out.getvalue(), err.getvalue()


def loud(number, levels, start=None, *, grid=GRID, **options):
    """A sweep a fifth of a second long with the given levels; it starts ``start`` seconds after BASE."""
    start = number if start is None else start
    return sweep(number, (start, 0), (start, 200), levels, grid=grid, settings=options.pop("settings", SETTINGS),
                 **options)


def example_sweeps():
    """The sweeps of the document: forty, nine of them above the candidate."""
    return [loud(number, SIGNALS.get(number, NOISE), STARTS[number]) for number in range(40)]


def with_idle(idle):
    """Twelve sweeps a second apart and half a second long, all above the candidate; the record idles after the sixth."""
    return [sweep(number, (number if number < 6 else number + idle - 0.5, 0),
                  (number if number < 6 else number + idle - 0.5, 500), [-50.0, -96.0, -97.0]) for number in range(12)]


def arrivals(record, first=0):
    """The events of the arrival of the sweeps, numbered from ``first`` as the session service numbers them."""
    return [SessionEvent(number + 2, "sweep.received", source.interval.started_at, "session", {"sweep_id": source.id})
            for number, source in enumerate(record, start=first)]


def session_created(moment):
    """The session of the example as created at ``moment``."""
    return MonitoringSession(name="Смена", id="session", created_at=moment, streams=(
        DeviceStream(session_id="session", device="tinySA Ultra", role="spectrum_analyzer", level_unit="dBm",
                     id="stream"),))


def creation_time(recording):
    with recording.store._connection:
        return recording.store._connection.execute("SELECT created_at FROM sessions WHERE id = ?", ("session",)).fetchone()[0]


class Dossier:
    """A session archive written through the store of the core: the example, unless other sweeps are given."""

    def __init__(self, root, record=None, compact=False, streams=("stream",), created_at=None):
        self.path = Path(root) / "archive.sqlite"
        self.store = SQLiteSessionStore(str(self.path), compact_sweep_events=compact)
        if created_at is None:
            self.store.save_session(session_of(*streams))
        else:
            self.store.save_session(session_created(created_at))
        self.write(example_sweeps() if record is None else list(record))

    def write(self, record):
        """The sweeps arrive in one transaction with their events of arrival."""
        self.store.record_sweeps(record, events=arrivals(record))

    def read(self, **options):
        """The dossier of the candidate of the document over the whole record, or over the period the options name."""
        return from_archive(str(self.path), **dict({"session_id": "session", "frequency_hz": CANDIDATE,
                                                    "threshold_dbm": THRESHOLD}, **options))["dossier"]


def build(sweeps, **options):
    """The dossier over sweeps given without an archive, for the candidate and the threshold of the document.

    The sweeps are taken as arrived: every one of them, as the reader of an archive at rest sees them.
    """
    options.setdefault("boundary", 40)
    return build_dossier(entries(sweeps), options.pop("frequency_hz", CANDIDATE),
                         options.pop("threshold_dbm", THRESHOLD), **options)


def same_record(left, right):
    """Whether two dossiers agree in everything but the digest of their record: sweeps built without an archive
    carry a made-up digest per sweep."""
    def without(dossier):
        return {**dossier, "source": {key: value for key, value in dossier["source"].items() if key != "record_sha256"}}
    return without(left) == without(right)


def texts(dossier):
    return [entry["text"] for entry in dossier["not_established"]]


def codes(dossier):
    return [entry["code"] for entry in dossier["not_established"]]


class BuilderTests(unittest.TestCase):
    def test_the_example_in_numbers(self):
        dossier = build(example_sweeps())
        conditions = dossier["conditions"]
        self.assertEqual((dossier["method"], conditions["frequency_hz"], conditions["threshold_dbm"],
                          conditions["comparison"]), (METHOD, CANDIDATE, -60.0, "strictly_greater"))
        self.assertEqual((conditions["sweeps"], conditions["covering_sweeps"], conditions["duration_seconds"],
                          conditions["settings_variants"]), (40, 40, 49.2, 1))
        # Thirty-nine cycles: thirty-eight of a second and one of eleven seconds after the break.
        self.assertEqual((conditions["median_cycle_seconds"], conditions["break_threshold_seconds"],
                          conditions["threshold_from"], conditions["breaks"]), (1.0, 3.0, "median_cycle", 1))
        levels = dossier["levels"]
        self.assertEqual((levels["exceeding_sweeps"], levels["min"], levels["median"], levels["max"],
                          levels["max_sweep_id"]), (9, -58.0, -49.0, -40.0, "sweep-005"))
        episodes = dossier["episodes"]
        self.assertEqual({key: episodes[key] for key in ("count", "total_seconds", "single_sweep", "kept")},
                         {"count": 4, "total_seconds": 5.8, "single_sweep": 2, "kept": 4})
        self.assertEqual(episodes["share"], 5.8 / 49.2)
        first, second, third, fourth = episodes["list"]
        self.assertEqual(first, {
            "from": at(3), "until": at(7, 200), "seconds": 4.2, "sweeps": 5, "first_sweep_id": "sweep-003",
            "last_sweep_id": "sweep-007", "min_level": -52.0, "max_level": -40.0, "peak_sweep_id": "sweep-005",
            "width": {"bins": 3, "min_hz": 99_990_000, "max_hz": 100_010_000, "sweep_id": "sweep-005",
                      "reaches_edge": False}})
        self.assertEqual(second, {
            "from": at(40), "until": at(41, 200), "seconds": 1.2, "sweeps": 2, "first_sweep_id": "sweep-030",
            "last_sweep_id": "sweep-031", "min_level": -49.0, "max_level": -44.0, "peak_sweep_id": "sweep-030",
            "width": {"bins": 2, "min_hz": 100_000_000, "max_hz": 100_010_000, "sweep_id": "sweep-030",
                      "reaches_edge": False}})
        self.assertEqual(third, {
            "from": at(15), "until": at(15, 200), "seconds": 0.2, "sweeps": 1, "first_sweep_id": "sweep-015",
            "last_sweep_id": "sweep-015", "min_level": -55.0, "max_level": -55.0, "peak_sweep_id": "sweep-015",
            "width": {"bins": 1, "min_hz": 100_000_000, "max_hz": 100_000_000, "sweep_id": "sweep-015",
                      "reaches_edge": False}})
        # The longest first; among equals the earlier one.
        self.assertEqual((fourth["first_sweep_id"], fourth["seconds"]), ("sweep-029", 0.2))
        # The beginnings are at 3, 15, 29 and 40 seconds: twelve, fourteen and eleven seconds apart.
        self.assertEqual(dossier["schedule"], {"intervals": 3, "min_seconds": 11.0, "median_seconds": 12.0,
                                               "max_seconds": 14.0, "irregular": 1, "tolerance_percent": 10})
        self.assertEqual(sorted(dossier), ["conditions", "episodes", "levels", "method", "not_established",
                                           "schedule", "source"])
        self.assertTrue(same_json(dossier, json.loads(json.dumps(dossier, allow_nan=False))))

    def test_a_break_of_the_record_ends_an_episode(self):
        # Sweeps 29, 30 and 31 all carry an excess; the ten seconds without a record after the 29th make two
        # episodes of them. With the rule of a person, twelve seconds, the break is shorter than the rule: one episode.
        ruled = build(example_sweeps(), max_gap_seconds=12)
        conditions = ruled["conditions"]
        self.assertEqual((conditions["break_threshold_seconds"], conditions["threshold_from"], conditions["breaks"]),
                         (12.0, "option", 0))
        episodes = ruled["episodes"]
        self.assertEqual((episodes["count"], episodes["total_seconds"], episodes["single_sweep"]), (3, 16.6, 1))
        self.assertEqual({key: episodes["list"][0][key] for key in (
            "from", "until", "seconds", "sweeps", "first_sweep_id", "last_sweep_id", "min_level", "max_level")},
            {"from": at(29), "until": at(41, 200), "seconds": 12.2, "sweeps": 3, "first_sweep_id": "sweep-029",
             "last_sweep_id": "sweep-031", "min_level": -58.0, "max_level": -44.0})
        self.assertEqual(episodes["list"][0]["width"]["sweep_id"], "sweep-030")
        self.assertEqual(ruled["schedule"], {"intervals": 2, "min_seconds": 12.0, "median_seconds": 13.0,
                                             "max_seconds": 14.0, "irregular": 0, "tolerance_percent": 10})
        self.assertNotIn("breaks", codes(ruled))
        # The levels and the source are those of the same record whatever the rule.
        plain = build(example_sweeps())
        self.assertEqual((ruled["levels"], ruled["source"]), (plain["levels"], plain["source"]))

    def test_a_break_ends_an_episode_by_the_rule_of_the_journal(self):
        # With a cycle of a second and a sweep of half a second two missed sweeps leave 2.5 seconds without a
        # record and are not a break; three leave 3.5 seconds and are one, as the journal counts them.
        for idle, breaks in ((2.5, 0), (3.5, 1)):
            with self.subTest(idle=idle):
                record = with_idle(idle)
                dossier = build(record)
                journal = build_journal(entries(record), {"events": [], "counts": {}, "total": 0, "sha256": "0" * 64},
                                        boundary=12, sweeps_boundary=12)
                self.assertEqual((journal["breaks"]["count"], journal["conditions"]["break_threshold_seconds"]),
                                 (breaks, 3.0))
                self.assertEqual((dossier["conditions"]["breaks"], dossier["conditions"]["break_threshold_seconds"],
                                  dossier["conditions"]["threshold_from"]), (breaks, 3.0, "median_cycle"))
                self.assertEqual((dossier["episodes"]["count"], dossier["levels"]["exceeding_sweeps"]),
                                 (breaks + 1, 12))
                self.assertEqual([entry["sweeps"] for entry in dossier["episodes"]["list"]],
                                 [12] if not breaks else [6, 6])

    def test_an_episode_ends_at_a_sweep_without_an_excess(self):
        record = example_sweeps()
        record[4] = loud(4, NOISE, 4)
        dossier = build(record)
        # The longest first: three sweeps from the 5th, two from the 30th, then the single ones in the order of the record.
        self.assertEqual([(entry["first_sweep_id"], entry["sweeps"]) for entry in dossier["episodes"]["list"]],
                         [("sweep-005", 3), ("sweep-030", 2), ("sweep-003", 1), ("sweep-015", 1), ("sweep-029", 1)])
        self.assertEqual((dossier["episodes"]["count"], dossier["levels"]["exceeding_sweeps"]), (5, 8))

    def test_a_sweep_without_the_candidate_ends_an_episode_too(self):
        # The grid changes in the middle of an episode: the frequency is not measured, and what was on the air
        # in between is not for the dossier to join.
        record = example_sweeps()[:8]
        record[5] = loud(5, [-90.0, -40.0, -90.0], 5, grid=[433_920_000, 433_930_000, 433_940_000])
        dossier = build(record)
        self.assertEqual((dossier["conditions"]["sweeps"], dossier["conditions"]["covering_sweeps"]), (8, 7))
        self.assertEqual([(entry["first_sweep_id"], entry["sweeps"]) for entry in dossier["episodes"]["list"]],
                         [("sweep-003", 2), ("sweep-006", 2)])
        self.assertIn("в остальных 1 частота не измерялась: их сетка не содержит этого отсчёта", render_dossier(dossier))

    def test_a_frequency_of_no_sweep_is_refused(self):
        with self.assertRaisesRegex(ValueError, re.escape(UNCOVERED.format(frequency=100_105_000))):
            build(example_sweeps(), frequency_hz=100_105_000)

    def test_the_width_is_the_run_around_the_candidate(self):
        # A bin above the threshold that a quiet bin separates from the candidate is not part of the width.
        record = [loud(0, [-50.0, -90.0, -45.0, -90.0, -70.0])]
        self.assertEqual(build(record)["episodes"]["list"][0]["width"],
                         {"bins": 1, "min_hz": CANDIDATE, "max_hz": CANDIDATE, "sweep_id": "sweep-000",
                          "reaches_edge": False})
        self.assertIn('ширина 1 частотный отсчёт подряд (100 МГц), свип "sweep-000".', render_dossier(build(record)))
        # A level exactly at the threshold is not above it.
        self.assertIsNone(build([loud(0, [-90.0, -90.0, -60.0, -90.0, -90.0])])["levels"])

    def test_the_width_at_the_edge_of_the_grid(self):
        for number, levels, low in ((0, [-45.0, -50.0, -90.0, -90.0, -90.0], 0),
                                    (1, [-90.0, -90.0, -90.0, -50.0, -45.0], 3)):
            with self.subTest(number=number):
                dossier = build([loud(number, levels)], frequency_hz=GRID[low if number == 0 else low + 1])
                self.assertEqual(dossier["episodes"]["list"][0]["width"],
                                 {"bins": 2, "min_hz": GRID[low], "max_hz": GRID[low + 1],
                                  "sweep_id": f"sweep-{number:03d}", "reaches_edge": True})
        text = render_dossier(build([loud(0, [-45.0, -50.0, -90.0, -90.0, -90.0])], frequency_hz=GRID[0]))
        self.assertIn('ширина 2 частотных отсчёта подряд (от 99.98 МГц до 99.99 МГц), свип "sweep-000", у края сетки.',
                      text)

    def test_the_first_among_equals_is_named(self):
        # The same level in two sweeps: the first of the record has the peak, and the wider run of equals too.
        record = [loud(0, [-90.0, -90.0, -45.0, -50.0, -90.0]), loud(1, [-90.0, -55.0, -45.0, -90.0, -90.0])]
        dossier = build(record)
        self.assertEqual((dossier["levels"]["max_sweep_id"], dossier["episodes"]["list"][0]["peak_sweep_id"]),
                         ("sweep-000", "sweep-000"))
        self.assertEqual(dossier["episodes"]["list"][0]["width"]["sweep_id"], "sweep-000")

    def test_the_median_of_an_even_count(self):
        dossier = build([loud(0, [-90.0, -90.0, -50.0, -90.0, -90.0]),
                         loud(1, [-90.0, -90.0, -40.0, -90.0, -90.0])])
        self.assertEqual({key: dossier["levels"][key] for key in ("exceeding_sweeps", "min", "median", "max")},
                         {"exceeding_sweeps": 2, "min": -50.0, "median": -45.0, "max": -40.0})
        # The two sweeps follow each other: one episode, and no interval between beginnings.
        self.assertEqual(dossier["episodes"]["single_sweep"], 0)
        self.assertIsNone(dossier["schedule"])

    def test_the_rhythm_is_judged_against_the_median(self):
        # A sweep above the threshold every ten seconds with a quiet one in between, so that each is an episode of
        # its own. Beginnings at 0, 10, 20 and 30 seconds: every interval is ten. One at 31 leaves eleven, a tenth of
        # the median exactly, which is not more than a tenth; one at 32 leaves twelve, which is.
        above, quiet = [-90.0, -90.0, -45.0, -90.0, -90.0], NOISE
        for last, irregular in ((30, 0), (31, 0), (32, 1)):
            with self.subTest(last=last):
                record = [loud(number, above if start in (0, 10, 20, last) else quiet, start)
                          for number, start in enumerate((0, 5, 10, 15, 20, 25, last))]
                dossier = build(record)
                self.assertEqual(dossier["episodes"]["count"], 4)
                schedule = dossier["schedule"]
                self.assertEqual((schedule["intervals"], schedule["median_seconds"], schedule["irregular"]),
                                 (3, 10.0, irregular))

    def test_one_episode_has_no_schedule(self):
        record = [loud(0, [-90.0, -90.0, -45.0, -90.0, -90.0]), loud(1, [-90.0, -90.0, -45.0, -90.0, -90.0])]
        self.assertIsNone(build(record)["schedule"])
        self.assertIn("Повторение. Эпизод один: интервалов между началами эпизодов нет.", render_dossier(build(record)))

    def test_nothing_above_the_threshold(self):
        dossier = build([loud(0, NOISE), loud(1, NOISE)])
        self.assertIsNone(dossier["levels"])
        self.assertEqual(dossier["episodes"], {"count": 0, "total_seconds": 0.0, "share": 0.0, "single_sweep": 0,
                                               "kept": 0, "list": []})
        self.assertIsNone(dossier["schedule"])
        self.assertEqual(codes(dossier), ["selection", "absence", "probability", "missed_transmitter", "one_frequency",
                                          "rule"])
        text = render_dossier(dossier)
        self.assertIn("Уровень на частоте строго выше порога не зарегистрирован: все 2 отсчёта не выше порога. "
                      "Это не означает отсутствия устройств.", text)
        self.assertIn("Эпизодов нет: свипов с превышением порога в периоде не записано.", text)
        self.assertIn("Повторение. Эпизод один: интервалов между началами эпизодов нет.", text)

    def test_only_the_longest_episodes_are_kept(self):
        with patch.object(candidate_dossier, "MAX_KEPT_EPISODES", 2):
            dossier = build(example_sweeps())
        self.assertEqual((dossier["episodes"]["count"], dossier["episodes"]["kept"]), (4, 2))
        self.assertEqual([entry["seconds"] for entry in dossier["episodes"]["list"]], [4.2, 1.2])
        # The counts, the time and the levels are over every episode, kept or not.
        self.assertEqual((dossier["episodes"]["total_seconds"], dossier["episodes"]["single_sweep"],
                          dossier["levels"]["exceeding_sweeps"]), (5.8, 2, 9))
        self.assertEqual(dossier["schedule"]["intervals"], 3)
        self.assertIn("Эпизоды (4; показаны 2 длиннейших, остальные учтены числами).", render_dossier(dossier))

    def test_not_every_kept_episode_is_described(self):
        with patch.object(candidate_dossier, "MAX_SHOWN_EPISODES", 2):
            text = render_dossier(build(example_sweeps()))
        self.assertEqual(text.count("- с 2026"), 2)
        self.assertIn("Ещё 2 эпизода не показаны; их данные — в артефакте карточки (--json).", text)

    def test_settings_variants_are_counted_over_the_sweeps_with_the_candidate(self):
        record = example_sweeps()
        record[10] = loud(10, NOISE, 10, settings={"adapter": "simulator", "rbw_hz": 25_000})
        dossier = build(record)
        self.assertEqual(dossier["conditions"]["settings_variants"], 2)
        self.assertIn(SETTINGS_TEXT.format(variants="2 различных набора"), texts(dossier))
        # A sweep whose grid has no candidate does not bring its settings in.
        record[10] = loud(10, [-90.0] * 3, 10, grid=[433_920_000, 433_930_000, 433_940_000],
                          settings={"adapter": "simulator", "rbw_hz": 25_000})
        self.assertEqual(build(record)["conditions"]["settings_variants"], 1)

    def test_damaged_settings_of_a_sweep_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'Настройки свипа "sweep-000" в архиве некорректны'):
            build([loud(0, NOISE, settings={})])

    def test_the_digest_is_that_of_the_period_conclusion(self):
        record = example_sweeps()
        dossier = build(record, boundary=40)
        period = build_period(entries(record), THRESHOLD, [1.0], boundary=40)
        self.assertEqual(dossier["source"], {
            "session_id": "session", "stream_id": "stream", "from": None, "until": None, "boundary": 40, "sweeps": 40,
            "frequency_hz": CANDIDATE, "record_sha256": period["source"]["record_sha256"]})

    def test_order_owner_and_boundary_are_checked(self):
        record = example_sweeps()[:3]
        with self.assertRaisesRegex(ValueError, "Свипы периода должны идти в порядке времени начала"):
            build([record[1], record[0]])
        with self.assertRaisesRegex(ValueError, "Свипы периода принадлежат разным сеансам или потокам"):
            build([record[0], loud(1, NOISE, stream="other")])
        for boundary in (None, -1, True, "40", 4.0):
            with self.subTest(boundary=boundary), self.assertRaisesRegex(
                    ValueError, "Граница поступления должна быть целым неотрицательным числом"):
                build(record, boundary=boundary)
        with self.assertRaisesRegex(ValueError, "За период нет свипов: карточка не строится"):
            build([])

    def test_frequency_and_threshold_are_checked(self):
        self.assertEqual((frequency_value(0), frequency_value(MAX_FREQUENCY_HZ)), (0, MAX_FREQUENCY_HZ))
        for value in (True, 100.5, "100000000", None, -1, MAX_FREQUENCY_HZ + 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, re.escape(FREQUENCY_TEXT)):
                frequency_value(value)
        self.assertIn("9 007 199 254 740 991", FREQUENCY_TEXT)
        with self.assertRaisesRegex(ValueError, NO_THRESHOLD):
            build(example_sweeps(), threshold_dbm=None)
        for value in (True, "-60", float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Порог должен быть конечным числом dBm"):
                build(example_sweeps(), threshold_dbm=value)
        # The frequency is checked before a single sweep is read.
        with self.assertRaisesRegex(ValueError, "Частота кандидата"):
            build_dossier(iter([]), True, None)

    def test_the_break_option_is_checked_as_in_the_journal(self):
        for value, message in ((True, "Порог разрыва задаётся одним числом в секундах"),
                               ("2", "Порог разрыва задаётся одним числом в секундах"),
                               (0, "Порог разрыва должен быть числом больше нуля"),
                               (-1, "Порог разрыва должен быть числом больше нуля"),
                               (1e-9, "Порог разрыва должен быть не меньше одной микросекунды")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                build(example_sweeps(), max_gap_seconds=value)

    def test_the_bounds_of_the_period_come_into_the_dossier(self):
        # The record begins a second after the period does, and ends 0.8 seconds before the period ends.
        record = example_sweeps()[:32]
        dossier = build(record[2:], start=at(1), until=at(42), boundary=40)
        conditions = dossier["conditions"]
        self.assertEqual((conditions["from"], conditions["until"], conditions["sweeps"], conditions["covering_sweeps"]),
                         (at(1), at(42), 30, 30))
        self.assertEqual((conditions["before_seconds"], conditions["after_seconds"]), (1.0, 0.8))
        self.assertIn({"code": "period_edges", "text": EDGES_TEXT.format(
            edges="до первого свипа 1 с и после последнего 0.8 с")}, dossier["not_established"])
        self.assertEqual(dossier["episodes"]["count"], 4)
        open_ended = build(record, start=at(0))
        self.assertEqual((open_ended["conditions"]["from"], open_ended["conditions"]["until"],
                          open_ended["conditions"]["after_seconds"]), (at(0), None, None))

    def test_a_record_of_one_sweep(self):
        dossier = build([loud(0, [-90.0, -90.0, -45.0, -90.0, -90.0])])
        conditions = dossier["conditions"]
        self.assertEqual((conditions["median_cycle_seconds"], conditions["break_threshold_seconds"],
                          conditions["threshold_from"]), (None, None, "none"))
        self.assertNotIn("rule", codes(dossier))
        self.assertIn("В периоде один свип: промежутков между свипами нет, разрывы записи не оцениваются.",
                      render_dossier(dossier))

    def test_what_the_dossier_does_not_establish_follows_the_record(self):
        self.assertEqual(codes(build(example_sweeps())), [
            "selection", "absence", "probability", "missed_transmitter", "one_frequency", "identification",
            "duration", "width", "breaks", "rule"])
        self.assertEqual(texts(build(example_sweeps())), [
            SELECTION_TEXT, *(entry["text"] for entry in level_limits("с одним порогом")), IDENTIFICATION_TEXT,
            EPISODE_DURATION_TEXT, WIDTH_TEXT,
            BREAKS_TEXT.format(length="3"), RULE_TEXT])
        # The dossier reads the levels: of a window it does not take the words about the intervals.
        self.assertNotIn("только интервалы", " ".join(texts(build(example_sweeps()))))
        ruled = build(example_sweeps(), max_gap_seconds=12)
        self.assertEqual(texts(ruled)[-1], OPTION_TEXT)
        self.assertNotIn("breaks", codes(ruled))
        varied = build([loud(0, [-90.0, -90.0, -45.0, -90.0, -90.0]),
                        loud(1, NOISE, settings={"adapter": "simulator", "rbw_hz": 25_000})])
        self.assertEqual(texts(varied)[-1], SETTINGS_TEXT.format(variants="2 различных набора"))

    def test_the_text_states_no_more_than_the_dossier(self):
        dossier = build(example_sweeps())
        text = render_dossier(dossier)
        for word in FORBIDDEN:
            self.assertNotIn(word, text)
        for line in texts(dossier):
            self.assertIn("- " + line, text)
        self.assertTrue(text.startswith("Карточка кандидата по архиву сеанса\n\n"))
        self.assertIn("Кандидат — частота 100 МГц; порог -60 dBm, регистрируется уровень строго выше него.", text)
        self.assertIn("Наблюдение частоты. Отсчёт 100 МГц есть в сетке 40 из 40 свипов периода. "
                      "Медианный цикл записи 1 с.", text)
        self.assertIn("Разрыв записи — промежуток между свипами длиннее 3 с (3 медианных цикла записи).", text)
        self.assertIn("По порогу. Уровень на частоте строго выше порога в 9 отсчётах из 40 свипов: 4 эпизода, вместе "
                      "5.8 с из 49.2 с записи (11.79 %).", text)
        self.assertIn("Эпизоды (4 эпизода), длиннее первыми. 2 эпизода — из одного свипа.", text)
        self.assertIn(f"- с {at(3)} по {at(7, 200)} (4.2 с): 5 свипов, от свипа \"sweep-003\" до \"sweep-007\"; "
                      "уровень от -52 до -40 dBm, наибольший в свипе \"sweep-005\"; ширина 3 частотных отсчёта "
                      "подряд (от 99.99 МГц до 100.01 МГц), свип \"sweep-005\".", text)
        self.assertIn(f"- с {at(15)} по {at(15, 200)} (0.2 с): 1 свип \"sweep-015\"; уровень -55 dBm; ширина "
                      "1 частотный отсчёт подряд (100 МГц), свип \"sweep-015\".", text)
        self.assertIn("Повторение. Интервалы между началами эпизодов (3 интервала): наименьший 11 с, медианный 12 с, "
                      "наибольший 14 с; отличаются от медианы больше чем на 10 % — 1 из 3.", text)
        ruled = render_dossier(build(example_sweeps(), max_gap_seconds=12))
        self.assertIn("Разрыв записи — промежуток между свипами длиннее 12 с (ключ --max-gap).", ruled)
        self.assertIn("в 9 отсчётах из 40 свипов: 3 эпизода, вместе 16.6 с из 49.2 с записи (33.74 %).", ruled)
        self.assertIn("длиннее первыми. 1 эпизод — из одного свипа.", ruled)
        self.assertIn("наименьший 12 с, медианный 13 с, наибольший 14 с; отличаются от медианы больше чем на 10 % — "
                      "0 из 2.", ruled)

    def test_the_result_shares_nothing_with_the_sweeps(self):
        items = entries(example_sweeps())
        dossier = build_dossier(items, CANDIDATE, THRESHOLD, boundary=40)
        kept = json.dumps(dossier, sort_keys=True)
        items[3]["levels"][2] = -1.0
        items[3]["frequencies_hz"].append(100_100_000)
        self.assertEqual(json.dumps(dossier, sort_keys=True), kept)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = Dossier(self.root)
        self.addCleanup(self.archive.store.close)

    def library(self, path=None, **options):
        return from_archive(str(path or self.archive.path), **dict(
            {"session_id": "session", "frequency_hz": CANDIDATE, "threshold_dbm": THRESHOLD}, **options))

    def test_the_archive_of_the_store_gives_the_dossier_of_the_sweeps(self):
        loaded = self.library()
        self.assertEqual(sorted(loaded), ["dossier", "frequency_hz", "max_gap_seconds", "source", "threshold_dbm"])
        self.assertEqual((loaded["frequency_hz"], loaded["threshold_dbm"], loaded["max_gap_seconds"]),
                         (CANDIDATE, -60.0, None))
        self.assertTrue(same_record(loaded["dossier"], build(example_sweeps())))
        self.assertEqual((loaded["source"]["boundary"], loaded["source"]["sweeps"]), (40, 40))
        self.assertEqual(export_text(str(self.archive.path), session_id="session", frequency_hz=CANDIDATE,
                                     threshold_dbm=THRESHOLD), EXAMPLE)
        self.assertTrue(EXAMPLE.endswith("SHA-256 записи: " + loaded["source"]["record_sha256"] + ".\n"))

    def test_two_archives_of_one_scenario_share_the_digest(self):
        # The sessions were created a month apart; the digest of the record covers the rows of the sweeps alone.
        later = Dossier(self.root / "later", created_at=datetime(2027, 1, 7, 8, tzinfo=timezone.utc))
        self.addCleanup(later.store.close)
        self.assertNotEqual(creation_time(later), creation_time(self.archive))
        self.assertEqual(self.library(later.path)["source"], self.library()["source"])
        self.assertEqual(export_text(str(later.path), session_id="session", frequency_hz=CANDIDATE,
                                     threshold_dbm=THRESHOLD), EXAMPLE)

    def test_the_archive_is_read_only(self):
        before = dump(self.archive.path)
        self.library()
        export_json(str(self.archive.path), session_id="session", frequency_hz=CANDIDATE, threshold_dbm=THRESHOLD)
        self.assertEqual(dump(self.archive.path), before)
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.listings(), [("session", "stream", 40)])

    def test_the_compact_archive_keeps_the_same_dossier(self):
        compact = Dossier(self.root / "compact", compact=True)
        self.addCleanup(compact.store.close)
        self.assertEqual(self.library(compact.path)["dossier"], self.archive.read())

    def test_an_archive_without_a_journal_still_gives_a_dossier(self):
        # The dossier needs the sweeps alone; the journal of the session is not read.
        with self.archive.store._connection:
            self.archive.store._connection.execute("DROP TABLE events")
        self.assertTrue(same_record(self.archive.read(), build(example_sweeps())))

    def test_a_sweep_that_arrived_later_stays_outside_the_recorded_boundary(self):
        raw = export_json(str(self.archive.path), session_id="session", frequency_hz=CANDIDATE, threshold_dbm=THRESHOLD)
        self.archive.store.record_sweeps([loud(40, [-90.0, -90.0, -45.0, -90.0, -90.0], 50)], events=arrivals(
            [loud(40, NOISE, 50)], first=40))
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.boundary("session"), 41)
        self.assertEqual((self.archive.read()["source"]["sweeps"], self.archive.read()["episodes"]["count"]), (41, 5))
        # The artifact of the forty sweeps is checked against the archive as it was, and reads the same again.
        self.assertEqual(export_text(str(self.archive.path), raw), EXAMPLE)
        self.assertEqual(export_json(str(self.archive.path), raw), raw)

    def test_the_period_is_selected_by_the_start_of_a_sweep(self):
        dossier = self.archive.read(start=at(2.5), until=at(16))
        conditions = dossier["conditions"]
        self.assertEqual((conditions["from"], conditions["until"], conditions["sweeps"], conditions["covering_sweeps"]),
                         (at(2.5), at(16), 13, 13))
        # Sweeps 3 to 15: from the 3rd to the 7th above the threshold in a row, then the single sweep 15.
        self.assertEqual((conditions["duration_seconds"], conditions["before_seconds"], conditions["after_seconds"]),
                         (12.2, 0.5, 0.8))
        self.assertEqual([(entry["first_sweep_id"], entry["sweeps"]) for entry in dossier["episodes"]["list"]],
                         [("sweep-003", 5), ("sweep-015", 1)])
        self.assertEqual((conditions["median_cycle_seconds"], conditions["breaks"]), (1.0, 0))
        self.assertEqual(dossier["schedule"], {"intervals": 1, "min_seconds": 12.0, "median_seconds": 12.0,
                                               "max_seconds": 12.0, "irregular": 0, "tolerance_percent": 10})
        self.assertIn("period_edges", codes(dossier))

    def test_a_stream_is_chosen_by_its_key(self):
        second = Dossier(self.root / "second", streams=("stream", "other"))
        self.addCleanup(second.store.close)
        second.store.record_sweeps([loud(50, [-90.0, -90.0, -45.0, -90.0, -90.0], 3, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=3), "session", {"sweep_id": "sweep-050"})])
        with self.assertRaisesRegex(ValueError, re.escape(SEVERAL_STREAMS.format(streams="2 потока"))):
            self.library(second.path)
        dossier = self.library(second.path, stream_id="stream")["dossier"]
        self.assertEqual((dossier["conditions"]["sweeps"], dossier["episodes"]["count"]), (40, 4))
        self.assertEqual(dossier["source"]["stream_id"], "stream")
        other = self.library(second.path, stream_id="other")["dossier"]
        self.assertEqual((other["conditions"]["sweeps"], other["episodes"]["count"]), (1, 1))
        self.assertIn('поток "other".', render_dossier(other))

    def test_a_damaged_sweep_is_refused_by_name(self):
        with patch_row(self.archive.store, "sweeps", "levels_json", "[-50,-50]", "id", "sweep-003"):
            with self.assertRaisesRegex(ValueError, re.escape(DAMAGED_SWEEP.format(sweep='"sweep-003"'))):
                self.archive.read()
        with patch_row(self.archive.store, "sweeps", "settings_json", "{}", "id", "sweep-003"):
            with self.assertRaisesRegex(ValueError, 'Настройки свипа "sweep-003" в архиве некорректны'):
                self.archive.read()
        self.assertEqual(self.archive.read()["episodes"]["count"], 4)

    def test_a_session_of_the_service_on_the_simulator_gives_a_dossier(self):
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
            for _ in range(3):
                now[0] += timedelta(seconds=1)
                service.ingest_sweep(adapter.poll())
            now[0] += timedelta(seconds=5)
            for _ in range(3):
                now[0] += timedelta(seconds=1)
                service.ingest_sweep(adapter.poll())
            service.stop_session(session.id)
        finally:
            service.close()
        path = str(self.root / "service.sqlite")
        # The noise of the simulator is far above the threshold: every sweep carries an excess at the candidate.
        dossier = self.library(path, threshold_dbm=-200)["dossier"]
        self.assertEqual((dossier["conditions"]["sweeps"], dossier["conditions"]["covering_sweeps"]), (6, 6))
        self.assertEqual((dossier["conditions"]["breaks"], dossier["conditions"]["break_threshold_seconds"]), (1, 3.0))
        # Three sweeps, a break of six seconds, three sweeps: two episodes eight seconds apart.
        self.assertEqual([(entry["sweeps"], entry["seconds"]) for entry in dossier["episodes"]["list"]],
                         [(3, 2.0), (3, 2.0)])
        self.assertEqual(dossier["schedule"], {"intervals": 1, "min_seconds": 8.0, "median_seconds": 8.0,
                                               "max_seconds": 8.0, "irregular": 0, "tolerance_percent": 10})
        joined = self.library(path, threshold_dbm=-200, max_gap_seconds=6)["dossier"]
        self.assertEqual((joined["conditions"]["breaks"], joined["episodes"]["count"]), (0, 1))
        self.assertEqual(joined["episodes"]["list"][0]["sweeps"], 6)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        recording = Dossier(self.root)
        self.addCleanup(recording.store.close)
        self.archive = str(recording.path)
        self.text = export_text(self.archive, session_id="session", frequency_hz=CANDIDATE, threshold_dbm=THRESHOLD)
        self.artifact = export_json(self.archive, session_id="session", frequency_hz=CANDIDATE, threshold_dbm=THRESHOLD)

    def call(self, *arguments):
        return run([self.archive, *arguments])

    def library(self, **options):
        return from_archive(self.archive, **dict({"session_id": "session", "frequency_hz": CANDIDATE,
                                                  "threshold_dbm": THRESHOLD}, **options))["dossier"]

    def test_text_by_default_json_with_the_option_and_the_artifact_reads_back(self):
        target = self.root / "dossier.txt"
        code, _, error = self.call(*OPTIONS, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), self.text.encode("utf-8"))
        source = json.loads(self.artifact)["data"]["source"]
        self.assertTrue(self.text.endswith("Источник: архив сеанса, 40 свипов, SHA-256 записи: "
                                           + source["record_sha256"] + ".\n"))
        artifact = self.root / "dossier.json"
        code, _, error = self.call(*OPTIONS, "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), self.artifact)
        payload = json.loads(self.artifact)
        self.assertEqual((payload["format"], payload["format_version"]), (FORMAT, 1))
        self.assertEqual(sorted(payload["data"]), ["dossier", "frequency_hz", "max_gap_seconds", "source",
                                                   "threshold_dbm"])
        self.assertEqual((payload["data"]["frequency_hz"], payload["data"]["threshold_dbm"],
                          payload["data"]["max_gap_seconds"]), (CANDIDATE, -60.0, None))
        self.assertEqual(payload["data"]["dossier"], json.loads(json.dumps(self.library())))
        check = self.root / "check.txt"
        code, _, error = self.call(str(artifact), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), target.read_bytes())
        again = self.root / "again.json"
        code, _, error = self.call(str(artifact), "--output", str(again), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), self.artifact)
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["again.json", "check.txt", "dossier.json", "dossier.txt"])

    def test_the_rule_of_a_person_travels_with_the_artifact(self):
        ruled = self.root / "ruled.json"
        code, _, error = self.call(*OPTIONS, "--max-gap", "12", "--output", str(ruled), "--json")
        self.assertEqual((code, error), (0, ""))
        data = json.loads(ruled.read_text(encoding="utf-8"))["data"]
        self.assertEqual((data["max_gap_seconds"], data["dossier"]["episodes"]["count"]), (12, 3))
        self.assertEqual((data["dossier"]["conditions"]["threshold_from"], data["dossier"]["conditions"]["breaks"]),
                         ("option", 0))
        code, _, error = self.call(str(ruled), "--output", str(self.root / "ruled-check.txt"))
        self.assertEqual((code, error), (0, ""))
        direct = self.root / "ruled.txt"
        code, _, error = self.call(*OPTIONS, "--max-gap", "12", "--output", str(direct))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual((self.root / "ruled-check.txt").read_bytes(), direct.read_bytes())
        self.assertNotEqual(direct.read_bytes(), self.text.encode("utf-8"))

    def test_the_artifact_is_checked_against_the_archive(self):
        target, spoiled = self.root / "out.txt", self.root / "spoiled.json"
        for change, message in (
                (lambda data: data["dossier"]["episodes"].__setitem__("count", 2), SPOILED),
                (lambda data: data["dossier"]["episodes"]["list"].pop(), SPOILED),
                (lambda data: data["dossier"]["episodes"]["list"][0]["width"].__setitem__("bins", 2), SPOILED),
                (lambda data: data["dossier"]["levels"].__setitem__("median", -50.0), SPOILED),
                (lambda data: data["dossier"]["schedule"].__setitem__("irregular", 0), SPOILED),
                (lambda data: data["dossier"]["not_established"].pop(), SPOILED),
                (lambda data: data["dossier"]["conditions"].__setitem__("threshold_from", "option"), SPOILED),
                (lambda data: data.__setitem__("max_gap_seconds", 12), SPOILED),
                (lambda data: (data["source"].__setitem__("frequency_hz", 100_010_000),
                               data.__setitem__("frequency_hz", 100_010_000)), SPOILED),
                (lambda data: data["source"].__setitem__("record_sha256", "0" * 64), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("sweeps", 39), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", 39), OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", -1), DAMAGED),
                (lambda data: data["source"].__setitem__("boundary", True), DAMAGED),
                (lambda data: data["source"].__setitem__("sweeps", 0), DAMAGED),
                (lambda data: data["source"].__setitem__("stream_id", ""), DAMAGED),
                (lambda data: data["source"].__setitem__("from", 5), DAMAGED),
                (lambda data: data["source"].__setitem__("frequency_hz", 100_010_000), DAMAGED),
                (lambda data: data["source"].__setitem__("frequency_hz", 100.5), DAMAGED),
                (lambda data: data["source"].__setitem__("frequency_hz", -1), DAMAGED),
                (lambda data: data.__setitem__("frequency_hz", 100_010_000), DAMAGED),
                (lambda data: data.__setitem__("frequency_hz", True), DAMAGED),
                (lambda data: data.__setitem__("frequency_hz", "100000000"), DAMAGED),
                (lambda data: data.__setitem__("threshold_dbm", "-60"), DAMAGED),
                (lambda data: data.__setitem__("threshold_dbm", None), DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", 0), DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", -1), DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", "1"), DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", True), DAMAGED),
                (lambda data: data.pop("max_gap_seconds"), DAMAGED),
                (lambda data: data.__setitem__("extra", 1), DAMAGED),
                (lambda data: data["source"].__setitem__("record_sha256", "zz"), DAMAGED),
                (lambda data: data["source"].pop("until"), DAMAGED),
                (lambda data: data["source"].__setitem__("extra", 1), DAMAGED),
                (lambda data: data.__setitem__("format_version", 2), DAMAGED)):
            with self.subTest(message=message):
                value = json.loads(self.artifact)
                change(value["data"])
                spoiled.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
                code, _, error = self.call(str(spoiled), "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        value = json.loads(self.artifact)
        value["format"] = "openradioinspector-period-conclusion"
        spoiled.write_text(json.dumps(value), encoding="utf-8")
        code, _, error = self.call(str(spoiled), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Нужен артефакт карточки кандидата\n"))
        for raw, message in ((b"[]", DAMAGED), (b"{}", DAMAGED),
                             (b'{"format": 1, "format_version": 1, "data": {}}', "Нужен артефакт карточки кандидата"),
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
        target, artifact = self.root / "out.txt", self.root / "dossier.json"
        artifact.write_bytes(self.artifact)
        for option in (("--session", "session"), ("--stream", "stream"), ("--from", at(0)), ("--until", at(1)),
                       ("--frequency", "100000000"), ("--threshold", "-60"), ("--max-gap", "1")):
            with self.subTest(option=option):
                code, _, error = self.call(str(artifact), *option, "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {CARRIED}\n"))
                self.assertFalse(target.exists())
        oversized = self.root / "big.json"
        oversized.write_bytes(b" " * (2_100_000 + 1))
        code, _, error = self.call(str(oversized), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Файл превышает 2 100 000 байт\n"))
        with patch.object(dossier_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaisesRegex(
                ValueError, "JSON превышает 2 100 000 байт; сохраните текст или сузьте период"):
            export_json(self.archive, session_id="session", frequency_hz=CANDIDATE, threshold_dbm=THRESHOLD)

    def test_the_frequency_is_a_row_of_digits(self):
        self.assertEqual(parse_frequency("100000000"), CANDIDATE)
        for text in ("100.5", "1e8", "-5", " 100", "100 000 000", "１００", ""):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "Частота задаётся целым числом герц"):
                parse_frequency(text)

    def test_refusals_of_the_command(self):
        target = self.root / "out.txt"
        for option, message in (
                (OPTIONS, "Нужен --output: файл результата"),
                (("--output", str(target)), "Для карточки кандидата нужны --session, --frequency, --threshold"),
                (("--session", "session", "--output", str(target)), "Для карточки кандидата нужны --frequency, --threshold"),
                (("--frequency", "100000000", "--output", str(target)), "Для карточки кандидата нужны --session, --threshold"),
                ((*OPTIONS, "--frequency", "100.5", "--output", str(target)), "Частота задаётся целым числом герц"),
                ((*OPTIONS, "--frequency", "-5", "--output", str(target)), "Частота задаётся целым числом герц"),
                ((*OPTIONS, "--frequency", "99999999999999999999", "--output", str(target)), FREQUENCY_TEXT),
                (("--session", "session", "--frequency", "100000000", "--threshold", "abc", "--output", str(target)),
                 "Порог задаётся одним числом в dBm"),
                (("--session", "session", "--frequency", "100000000", "--threshold", "1e999", "--output", str(target)),
                 "Порог должен быть конечным числом dBm"),
                ((*OPTIONS, "--max-gap", "abc", "--output", str(target)), "Порог разрыва задаётся одним числом в секундах"),
                ((*OPTIONS, "--max-gap", "0", "--output", str(target)), "Порог разрыва должен быть числом больше нуля"),
                ((*OPTIONS, "--max-gap", "1e-9", "--output", str(target)), "Порог разрыва должен быть не меньше одной микросекунды"),
                ((*OPTIONS, "--from", "2026-12-07T09:00:00Z", "--until", "2026-12-07T08:00:00Z", "--output", str(target)),
                 "Конец периода должен быть позже начала"),
                ((*OPTIONS, "--from", "сейчас", "--output", str(target)), "Некорректное время начала периода: сейчас"),
                ((*OPTIONS, "--until", "п" * 300, "--output", str(target)),
                 "Некорректное время конца периода: значение не показано, оно длиннее 200 символов"),
                (("--session", "missing", "--frequency", "100000000", "--threshold", "-60", "--output", str(target)),
                 'Сеанс "missing" не найден в архиве'),
                ((*OPTIONS, "--stream", "missing", "--output", str(target)), 'В потоке "missing" нет свипов'),
                ((*OPTIONS, "--frequency", "100105000", "--output", str(target)), UNCOVERED.format(frequency=100_105_000))):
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

    def test_a_period_by_its_bounds(self):
        # Sweeps 2 to 15: the period begins half a second before the first of them and ends 0.8 seconds after the last.
        target = self.root / "minute.txt"
        code, _, error = self.call(*OPTIONS, "--from", at(1.5), "--until", at(16), "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        text = target.read_text(encoding="utf-8")
        self.assertIn(f"Период задан с {at(1.5)} по {at(16)}.", text)
        self.assertIn(f"Свипы записаны с {at(2)} по {at(15, 200)}, 13.2 с: 14 свипов;", text)
        self.assertIn("Отсчёт 100 МГц есть в сетке 14 из 14 свипов периода.", text)
        self.assertIn("в 6 отсчётах из 14 свипов: 2 эпизода, вместе 4.4 с из 13.2 с записи (33.33 %).", text)
        self.assertIn("Период задан шире записи: до первого свипа 0.5 с и после последнего 0.8 с свипов потока в архиве "
                      "нет, наблюдение в это время не оценивалось.", text)
        self.assertNotIn("- с 2026-12-07T08:00:40Z", text)

    def test_list_names_the_sessions_and_streams_of_the_archive(self):
        code, out, error = self.call("--list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(out, 'Сеанс "session": 1 поток, 40 свипов\n  поток "stream": 40 свипов\n')
        for option in (("--session", "session"), ("--frequency", "100000000"), ("--output", str(self.root / "x.txt"))):
            with self.subTest(option=option):
                code, out, error = self.call("--list", *option)
                self.assertEqual((code, out, error), (2, "", "Ошибка экспорта: С ключом --list другие ключи не задаются\n"))
        code, out, error = run([str(self.root / "nowhere.txt"), "--list"])
        self.assertEqual((code, out, error),
                         (2, "", "Ошибка экспорта: Архив не открывается для чтения: unable to open database file\n"))

    def test_the_module_runs_as_a_command(self):
        done = subprocess.run([sys.executable, "-m", "radioinspector.dossier_export", "--help"], capture_output=True,
                              text=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("Составить карточку кандидата", done.stdout)
        for name in ("--list", "--session ID", "--stream ID", "--from TIME", "--until TIME", "--frequency HZ",
                     "--threshold DBM", "--max-gap SECONDS", "--output OUTPUT", "--json"):
            self.assertIn(name, done.stdout)


class RefusalTexts(unittest.TestCase):
    """Every refusal of the command: one Russian line of at most 200 characters, and the document names it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.recording = Dossier(self.root)
        self.addCleanup(self.recording.store.close)
        self.archive = str(self.recording.path)
        self.artifact = self.root / "dossier.json"
        self.artifact.write_bytes(export_json(self.archive, session_id="session", frequency_hz=CANDIDATE,
                                              threshold_dbm=THRESHOLD))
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
                {"session_id": "session", "frequency_hz": CANDIDATE, "threshold_dbm": THRESHOLD}, **options))
        return str(caught.exception)

    def test_every_refusal_is_one_russian_line_and_the_document_names_it(self):
        document = " ".join((ROOT / "docs" / "candidate-dossier.md").read_text(encoding="utf-8").split())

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
        for name, edit in (("changed", lambda data: data["dossier"]["conditions"].__setitem__("sweeps", 39)),
                           ("foreign", lambda data: data["source"].__setitem__("record_sha256", "0" * 64))):
            value = json.loads(self.artifact.read_bytes())
            edit(value["data"])
            (self.root / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
        # Two streams in one period; an archive without the order of arrival.
        second = Dossier(self.root / "second", streams=("stream", "other"))
        self.addCleanup(second.store.close)
        second.store.record_sweeps([loud(50, NOISE, 40, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=40), "session", {"sweep_id": "sweep-050"})])
        old = Dossier(self.root / "old")
        self.addCleanup(old.store.close)
        with old.store._connection:
            old.store._connection.execute("DROP TABLE sweep_ingestion")
        missing, nowhere = self.root / "missing.sqlite", str(self.root / "nowhere" / "x.txt")
        out = str(self.target)
        options = OPTIONS
        needed = "Для карточки кандидата нужны "

        def no_sweeps():
            self.assertEqual(self.library(stream_id="stream", start=at(60), until=at(70)),
                             f'В потоке "stream" за период с {at(60)} по {at(70)} нет свипов')
            return 'В потоке "…" … нет свипов'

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

        def not_finite():
            with self.assertRaises(ValueError) as caught:
                build(example_sweeps(), threshold_dbm=float("nan"))
            return str(caught.exception)

        def too_large():
            with patch.object(dossier_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
                export_json(self.archive, session_id="session", frequency_hz=CANDIDATE, threshold_dbm=THRESHOLD)
            return str(caught.exception)

        def existing():
            message = self.cli(f"Не записываю: {written} уже существует; существующие файлы не заменяются",
                               *options, "--output", str(written))
            self.assertEqual(written.read_text(encoding="utf-8"), "")
            return message.replace(str(written), "…")

        cases = [
            (lambda: self.cli("Нужен --output: файл результата", *options), same),
            (lambda: self.cli(needed + "--session, --frequency, --threshold", "--output", out), same),
            (lambda: self.cli(needed + "--frequency, --threshold", "--session", "session", "--output", out), same),
            (lambda: self.at_(CARRIED, self.archive, str(self.artifact), "--frequency", "100000000", "--output", out),
             same),
            (lambda: self.cli("С ключом --list другие ключи не задаются", "--list", "--json"), same),
            (lambda: self.cli("Частота задаётся целым числом герц", *options, "--frequency", "100,5",
                              "--output", out), same),
            (lambda: self.assertEqual(self.library(frequency_hz=MAX_FREQUENCY_HZ + 1), FREQUENCY_TEXT) or FREQUENCY_TEXT,
             same),
            (lambda: self.cli("Порог задаётся одним числом в dBm", *options[:4], "--threshold", "выше", "--output", out),
             same),
            (not_finite, same),
            (lambda: self.cli("Порог разрыва задаётся одним числом в секундах", *options, "--max-gap", "1;2",
                              "--output", out), same),
            (lambda: self.cli("Порог разрыва должен быть числом больше нуля", *options, "--max-gap", "0", "--output", out),
             same),
            (lambda: self.cli("Порог разрыва должен быть не меньше одной микросекунды", *options, "--max-gap", "1e-9",
                              "--output", out), same),
            (lambda: self.cli("Некорректное время начала периода: сейчас", *options, "--from", "сейчас", "--output", out),
             dotted("сейчас")),
            (lambda: self.cli("Некорректное время конца периода: потом", *options, "--until", "потом", "--output", out),
             dotted("потом")),
            (lambda: self.cli("Конец периода должен быть позже начала", *options, "--from", at(5), "--until", at(4),
                              "--output", out), same),
            (system_text, same),
            (lambda: self.at_("Архив не открывается для чтения: unable to open database file", missing, "--list"),
             dotted("unable to open database file")),
            (lambda: self.assertEqual(self.library(empty), NOT_ARCHIVE) or NOT_ARCHIVE, same),
            (lambda: self.assertEqual(self.library(old.path), NO_ORDER) or NO_ORDER, same),
            (lambda: self.cli('Сеанс "missing" не найден в архиве', "--session", "missing", "--frequency", "100000000",
                              "--threshold", "-60", "--output", out), dotted("missing")),
            (lambda: self.cli('В потоке "missing" нет свипов', *options, "--stream", "missing", "--output", out),
             lambda message: 'В потоке "…" нет свипов'),
            (no_sweeps, same),
            (lambda: self.assertEqual(self.library(second.path), SEVERAL_STREAMS.format(streams="2 потока"))
             or SEVERAL_STREAMS.format(streams="2 потока"), lambda message: message.replace("2 потока", "N потоков")),
            (lambda: self.assertEqual(self.library(frequency_hz=100_105_000), UNCOVERED.format(frequency=100_105_000))
             or UNCOVERED.format(frequency=100_105_000), dotted("100105000")),
            (lambda: self.assertEqual(damaged("levels_json", "[-50,-50]"), DAMAGED_SWEEP.format(sweep='"sweep-003"'))
             or DAMAGED_SWEEP.format(sweep='"sweep-003"'), dotted("sweep-003")),
            (lambda: self.assertEqual(damaged("settings_json", "{}"), 'Настройки свипа "sweep-003" в архиве некорректны')
             or 'Настройки свипа "sweep-003" в архиве некорректны', dotted("sweep-003")),
            (lambda: self.at_("Нужен артефакт карточки кандидата", self.archive, str(wrong), "--output", out), same),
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
