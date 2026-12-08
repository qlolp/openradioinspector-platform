"""Journal of a session archive: synthetic recordings only, no hardware."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import journal_export, period_export
from radioinspector.archive_reader import (
    DAMAGED_EVENT, DAMAGED_SWEEP, EVENTS_CAP, JOURNAL_CAP, NOT_ARCHIVE, NO_JOURNAL, NO_ORDER, SEVERAL_STREAMS,
    ArchiveReader,
)
from radioinspector.contracts import DeviceStream, MonitoringSession, SessionEvent, Sweep, format_time, to_primitive
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.period_conclusion import build_period
from radioinspector.report_text import percent_text
from radioinspector.session_journal import (
    BREAK_FACTOR, CAUSE_TEXT, COUNTS_TEXT, ETHER_TEXT, MAX_LARGEST_BREAKS, MAX_SHOWN_EVENTS, MAX_SHOWN_IN_BREAK,
    METHOD, OPTION_TEXT, RULE_TEXT, SELECTION_TEXT, build_journal, event_text, gap_microseconds, render_journal,
)
from radioinspector.journal_export import FORMAT, export_json, export_text, from_archive, main, parse_gap
from radioinspector.session_store import SQLiteSessionStore
from tests.test_period_conclusion import ROOT, at, dump, entries, session_of, spaced, sweep

BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
# The payload of an event of the life of the session, as the session service writes it; the time of creation is
# fixed, so that the digest of the journal of the example reads the same again.
BODY = {"session": to_primitive(MonitoringSession(
    name="Смена", id="session", created_at=BASE, streams=(
        DeviceStream(session_id="session", device="tinySA Ultra", role="spectrum_analyzer", level_unit="dBm",
                     id="stream"),)))}
STARTS = [number if number < 6 else number + 10 for number in range(12)]
EXAMPLE = """Журнал сеанса по архиву

Описывает события сеанса и непрерывность записи потока по архиву сеанса. Это не заключение о том, что было в эфире.

Условия. Сеанс "session", поток "stream". Период не ограничен: входят все свипы потока, записанные в архив. Запись потока: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:21.500000Z, 21.5 с: 12 свипов. Медианный цикл записи 1 с; разрыв — промежуток между свипами длиннее 3 с (3 медианных цикла). Учитываются события сеанса с порядковым номером не больше 17 и свипы, поступившие в архив с порядковым номером не больше 12.

События сеанса за период (5 событий):
- 2026-12-07T08:00:00Z (№1): сеанс создан.
- 2026-12-07T08:00:00Z (№2): сеанс запущен.
- 2026-12-07T08:00:05.500000Z (№9): поток "stream": состояние прибора — ошибка.
- 2026-12-07T08:00:15.500000Z (№10): поток "stream": состояние прибора — работает.
- 2026-12-07T08:00:21.500000Z (№17): сеанс остановлен.
События других типов за период: sweep.received — 12. Они не перечисляются: событие sweep.received — это сам свип, остальные типы журнал только считает.

Непрерывность записи. Разрыв длиннее 3 с: 1; на него приходится 10.5 с из 21.5 с записи (48.84 %).
- с 2026-12-07T08:00:05.500000Z по 2026-12-07T08:00:16Z (10.5 с) между свипами "sweep-005" и "sweep-006"; события сеанса за это время: №9 — поток "stream": состояние прибора — ошибка; №10 — поток "stream": состояние прибора — работает.

Что этим не доказано.
- Журнал относится к событиям и свипам, записанным в архив к моменту чтения.
- Журнал описывает запись, а не эфир: что происходило в эфире во время разрыва, по нему не определяется.
- Разрыв — не обязательно потеря данных: поток могли остановить или перестроить; журнал показывает только то, что служба сеанса записала в архив.
- Порог разрыва посчитан по медианному циклу записи, а не по модели прибора: пропуски не длиннее порога разрывом не считаются.
Источник: архив сеанса, 12 свипов и 17 событий, SHA-256 записи: 3350465eaff7d5665603eed286148a6fbf6534f772857028d329810fd668a67b, SHA-256 журнала: 61ffb6b07834cf3dd8ed610458fcc6d73be301662dce63ed31e61d2b9501fe94.
"""



def run(argv):
    """The journal command with its arguments as given, its output and its error text."""
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        return main(argv), out.getvalue(), err.getvalue()


def event(sequence, kind, seconds, state=None, stream="stream"):
    """An event of the journal as the reader yields it, ``seconds`` after BASE."""
    entry = {"sequence": sequence, "event_type": kind, "occurred_at": at(seconds)}
    if kind == "device.state":
        entry.update(stream_id=stream, state=state)
    return entry


def states(*changes):
    """device.state events of the stream for (sequence, seconds, state)."""
    return [event(sequence, "device.state", seconds, state) for sequence, seconds, state in changes]


def stored(sequence, kind, seconds, payload=None, session="session"):
    """The same event as an object the store of the core keeps."""
    return SessionEvent(sequence, kind, BASE + timedelta(seconds=seconds), session,
                        payload if payload is not None else BODY)


class Journal:
    """A session archive with sweeps and a journal, written through the store of the core."""

    def __init__(self, root, streams=("stream",), compact=False):
        self.path = Path(root) / "archive.sqlite"
        self.store = SQLiteSessionStore(str(self.path), compact_sweep_events=compact)
        self.store.save_session(session_of(*streams))

    def read(self, **options):
        """The journal of the whole record, or of the period the options name."""
        return from_archive(str(self.path), session_id="session", **options)["journal"]


def write_example(store):
    """The archive of the document: six sweeps, a failure of the device, ten seconds, six sweeps."""
    record = [sweep(number, (STARTS[number], 0), (STARTS[number], 500), [-95.0, -96.0, -97.0],
                    settings={"adapter": "simulator", "rbw_hz": 10_000}) for number in range(12)]

    def arrived(sweeps, first):
        return [stored(sequence, "sweep.received", STARTS[int(source.id[-3:])], {"sweep_id": source.id})
                for sequence, source in zip(range(first, first + len(sweeps)), sweeps)]

    store.append_event(stored(1, "session.created", 0))
    store.append_event(stored(2, "session.started", 0))
    store.record_sweeps(record[:6], events=arrived(record[:6], 3))
    store.append_event(stored(9, "device.state", 5.5, {"stream_id": "stream", "state": "error"}))
    store.append_event(stored(10, "device.state", 15.5, {"stream_id": "stream", "state": "running"}))
    store.record_sweeps(record[6:], events=arrived(record[6:], 11))
    store.append_event(stored(17, "session.stopped", 21.5))


def conclude(sweeps, events=(), counts="arrivals", boundary=12, sweeps_boundary=12, **options):
    """The journal over sweeps given without an archive and over the events given beside them.

    Without ``counts`` every sweep has its event of arrival; ``counts={}`` leaves the record without a journal.
    """
    counts = {"sweep.received": len(sweeps)} if counts == "arrivals" else dict(counts)
    return build_journal(entries(sweeps), {"events": list(events), "counts": counts, "total": sum(counts.values()),
                                           "sha256": "0" * 64}, boundary=boundary, sweeps_boundary=sweeps_boundary,
                        **options)


def broken(idle=3.5):
    """Ten sweeps a second apart with one interval of ``idle`` seconds after the fifth."""
    return spaced([0.5] * 4 + [idle] + [0.5] * 4)


def micro(number, start, length=0):
    """A sweep of whole microseconds that starts ``start`` microseconds after BASE."""
    return Sweep(id=f"sweep-{number:03d}", session_id="session", stream_id="stream", interval={
        "started_at": format_time(BASE + timedelta(microseconds=start)),
        "ended_at": format_time(BASE + timedelta(microseconds=start + length))},
        frequencies_hz=[100_000_000, 100_100_000], levels=[-95.0, -96.0], level_unit="dBm",
        settings={"adapter": "simulator"})


def codes(journal):
    return [entry["code"] for entry in journal["not_established"]]


def noise():
    """Twelve sweeps a second apart, the seventh twenty seconds late."""
    return [sweep(number, (number + (20 if number >= 7 else 0), 0), (number + (20 if number >= 7 else 0), 500),
                  [-95.0, -96.0, -97.0]) for number in range(12)]


FORBIDDEN = ("гарантирован", "устройств нет", "отсутствуют устройства", "безопасн", " p = ", "p=")


class BuilderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_one_record_without_breaks(self):
        journal = conclude(spaced([0, 0, 0]), counts={"sweep.received": 4})
        self.assertEqual(sorted(journal),
                         ["breaks", "conditions", "counts", "events", "method", "not_established", "source"])
        self.assertEqual(journal["method"], METHOD)
        self.assertEqual((journal["breaks"]["count"], journal["breaks"]["total_seconds"], journal["breaks"]["share"]),
                         (0, 0.0, 0.0))
        self.assertEqual(journal["breaks"]["largest"], [])
        conditions = journal["conditions"]
        self.assertEqual((conditions["median_cycle_seconds"], conditions["break_threshold_seconds"],
                          conditions["threshold_from"], conditions["events"], conditions["listed_events"]),
                         (0.5, 1.5, "median_cycle", 4, 0))
        self.assertEqual(codes(journal), ["selection", "ether", "rule"])
        text = render_journal(journal)
        self.assertIn("Непрерывность записи. Разрывов нет: каждый следующий свип начался не позднее чем через 1.5 с "
                      "после конца предыдущего.", text)
        self.assertIn(f"Медианный цикл записи 0.5 с; разрыв — промежуток между свипами длиннее 1.5 с "
                      f"({BREAK_FACTOR} медианных цикла).", text)
        self.assertIn(f"- {SELECTION_TEXT}", text)
        self.assertIn(f"- {ETHER_TEXT}", text)
        self.assertIn(f"- {RULE_TEXT}", text)
        self.assertEqual((journal["source"]["sweeps"], journal["source"]["events"], journal["source"]["journal_sha256"]),
                         (4, 4, "0" * 64))

    def test_a_break_is_an_idle_interval_longer_than_three_median_cycles(self):
        # Two missed sweeps leave 2.5 s of idle time: under the rule of three cycles it is no break ...
        self.assertEqual(conclude(broken(2.5))["breaks"]["count"], 0)
        # ... three missed sweeps leave 3.5 s: a break, with the events inside it, both ends included.
        journal = conclude(broken(), states((9, 4.5, "error"), (10, 8, "running")))
        breaks = journal["breaks"]
        self.assertEqual((breaks["count"], breaks["total_seconds"]), (1, 3.5))
        self.assertEqual(percent_text(breaks["share"]), percent_text(3.5 / 12.5))
        self.assertEqual([(entry["after_sweep_id"], entry["before_sweep_id"], entry["from"], entry["until"],
                           entry["seconds"]) for entry in breaks["largest"]],
                         [("sweep-004", "sweep-005", at(4, 500), at(8), 3.5)])
        self.assertEqual([entry["sequence"] for entry in breaks["largest"][0]["events"]], [9, 10])
        self.assertEqual(codes(journal), ["selection", "ether", "cause", "rule"])
        text = render_journal(journal)
        self.assertIn("Непрерывность записи. Разрыв длиннее 3 с: 1; на него приходится 3.5 с из 12.5 с записи "
                      f"({percent_text(3.5 / 12.5)}).", text)
        self.assertIn(f'- с {at(4, 500)} по {at(8)} (3.5 с) между свипами "sweep-004" и "sweep-005"; события сеанса '
                      'за это время: №9 — поток "stream": состояние прибора — ошибка; №10 — поток "stream": '
                      'состояние прибора — работает.', text)
        self.assertIn(f"- {CAUSE_TEXT}", text)
        # A break without a journal event says so.
        self.assertIn('; событий сеанса за это время в журнале нет.', render_journal(conclude(broken())))

    def test_the_longest_five_breaks_are_listed_and_all_are_counted(self):
        idle = [0.5, 2, 0.5, 3, 0.5, 2, 0.5, 5, 0.5, 1.5, 0.5, 7, 0.5, 2]
        journal = conclude(spaced(idle), max_gap_seconds=1)
        breaks = journal["breaks"]
        self.assertEqual((breaks["count"], breaks["total_seconds"]), (7, 22.5))
        # The longest first; among equals the earlier one. The two last equal breaks of 2 s are not listed.
        self.assertEqual([(entry["after_sweep_id"], entry["seconds"]) for entry in breaks["largest"]],
                         [("sweep-011", 7), ("sweep-007", 5), ("sweep-003", 3), ("sweep-001", 2), ("sweep-005", 2)])
        self.assertEqual(len(breaks["largest"]), MAX_LARGEST_BREAKS)
        text = render_journal(journal)
        # Fifteen sweeps half a second long, the seven breaks and seven short intervals: 33.5 s in all.
        self.assertEqual(journal["conditions"]["duration_seconds"], 33.5)
        self.assertIn("Непрерывность записи. Разрывов длиннее 1 с: 7; на них приходится 22.5 с из 33.5 с записи "
                      f"({percent_text(22.5 / 33.5)}). Наибольшие (5):", text)
        self.assertEqual(text.count("\n- с "), MAX_LARGEST_BREAKS)
        # The rule of a person replaces the rule of the record.
        self.assertEqual((journal["conditions"]["threshold_from"], journal["conditions"]["break_threshold_seconds"]),
                         ("option", 1.0))
        self.assertEqual(codes(journal), ["selection", "ether", "cause", "rule"])
        self.assertIn(f"- {OPTION_TEXT}", text)
        self.assertNotIn(RULE_TEXT, text)

    def test_the_events_inside_a_break_are_found_by_their_time(self):
        events = [event(30, "session.started", 6), event(31, "device.state", 1, "error"), event(32, "session.stopped", 7.6)]
        journal = conclude(broken(), events, max_gap_seconds=3)
        # The event of the first second lies before the break; the one numbered last, with an earlier time, lies inside.
        self.assertEqual([entry["sequence"] for entry in journal["breaks"]["largest"][0]["events"]], [30, 32])

    def test_the_rule_of_a_person_and_events_of_other_streams(self):
        journal = conclude(broken(), max_gap_seconds=4)
        self.assertEqual(journal["breaks"]["count"], 0)
        text = render_journal(journal)
        self.assertIn("Разрыв — промежуток между свипами длиннее 4 с (ключ --max-gap).", text)
        self.assertIn("Непрерывность записи. Разрывов нет: каждый следующий свип начался не позднее чем через 4 с "
                      "после конца предыдущего.", text)
        # An event of another stream is named with its stream; a state the journal does not know is shown as it is.
        other = event(40, "device.state", 1, "hovering", stream="other")
        self.assertEqual(conclude(broken(), [other])["events"], [other])
        self.assertIn(f'- {at(1)} (№40): поток "other": состояние прибора — "hovering".',
                      render_journal(conclude(broken(), [other])))
        self.assertEqual(event_text(event(1, "device.state", 0, "degraded")), 'поток "stream": состояние прибора — работает с ухудшением')
        self.assertEqual(event_text(event(1, "session.created", 0)), "сеанс создан")

    def test_one_sweep_has_no_cycles_and_no_rule(self):
        journal = conclude(spaced([]), max_gap_seconds=2)
        self.assertEqual((journal["conditions"]["sweeps"], journal["conditions"]["median_cycle_seconds"],
                          journal["conditions"]["break_threshold_seconds"], journal["conditions"]["threshold_from"]),
                         (1, None, 2.0, "option"))
        self.assertEqual(conclude(spaced([]))["conditions"]["threshold_from"], "none")
        self.assertEqual(journal["breaks"]["count"], 0)
        self.assertEqual(codes(journal), ["selection", "ether"])
        text = render_journal(journal)
        self.assertIn("В периоде один свип: промежутков между свипами нет, разрывы не оцениваются.", text)
        self.assertIn("Непрерывность записи. В периоде один свип: промежутков между свипами нет.", text)

    def test_a_median_between_two_cycles_and_a_zero_median(self):
        empty = {"events": [], "counts": {}, "total": 0, "sha256": "0" * 64}
        # Cycles of one and two microseconds: the median is one and a half, the rule four and a half.
        journal = build_journal(entries([micro(0, 0), micro(1, 1), micro(2, 3)]), empty, boundary=1, sweeps_boundary=1)
        self.assertEqual(journal["conditions"]["median_cycle_seconds"], 1.5e-6)
        self.assertEqual(journal["conditions"]["break_threshold_seconds"], 4.5e-6)
        # Three cycles of zero make the median zero: then any interval without a sweep is a break.
        journal = build_journal(entries([micro(0, 0), micro(1, 0), micro(2, 0), micro(3, 5_000_000)]), empty,
                                boundary=1, sweeps_boundary=1)
        self.assertEqual((journal["conditions"]["break_threshold_seconds"], journal["breaks"]["count"],
                          journal["breaks"]["total_seconds"]), (0.0, 1, 5.0))

    def test_lists_are_short_and_the_rest_is_counted(self):
        events = [event(number, "session.started", number / 1000) for number in range(1, MAX_SHOWN_EVENTS + 6)]
        sweeps = broken()
        journal = conclude(sweeps, events)
        self.assertEqual((journal["conditions"]["listed_events"], len(journal["events"])), (205, 205))
        text = render_journal(journal)
        self.assertIn("События сеанса за период (205 событий):", text)
        self.assertIn("Ещё 5 событий не показаны; их данные — в артефакте журнала (--json).", text)
        self.assertEqual(sum(line.startswith("- 2026") and "сеанс запущен" in line for line in text.splitlines()),
                         MAX_SHOWN_EVENTS)
        # No more than five events are named inside one break.
        inside = [event(500 + number, "device.state", 5 + number / 10, "error") for number in range(MAX_SHOWN_IN_BREAK + 2)]
        text = render_journal(conclude(sweeps, inside))
        self.assertIn("и ещё 2 события.", text)
        self.assertEqual(text.split("Непрерывность записи.")[1].count("№50"), MAX_SHOWN_IN_BREAK)
        # One event in a break is one event: nothing is hidden.
        self.assertNotIn("и ещё", render_journal(conclude(sweeps, inside[:1])))

    def test_the_count_of_arrivals_is_compared_with_the_count_of_sweeps(self):
        sweeps = spaced([0, 0])
        self.assertNotIn(COUNTS_TEXT, [entry["text"] for entry in conclude(sweeps)["not_established"]])
        self.assertIn(COUNTS_TEXT, [entry["text"] for entry in conclude(sweeps, counts={"sweep.received": 4})["not_established"]])
        # A record without any event of arrival is said apart from the sweeps.
        self.assertIn(COUNTS_TEXT, [entry["text"] for entry in conclude(sweeps, counts={})["not_established"]])
        text = render_journal(conclude(sweeps, counts={"candidate.created": 2, "sweep.received": 3}))
        self.assertIn("События других типов за период: candidate.created — 2, sweep.received — 3. Они не перечисляются: "
                      "событие sweep.received — это сам свип, остальные типы журнал только считает.", text)
        self.assertNotIn("События других типов", render_journal(conclude(sweeps, counts={})))
        self.assertIn("Событий сеанса за период нет.", render_journal(conclude(sweeps)))

    def test_the_gap_rule_takes_one_positive_number(self):
        self.assertIsNone(gap_microseconds(None))
        self.assertEqual((gap_microseconds(2.675), gap_microseconds(1), gap_microseconds(1e-3), gap_microseconds(3)),
                         (2_675_000, 1_000_000, 1_000, 3_000_000))
        for value in (0, -1, float("inf"), float("nan")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Порог разрыва должен быть числом больше нуля"):
                gap_microseconds(value)
        for value in (True, "2", [1]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Порог разрыва задаётся одним числом в секундах"):
                gap_microseconds(value)
        with self.assertRaisesRegex(ValueError, "Порог разрыва должен быть не меньше одной микросекунды"):
            gap_microseconds(1e-9)
        for text in ("abc", "1;2", "-1", "", "1 ", "0x10"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "Порог разрыва задаётся одним числом в секундах"):
                parse_gap(text)
        self.assertEqual((parse_gap("1.5"), parse_gap("1e3"), parse_gap("12")), (1.5, 1000.0, 12.0))

    def test_the_record_is_checked_and_named_by_two_hashes(self):
        sweeps = noise()
        journal = conclude(sweeps, boundary=31, sweeps_boundary=30)
        self.assertEqual(journal["source"], {
            "session_id": "session", "stream_id": "stream", "from": None, "until": None, "boundary": 31,
            "sweeps_boundary": 30, "sweeps": 12, "events": 12, "record_sha256": hashlib.sha256(
                b"".join(source["sha256"] for source in entries(sweeps))).hexdigest(), "journal_sha256": "0" * 64})
        empty = {"events": [], "counts": {}, "total": 0, "sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "Свипы периода должны идти в порядке времени начала"):
            build_journal(list(reversed(entries(sweeps))), empty, boundary=1, sweeps_boundary=1)
        foreign = dict(entries(sweeps)[1], stream_id="other")
        with self.assertRaisesRegex(ValueError, "Свипы периода принадлежат разным сеансам или потокам"):
            build_journal([entries(sweeps)[0], foreign], empty, boundary=1, sweeps_boundary=1)
        for boundary, sweeps_boundary in ((-1, 1), (True, 1), (1, -1), (1, "1")):
            with self.subTest(boundary=boundary, sweeps_boundary=sweeps_boundary), self.assertRaisesRegex(
                    ValueError, "Граница поступления должна быть целым неотрицательным числом"):
                build_journal(entries(sweeps[:1]), empty, boundary=boundary, sweeps_boundary=sweeps_boundary)
        with self.assertRaisesRegex(ValueError, "За период нет свипов: журнал не строится"):
            build_journal([], empty, boundary=0, sweeps_boundary=0)
        # The same twelve sweeps give the journal and the conclusion of the period one hash of the record.
        self.assertEqual(conclude(sweeps, boundary=12, sweeps_boundary=12)["source"]["record_sha256"],
                         build_period(entries(sweeps), -80, [1.0], boundary=12)["source"]["record_sha256"])
        for word in FORBIDDEN:
            self.assertNotIn(word, render_journal(journal))

    def test_the_example_of_the_document_reads_the_same_from_an_archive(self):
        archive = Journal(self.root)
        self.addCleanup(archive.store.close)
        write_example(archive.store)
        text = export_text(str(archive.path), session_id="session")
        self.assertEqual(text, EXAMPLE)
        self.assertIn(EXAMPLE, (ROOT / "docs" / "session-journal.md").read_text(encoding="utf-8"))
        whole = export_text(str(archive.path), session_id="session", max_gap_seconds=12).splitlines()
        only_whole, only_example = set(whole) - set(EXAMPLE.splitlines()), set(EXAMPLE.splitlines()) - set(whole)
        self.assertEqual(only_whole, {
            'Условия. Сеанс "session", поток "stream". Период не ограничен: входят все свипы потока, записанные в '
            'архив. Запись потока: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:21.500000Z, 21.5 с: 12 свипов. Разрыв — '
            'промежуток между свипами длиннее 12 с (ключ --max-gap). Учитываются события сеанса с порядковым номером '
            'не больше 17 и свипы, поступившие в архив с порядковым номером не больше 12.',
            'Непрерывность записи. Разрывов нет: каждый следующий свип начался не позднее чем через 12 с после конца '
            'предыдущего.', '- ' + OPTION_TEXT})
        self.assertEqual(len(only_example), 5)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = Journal(self.root)
        self.addCleanup(self.archive.store.close)
        write_example(self.archive.store)

    def change(self, column, value, sequence):
        """Put a value into one event row; a context manager puts the former value back."""
        return patch_row(self.archive.store, "events", column, value, "sequence", sequence)

    def test_events_are_counted_read_and_digest(self):
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual((reader.journal_boundary("session"), reader.boundary("session")), (17, 12))
            journal = reader.events("session", boundary=17)
        self.assertEqual(journal["counts"], {"device.state": 2, "session.created": 1, "session.started": 1,
                                             "session.stopped": 1, "sweep.received": 12})
        self.assertEqual((journal["total"], len(journal["events"])), (17, 5))
        self.assertEqual([(entry["sequence"], entry["event_type"], entry["occurred_at"]) for entry in journal["events"]],
                         [(1, "session.created", at(0)), (2, "session.started", at(0)), (9, "device.state", at(5.5)),
                          (10, "device.state", at(15.5)), (17, "session.stopped", at(21.5))])
        self.assertEqual(sorted(journal["events"][2]), ["event_type", "occurred_at", "sequence", "state", "stream_id"])
        self.assertEqual(len(journal["sha256"]), 64)
        # The digest covers the number, the type and the time of every event of the period and the payload of
        # the events of the session; the payload of the arrival of a sweep is not read and does not count.
        for column, value, sequence in (("payload_json", '{"stream_id":"stream","state":"failure"}', 9),
                                        ("occurred_at", "2026-12-07T08:00:05.750000Z", 9),
                                        ("occurred_at", "2026-12-07T08:00:00.750000Z", 3)):
            with self.change(column, value, sequence), ArchiveReader(self.archive.path) as reader:
                self.assertNotEqual(reader.events("session", boundary=17)["sha256"], journal["sha256"], (column, sequence))
        with self.change("payload_json", '{"sweep_id":"sweep-000","note":1}', 3), ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.events("session", boundary=17)["sha256"], journal["sha256"])
        self.archive.store.append_event(stored(18, "session.started", 40))
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.events("session", boundary=17)["sha256"], journal["sha256"])

    def test_events_belong_to_the_period_by_their_time(self):
        with ArchiveReader(self.archive.path) as reader:
            inside = reader.events("session", boundary=17, start=at(5.5), until=at(15.5))
            late = reader.events("session", boundary=17, start=at(15.5))
            early = reader.events("session", boundary=17, until=at(5.5))
        # The start bound includes, the end bound does not: the event of 15.5 s is in the open period only.
        self.assertEqual(([entry["sequence"] for entry in inside["events"]], inside["total"]), ([9], 1))
        self.assertEqual(([entry["sequence"] for entry in late["events"]], late["total"]), ([10, 17], 8))
        self.assertEqual(([entry["sequence"] for entry in early["events"]], early["counts"]),
                         ([1, 2], {"session.created": 1, "session.started": 1, "sweep.received": 6}))

    def test_a_late_event_stays_outside_the_recorded_boundary(self):
        self.archive.store.append_event(stored(18, "session.started", 40))
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.journal_boundary("session"), 18)
            self.assertEqual(reader.events("session", boundary=17)["total"], 17)
        self.assertEqual(self.archive.read()["source"]["events"], 18)

    def test_damaged_events_are_refused_by_number(self):
        for column, value, sequence in (("occurred_at", "no-time", 9), ("payload_json", '{"stream_id":"stream"}', 9),
                                        ("payload_json", '{"stream_id":"stream","state":" "}', 9),
                                        ("payload_json", '{"stream_id":5,"state":"error"}', 9),
                                        ("payload_json", "[]", 9), ("payload_json", "no-json", 9),
                                        ("payload_json", "{}", 17), ("payload_json", '{"session":1}', 1)):
            with self.subTest(column=column, value=value, sequence=sequence):
                with self.change(column, value, sequence), self.assertRaises(ValueError) as caught:
                    self.archive.read()
                message = str(caught.exception)
                self.assertEqual(message, DAMAGED_EVENT.format(sequence=sequence))
                self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
        self.assertEqual(self.archive.read()["source"]["events"], 17)

    def test_an_archive_without_a_journal_still_gives_its_period(self):
        old = Journal(self.root / "old")
        self.addCleanup(old.store.close)
        old.store.record_sweeps(noise()[:3], events=[
            stored(number, "sweep.received", number, {"sweep_id": f"sweep-{number:03d}"}) for number in range(1, 4)])
        with old.store._connection:
            old.store._connection.execute("DROP TABLE events")
        with ArchiveReader(old.path) as reader, self.assertRaisesRegex(ValueError, re.escape(NO_JOURNAL)):
            reader.journal_boundary("session")
        for call in (lambda: old.read(), lambda: export_text(str(old.path), session_id="session")):
            with self.assertRaisesRegex(ValueError, NO_JOURNAL):
                call()
        self.assertEqual(period_export.from_archive(str(old.path), session_id="session", threshold_dbm=-80,
                                                   durations_seconds=[1.0])["source"]["sweeps"], 3)

    def test_too_many_events_are_refused(self):
        with patch("radioinspector.archive_reader.MAX_PERIOD_EVENTS", 5), self.assertRaisesRegex(
                ValueError, re.escape(EVENTS_CAP.format(count=6, most="5"))):
            self.archive.read()
        with patch("radioinspector.archive_reader.MAX_JOURNAL_EVENTS", 4), self.assertRaisesRegex(
                ValueError, re.escape(JOURNAL_CAP.format(count=5, most="4"))):
            self.archive.read()

    def test_the_compact_archive_keeps_the_same_journal(self):
        compact = Journal(self.root / "compact", compact=True)
        self.addCleanup(compact.store.close)
        write_example(compact.store)
        self.assertEqual(compact.read(), self.archive.read())

    def test_the_archive_is_read_only(self):
        before = dump(self.archive.path)
        self.assertEqual(export_text(str(self.archive.path), session_id="session"), EXAMPLE)
        self.assertEqual(dump(self.archive.path), before)

    def test_a_session_of_the_service_on_the_simulator_is_journaled(self):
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
            service.set_stream_state(session.id, "stream", "error")
            now[0] += timedelta(seconds=5)
            service.set_stream_state(session.id, "stream", "running")
            for _ in range(3):
                now[0] += timedelta(seconds=1)
                service.ingest_sweep(adapter.poll())
            service.stop_session(session.id)
        finally:
            service.close()
        journal = from_archive(str(self.root / "service.sqlite"), session_id="session")["journal"]
        self.assertEqual([entry["event_type"] for entry in journal["events"]], [
            "session.created", "session.started", "device.state", "device.state", "session.stopped"])
        self.assertEqual([entry["state"] for entry in journal["breaks"]["largest"][0]["events"]], ["error", "running"])
        self.assertEqual((journal["breaks"]["count"], journal["breaks"]["total_seconds"]), (1, 6))
        self.assertEqual(journal["counts"]["sweep.received"], journal["conditions"]["sweeps"])
        text = export_text(str(self.root / "service.sqlite"), session_id="session")
        self.assertIn('состояние прибора — ошибка; №', text)
        self.assertNotIn("События других типов за период: session.", text)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        recording = Journal(self.root)
        self.addCleanup(recording.store.close)
        write_example(recording.store)
        self.archive = str(recording.path)
        self.text = export_text(self.archive, session_id="session")
        self.artifact = export_json(self.archive, session_id="session")

    def call(self, *arguments):
        return run([self.archive, *arguments])

    def test_text_by_default_json_with_the_option_and_the_artifact_reads_back(self):
        target = self.root / "journal.txt"
        code, _, error = self.call("--session", "session", "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), self.text.encode("utf-8"))
        source = json.loads(self.artifact)["data"]["source"]
        self.assertTrue(self.text.endswith("Источник: архив сеанса, 12 свипов и 17 событий, SHA-256 записи: "
                                           + source["record_sha256"] + ", SHA-256 журнала: " + source["journal_sha256"] + ".\n"))
        artifact = self.root / "journal.json"
        code, _, error = self.call("--session", "session", "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), self.artifact)
        payload = json.loads(self.artifact)
        self.assertEqual((payload["format"], payload["format_version"]), (FORMAT, 1))
        self.assertEqual(sorted(payload["data"]), ["journal", "max_gap_seconds", "source"])
        self.assertEqual(payload["data"]["journal"], json.loads(json.dumps(from_archive(self.archive, session_id="session")["journal"])))
        check = self.root / "check.txt"
        code, _, error = self.call(str(artifact), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), target.read_bytes())
        again = self.root / "again.json"
        code, _, error = self.call(str(artifact), "--output", str(again), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), self.artifact)
        # The rule of a person travels with the artifact.
        ruled = self.root / "ruled.json"
        code, _, error = self.call("--session", "session", "--max-gap", "12", "--output", str(ruled), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(ruled.read_text(encoding="utf-8"))["data"]["max_gap_seconds"], 12)
        code, _, error = self.call(str(ruled), "--output", str(self.root / "ruled-check.txt"))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["again.json", "check.txt", "journal.json", "journal.txt", "ruled-check.txt", "ruled.json"])

    def test_the_artifact_is_checked_against_the_archive(self):
        target, spoiled = self.root / "out.txt", self.root / "spoiled.json"
        for change, message in (
                (lambda data: data["journal"]["breaks"].__setitem__("count", 2), "Записанный журнал не совпадает с пересчитанным"),
                (lambda data: data["journal"]["events"].pop(), "Записанный журнал не совпадает с пересчитанным"),
                (lambda data: data["journal"]["not_established"].pop(), "Записанный журнал не совпадает с пересчитанным"),
                (lambda data: data["journal"]["counts"].__setitem__("sweep.received", 11), "Записанный журнал не совпадает с пересчитанным"),
                (lambda data: data.__setitem__("max_gap_seconds", 12), "Записанный журнал не совпадает с пересчитанным"),
                (lambda data: data["source"].__setitem__("record_sha256", "0" * 64), journal_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("journal_sha256", "0" * 64), journal_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("sweeps", 11), journal_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("events", 16), journal_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", 10), journal_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("sweeps_boundary", 6), journal_export.OTHER_SOURCE),
                (lambda data: data["source"].__setitem__("boundary", -1), journal_export.DAMAGED),
                (lambda data: data["source"].__setitem__("boundary", True), journal_export.DAMAGED),
                (lambda data: data["source"].__setitem__("events", -1), journal_export.DAMAGED),
                (lambda data: data["source"].__setitem__("sweeps", 0), journal_export.DAMAGED),
                (lambda data: data["source"].__setitem__("stream_id", ""), journal_export.DAMAGED),
                (lambda data: data["source"].__setitem__("from", 5), journal_export.DAMAGED),
                (lambda data: data["source"].__setitem__("journal_sha256", "zz"), journal_export.DAMAGED),
                (lambda data: data["source"].__setitem__("extra", 1), journal_export.DAMAGED),
                (lambda data: data["source"].pop("until"), journal_export.DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", 0), journal_export.DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", -1), journal_export.DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", "1"), journal_export.DAMAGED),
                (lambda data: data.__setitem__("max_gap_seconds", True), journal_export.DAMAGED),
                (lambda data: data.pop("max_gap_seconds"), journal_export.DAMAGED),
                (lambda data: data.__setitem__("extra", 1), journal_export.DAMAGED),
                (lambda data: data.__setitem__("format_version", 2), journal_export.DAMAGED)):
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
        self.assertEqual((code, error), (2, "Ошибка экспорта: Нужен артефакт журнала сеанса\n"))
        for raw, message in ((b"[]", journal_export.DAMAGED), (b"{}", journal_export.DAMAGED),
                             (b'{"format": 1, "format_version": 1, "data": {}}', "Нужен артефакт журнала сеанса"),
                             (b'{"format": "x", "format_version": 1, "data": {}, "extra": 1}', journal_export.DAMAGED),
                             (b"\xff", "Артефакт должен быть корректным UTF-8"),
                             (b"[", "Артефакт должен быть корректным JSON")):
            with self.subTest(raw=raw):
                spoiled.write_bytes(raw)
                code, _, error = self.call(str(spoiled), "--output", str(target))
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith(f"Ошибка экспорта: {message}"), error)
                self.assertFalse(target.exists())

    def test_options_next_to_an_artifact_and_an_oversized_one_are_refused(self):
        target, artifact = self.root / "out.txt", self.root / "journal.json"
        artifact.write_bytes(self.artifact)
        for option in (("--session", "session"), ("--stream", "stream"), ("--from", at(0)), ("--until", at(1)),
                       ("--max-gap", "1")):
            with self.subTest(option=option):
                code, _, error = self.call(str(artifact), *option, "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {journal_export.CARRIED}\n"))
                self.assertFalse(target.exists())
        oversized = self.root / "big.json"
        oversized.write_bytes(b" " * (2_100_000 + 1))
        code, _, error = self.call(str(oversized), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Файл превышает 2 100 000 байт\n"))
        with patch.object(journal_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaisesRegex(
                ValueError, "JSON превышает 2 100 000 байт; сохраните текст или сузьте период"):
            export_json(self.archive, session_id="session")

    def test_refusals_of_the_command(self):
        target = self.root / "out.txt"
        for option, message in (
                (("--session", "session"), "Нужен --output: файл результата"),
                (("--output", str(target)), "Для журнала сеанса нужен --session"),
                (("--session", "session", "--max-gap", "abc", "--output", str(target)), "Порог разрыва задаётся одним числом в секундах"),
                (("--session", "session", "--max-gap", "0", "--output", str(target)), "Порог разрыва должен быть числом больше нуля"),
                (("--session", "session", "--max-gap", "1e-9", "--output", str(target)), "Порог разрыва должен быть не меньше одной микросекунды"),
                (("--session", "session", "--from", "2026-12-07T09:00:00Z", "--until", "2026-12-07T08:00:00Z",
                  "--output", str(target)), "Конец периода должен быть позже начала"),
                (("--session", "session", "--from", "сейчас", "--output", str(target)), "Некорректное время начала периода: сейчас"),
                (("--session", "session", "--until", "п" * 300, "--output", str(target)),
                 "Некорректное время конца периода: значение не показано, оно длиннее 200 символов"),
                (("--session", "missing", "--output", str(target)), 'Сеанс "missing" не найден в архиве'),
                (("--session", "session", "--stream", "missing", "--output", str(target)), 'В потоке "missing" нет свипов')):
            with self.subTest(option=option):
                code, _, error = self.call(*option)
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        code, _, error = self.call("--session", "session", "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        code, _, error = self.call("--session", "session", "--output", str(target))
        self.assertEqual((code, error), (2, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие "
                                            "файлы не заменяются\n"))
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["out.txt"])

    def test_a_period_by_its_bounds(self):
        target = self.root / "minute.txt"
        code, _, error = self.call("--session", "session", "--from", at(0), "--until", at(6), "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        text = target.read_text(encoding="utf-8")
        self.assertIn(f"Период задан с {at(0)} по {at(6)}.", text)
        self.assertIn("6 свипов. Медианный цикл записи 1 с; разрыв — промежуток между свипами длиннее 3 с "
                      "(3 медианных цикла).", text)
        self.assertIn("События сеанса за период (3 события):", text)
        self.assertNotIn("session.stopped", text)
        self.assertIn("Непрерывность записи. Разрывов нет: каждый следующий свип начался не позднее чем через 3 с "
                      "после конца предыдущего.", text)
        self.assertIn("События других типов за период: sweep.received — 6.", text)
        self.assertIn("12 свипов и 17 событий", self.text)

    def test_list_names_the_sessions_and_streams_of_the_archive(self):
        code, out, error = self.call("--list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(out, 'Сеанс "session": 1 поток, 12 свипов\n  поток "stream": 12 свипов\n')
        for option in (("--session", "session"), ("--max-gap", "1"), ("--output", str(self.root / "x.txt"))):
            with self.subTest(option=option):
                code, out, error = self.call("--list", *option)
                self.assertEqual((code, out, error), (2, "", "Ошибка экспорта: С ключом --list другие ключи не задаются\n"))
        code, out, error = run([str(self.root / "nowhere.txt"), "--list"])
        self.assertEqual((code, out, error),
                         (2, "", "Ошибка экспорта: Архив не открывается для чтения: unable to open database file\n"))

    def test_the_module_runs_as_a_command(self):
        done = subprocess.run([sys.executable, "-m", "radioinspector.journal_export", "--help"], capture_output=True,
                              text=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("Составить журнал сеанса и оценить непрерывность записи", done.stdout)
        for name in ("--list", "--session ID", "--stream ID", "--from TIME", "--until TIME", "--max-gap SECONDS",
                     "--output OUTPUT", "--json"):
            self.assertIn(name, done.stdout)


def patch_row(store, table, column, value, key, identifier):
    """Put ``value`` into one row of the store while the context is open; the former value goes back afterwards."""
    connection = store._connection
    kept = connection.execute(f"SELECT {column} FROM {table} WHERE {key} = ?", (identifier,)).fetchone()[0]

    class Row:
        def __enter__(self):
            with connection:
                connection.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", (value, identifier))

        def __exit__(self, *_exc):
            with connection:
                connection.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", (kept, identifier))

    return Row()


class RefusalTexts(unittest.TestCase):
    """Every refusal of the command: one Russian line of at most 200 characters, and the document names it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.recording = Journal(self.root)
        self.addCleanup(self.recording.store.close)
        write_example(self.recording.store)
        self.archive = str(self.recording.path)
        self.artifact = self.root / "journal.json"
        self.artifact.write_bytes(export_json(self.archive, session_id="session"))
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
            from_archive(str(path or self.archive), **dict({"session_id": "session"}, **options))
        return str(caught.exception)

    def test_every_refusal_is_one_russian_line_and_the_document_names_it(self):
        document = " ".join((ROOT / "docs" / "session-journal.md").read_text(encoding="utf-8").split())

        def same(message):
            return message

        def dotted(*names):
            """The document keeps the name of the sweep, of the event or of the system text, not the value."""
            def replace(message):
                for name in names:
                    message = message.replace(name, "…")
                return message
            return replace

        def change(column, value, sequence):
            return patch_row(self.recording.store, "events", column, value, "sequence", sequence)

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
        for name, edit in (("changed", lambda data: data["journal"]["conditions"].__setitem__("sweeps", 11)),
                           ("foreign", lambda data: data["source"].__setitem__("journal_sha256", "0" * 64))):
            value = json.loads(self.artifact.read_bytes())
            edit(value["data"])
            (self.root / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
        # Two streams in one period; an archive without the journal; an archive of an older schema.
        second = Journal(self.root / "second", streams=("stream", "other"))
        self.addCleanup(second.store.close)
        second.store.record_sweeps(noise()[:2], events=[stored(1, "sweep.received", 0, {"sweep_id": "sweep-000"}),
                                                        stored(2, "sweep.received", 1, {"sweep_id": "sweep-001"})])
        second.store.record_sweeps([sweep(50, (2, 0), (2, 500), [-90.0] * 3, stream="other")],
                                   events=[stored(3, "sweep.received", 2, {"sweep_id": "sweep-050"})])
        old = Journal(self.root / "old")
        self.addCleanup(old.store.close)
        old.store.record_sweeps(noise()[:2], events=[stored(1, "sweep.received", 0, {"sweep_id": "sweep-000"}),
                                                     stored(2, "sweep.received", 1, {"sweep_id": "sweep-001"})])
        with old.store._connection:
            old.store._connection.execute("DROP TABLE sweep_ingestion")
        bare = Journal(self.root / "bare")
        self.addCleanup(bare.store.close)
        bare.store.record_sweeps(noise()[:2], events=[stored(1, "sweep.received", 0, {"sweep_id": "sweep-000"}),
                                                      stored(2, "sweep.received", 1, {"sweep_id": "sweep-001"})])
        with bare.store._connection:
            bare.store._connection.execute("DROP TABLE events")
        missing, nowhere = self.root / "missing.sqlite", str(self.root / "nowhere" / "x.txt")
        out = str(self.target)
        options = ("--session", "session")
        check, needed = self.cli, "Для журнала сеанса нужен "

        def no_sweeps():
            self.assertEqual(self.library(stream_id="stream", start=at(50), until=at(60)),
                             f'В потоке "stream" за период с {at(50)} по {at(60)} нет свипов')
            return 'В потоке "…" … нет свипов'

        def system_text():
            """About a missing output directory the command passes the text of the system."""
            with patch("sys.stderr", io.StringIO()) as errors:
                self.assertEqual(main([self.archive, *options, "--output", nowhere]), 2)
            self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: "), errors.getvalue())
            self.assertNotIn("\n", errors.getvalue().rstrip("\n"))
            return "о отсутствующем каталоге вывода печатается системный текст после «Ошибка экспорта: »"

        def damaged(column, value, sequence, sweep=None):
            """Damage one event or one sweep, read the refusal it causes, and put the row back."""
            if sweep is None:
                context = change(column, value, sequence)
            else:
                context = patch_row(self.recording.store, "sweeps", column, value, "id", sweep)
            with context:
                return self.library()

        def capped():
            with patch("radioinspector.archive_reader.MAX_PERIOD_EVENTS", 5):
                message = self.library()
            self.assertEqual(message, "За период записано 6 событий, это больше 5; сузьте период ключами --from и --until")
            return message.replace("6 событий, это больше 5", "N событий, это больше 1 000 000")

        def journal_capped():
            with patch("radioinspector.archive_reader.MAX_JOURNAL_EVENTS", 4):
                message = self.library()
            return message.replace("5 событий сеанса, это больше 4", "N событий сеанса, это больше 20 000")

        def too_large():
            with patch.object(journal_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
                export_json(self.archive, session_id="session")
            return str(caught.exception)

        def existing():
            message = self.cli(f"Не записываю: {written} уже существует; существующие файлы не заменяются",
                               *options, "--output", str(written))
            self.assertEqual(written.read_text(encoding="utf-8"), "")
            return message.replace(str(written), "…")

        cases = [
            (lambda: check("Нужен --output: файл результата", *options), same),
            (lambda: check(needed + "--session", "--output", out), same),
            (lambda: self.at_(journal_export.CARRIED, self.archive, str(self.artifact), "--max-gap", "1", "--output", out), same),
            (lambda: check("С ключом --list другие ключи не задаются", "--list", "--json"), same),
            (lambda: check("Порог разрыва задаётся одним числом в секундах", *options, "--max-gap", "1;2", "--output", out), same),
            (lambda: check("Порог разрыва должен быть числом больше нуля", *options, "--max-gap", "0", "--output", out), same),
            (lambda: check("Порог разрыва должен быть не меньше одной микросекунды", *options, "--max-gap", "1e-9",
                           "--output", out), same),
            (lambda: check("Некорректное время начала периода: сейчас", *options, "--from", "сейчас", "--output", out),
             dotted("сейчас")),
            (lambda: check("Некорректное время конца периода: потом", *options, "--until", "потом", "--output", out),
             dotted("потом")),
            (lambda: check("Конец периода должен быть позже начала", *options, "--from", at(5), "--until", at(4),
                           "--output", out), same),
            (system_text, same),
            (lambda: self.at_("Архив не открывается для чтения: unable to open database file", missing, "--list"),
             dotted("unable to open database file")),
            (lambda: self.assertEqual(self.library(empty), NOT_ARCHIVE) or NOT_ARCHIVE, same),
            (lambda: self.assertEqual(self.library(old.path), NO_ORDER) or NO_ORDER, same),
            (lambda: self.assertEqual(self.library(bare.path), NO_JOURNAL) or NO_JOURNAL, same),
            (lambda: check('Сеанс "missing" не найден в архиве', "--session", "missing", "--output", out), dotted("missing")),
            (lambda: check('В потоке "missing" нет свипов', *options, "--stream", "missing", "--output", out),
             lambda message: 'В потоке "…" … нет свипов'),
            (no_sweeps, same),
            (lambda: self.assertEqual(self.library(second.path), SEVERAL_STREAMS.format(streams="2 потока"))
             or SEVERAL_STREAMS.format(streams="2 потока"), lambda message: message.replace("2 потока", "N потоков")),
            (capped, same),
            (journal_capped, same),
            (lambda: self.assertEqual(damaged("occurred_at", "no-time", 9), DAMAGED_EVENT.format(sequence=9))
             or DAMAGED_EVENT.format(sequence=9), dotted("9")),
            (lambda: self.assertEqual(damaged("levels_json", "[-50,-50]", 9, sweep="sweep-003"),
                                      DAMAGED_SWEEP.format(sweep='"sweep-003"'))
             or DAMAGED_SWEEP.format(sweep='"sweep-003"'), dotted("sweep-003")),
            (lambda: self.at_("Нужен артефакт журнала сеанса", self.archive, str(wrong), "--output", out), same),
            (lambda: self.at_(journal_export.DAMAGED, self.archive, str(spoiled), "--output", out), same),
            (lambda: self.at_("Файл превышает 2 100 000 байт", self.archive, str(big), "--output", out), same),
            (lambda: self.at_(journal_export.OTHER_SOURCE, self.archive, str(foreign), "--output", out), same),
            (lambda: self.at_("Записанный журнал не совпадает с пересчитанным", self.archive, str(changed), "--output", out),
             same),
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
