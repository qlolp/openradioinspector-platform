"""The mask by table over a period of a session archive: synthetic recordings only, no hardware."""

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

from radioinspector import archive_reader, mask_export, mask_period
from radioinspector.archive_reader import DAMAGED_SWEEP, NOT_ARCHIVE, NO_ORDER, SEVERAL_STREAMS, ArchiveReader
from radioinspector.contracts import SessionEvent
from radioinspector.mask_export import (
    CARRIED, DAMAGED, FORMAT, NEED_MASK, OTHER_MASK, OTHER_SOURCE, export_json, export_text, from_archive, main,
    read_mask,
)
from radioinspector.mask_period import (
    CALIBRATION_TEXT, GRID_TEXT, KNOWN_TEXT, METHOD, NOT_MASK, OPERATOR_TEXT, REFERENCE, RUNS_TEXT, SETTINGS_TEXT,
    UNFIT, build_mask, checked_mask, mask_digest, mask_text, render_mask,
)
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.period_conclusion import EDGES_TEXT
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.spectral_mask import calculate_sweep_mask
from radioinspector.sweep_settings import same_json
from tests.test_period_conclusion import BASE, FORBIDDEN, ROOT, at, entries, sweep
from tests.test_relative_period import FLOOR, GRID, OTHER, Archive, levels, record, sweep_of
from tests.test_session_journal import patch_row

EXAMPLE = """Маска по таблице за период по архиву сеанса

Описывает, где за период уровень стоял выше линии маски — пределов, заданных по частотам. Это не заключение об отсутствии устройств.

Условия. Сеанс "session", поток "stream". Период не ограничен: входят все свипы потока, записанные в архив. Свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:29.500000Z, 29.5 с: 30 свипов в 1 участке с постоянной сеткой частот; учтены свипы, поступившие в архив с порядковым номером не больше 30. Порог каждого свипа — линия маски «Тихая низина строго, гребень с допуском — не норматив» из 4 вершин; между вершинами она идёт линейно в dBm; регистрируется уровень строго выше неё.

Участок 1: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:29.500000Z, 29.5 с; диапазон 100 МГц–100.2 МГц, 11 частотных отсчётов, 30 свипов; настройки свипа одинаковы в участке. Линия маски в участке — от -84 до -70 dBm.
Выше маски зарегистрировано 3 отсчёта из 330 (30 свипов × 11 частотных отсчётов) — в 1 частотном отсчёте из 11, 3 области: 100.04 МГц — 3 из 30 (наибольшее превышение 4 dB).

Области выше маски (3 области, 3 отсчёта), широкими первыми.
- свип "sweep-003", участок 1: 100.04 МГц, 1 частотный отсчёт, превышение 4 dB.
- свип "sweep-004", участок 1: 100.04 МГц, 1 частотный отсчёт, превышение 4 dB.
- свип "sweep-005", участок 1: 100.04 МГц, 1 частотный отсчёт, превышение 4 dB.

Зарегистрированное за период. Выше маски зарегистрировано 3 отсчёта из 330 — в 1 частотном отсчёте из 11, 3 области. Наибольшее превышение за период: 4 dB в свипе "sweep-003" на частоте 100.04 МГц, участок 1.

Что этим не доказано.
- Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.
- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.
- Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с линией заданной маски и не моделирует приёмник, отношение сигнал/шум и детектор.
- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.
- Маска задана оператором и не является нормативом: превышение её линии — не нарушение и не доказательство помехи.
- Маска различает частоты, а не владельцев: высокий предел над известной полосой скрывает и сторонний сигнал под ним.
- Пределы маски — абсолютные уровни: они предполагают тот же тракт, антенну и калибровку, при которых маска составлялась.
- Линия маски между вершинами интерполируется в dBm и считается на записанных частотах свипа: границы области — координаты соседних отсчётов, а не измеренная полоса сигнала.
- От свипа к свипу сигнал не прослеживается: время на частоте и скачки частоты не моделировались, область превышения собирается внутри одного свипа.
- Превышение порога — не опознание источника: зарегистрированный сигнал может быть и легальным, и сторонним; отождествление здесь не выполняется.
Источник: архив сеанса, 30 свипов, маска «Тихая низина строго, гребень с допуском — не норматив» — 4 вершины, SHA-256 маски: f1be0161138b13af663791e77a4a6bbfd2ba231bc536e7afcd6762b875e3696d, SHA-256 записи: 684569f95d224ff9bd28c01a9168aceb036febc3a3bd64f0a17b02e2120f5481.
"""
SPOILED = "Записанный период не совпадает с пересчитанным"
BOUNDARY = "Граница поступления должна быть целым неотрицательным числом"
COVERAGE = "Маска должна полностью покрывать частоты свипа без экстраполяции"
VALLEY_FILE = "valley-mask.json"


def mask_options(root):
    """The key of the mask file of the test directory and the session: the command takes a path."""
    return ("--mask", str(root / VALLEY_FILE), "--session", "session")


def mask(*vertices, name="Маска"):
    """The mask by table of the core from its vertices; everything else is what the core requires."""
    return {"format": "openradioinspector-spectral-mask", "format_version": 1, "name": name, "frequency_unit": "Hz",
            "level_unit": "dBm", "interpolation": "linear_dbm",
            "vertices": [{"frequency_hz": frequency, "limit_dbm": level} for frequency, level in vertices]}


# Separate rules for two bands: strict in the quiet valley, permissive on the crest where a known device works.
VALLEY = mask((100_000_000, -84), (100_100_000, -84), (100_120_000, -70), (100_200_000, -70),
              name="Тихая низина строго, гребень с допуском — не норматив")
# One common limit for the whole sweep.
FLAT = mask((100_000_000, -78), (100_200_000, -78), name="Общий предел -78 dBm — не норматив")
HIGH = mask((100_000_000, -60), (100_200_000, -60))
# A line that rises from the valley to the crest: interpolated between its two vertices.
SLOPE = mask((100_000_000, -84), (100_200_000, -70))
# One limit over both grids of the tests with two grids.
BOTH = mask((100_000_000, -84), (100_200_000, -84), (433_920_000, -84), (433_960_000, -84))


def run(argv):
    """The mask command with its arguments as given, its output and its error text."""
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        return main(argv), out.getvalue(), err.getvalue()


def build(sweeps, line, **options):
    """The period over sweeps given without an archive, against ``line`` as the core parses it."""
    options.setdefault("boundary", 30)
    return build_mask(entries(sweeps), checked_mask(line), **options)


def codes(period):
    return [entry["code"] for entry in period["not_established"]]


def texts(period):
    return [entry["text"] for entry in period["not_established"]]


def without_digests(loaded):
    return {key: value for key, value in loaded.items() if key != "source"} | {
        "source": {key: value for key, value in loaded["source"].items() if not key.endswith("sha256")}}


def three_grids():
    """The record with one sweep on another grid in the middle: three runs."""
    return record()[:13] + [sweep_of(13, [-100.0, -100.0, -90.0, -100.0, -100.0], grid=OTHER, identifier="other-1")] + record()[14:]


class MaskTests(unittest.TestCase):
    def test_the_mask_is_parsed_by_the_core_and_hashed_canonically(self):
        parsed = checked_mask(VALLEY)
        self.assertEqual(list(parsed), ["format", "format_version", "name", "frequency_unit", "level_unit",
                                        "interpolation", "vertices"])
        self.assertEqual([(vertex["frequency_hz"], vertex["limit_dbm"]) for vertex in parsed["vertices"]],
                         [(100_000_000, -84.0), (100_100_000, -84.0), (100_120_000, -70.0), (100_200_000, -70.0)])
        # The hash is of the canonical text: the order of the keys and whole-number limits do not count ...
        reordered = dict(reversed(list(VALLEY.items())))
        self.assertEqual(mask_digest(parsed), mask_digest(checked_mask(reordered)))
        self.assertEqual(mask_text(parsed), mask_text(checked_mask({"vertices": VALLEY["vertices"], **{
            key: value for key, value in VALLEY.items() if key != "vertices"}})))
        # ... while the name and a limit do.
        self.assertNotEqual(mask_digest(parsed), mask_digest(checked_mask(mask(
            (100_000_000, -84), (100_100_000, -84), (100_120_000, -70), (100_200_000, -70), name="Другая"))))
        self.assertNotEqual(mask_digest(parsed), mask_digest(checked_mask(SLOPE)))
        self.assertEqual(len(mask_digest(parsed)), 64)
        # A document the core refuses is refused with the words of the core; what is no document at all is named.
        for given, message in ((None, "Некорректные поля спектральной маски"), ([], "Некорректные поля спектральной маски"),
                               ({"x": 1}, "Некорректные поля спектральной маски"),
                               ({**VALLEY, "format": "other"}, "Неподдерживаемый формат или версия спектральной маски"),
                               ({**VALLEY, "level_unit": "dBV"}, "Маска требует Hz, dBm и linear_dbm"),
                               ({**VALLEY, "vertices": VALLEY["vertices"][:1]}, "Маска должна содержать от 2 до 128 вершин"),
                               (mask((100_200_000, -84), (100_000_000, -70)), "Частоты вершин должны строго возрастать"),
                               (mask((100_000_000, True), (100_200_000, -70)), "limit_dbm должен быть конечным числом"),
                               ({**VALLEY, "name": ""}, "Имя эталона должно содержать 1–80 символов"),
                               ({**VALLEY, "name": "a\nb"}, "Имя эталона не должно содержать управляющие символы Unicode"),
                               (mask((100_000_000, float("nan")), (100_200_000, -70)), "JSON не должен содержать NaN или Infinity")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, re.escape(message)):
                checked_mask(given)
        with self.assertRaisesRegex(ValueError, re.escape(NOT_MASK)):
            checked_mask({"не", "словарь"})

    def test_the_example_in_numbers(self):
        period = build(record(), VALLEY)
        conditions = period["conditions"]
        self.assertEqual((period["method"], conditions["from"], conditions["until"], conditions["started_at"],
                          conditions["ended_at"], conditions["duration_seconds"], conditions["sweeps"], conditions["runs"],
                          conditions["boundary"]), (METHOD, None, None, at(0), at(29, 500), 29.5, 30, 1, 30))
        # The hash of the record is that of the archive: sweeps given without an archive carry a made-up digest.
        self.assertEqual({key: value for key, value in period["source"].items() if key != "record_sha256"}, {
            "session_id": "session", "stream_id": "stream", "from": None, "until": None, "boundary": 30, "sweeps": 30,
            "mask_sha256": mask_digest(VALLEY)})
        first = period["runs"][0]
        self.assertEqual({key: first[key] for key in (
            "started_at", "ended_at", "duration_seconds", "first_sweep_id", "last_sweep_id", "min_hz", "max_hz",
            "points", "sweeps", "settings_variants", "threshold", "registered")}, {
            "started_at": at(0), "ended_at": at(29, 500), "duration_seconds": 29.5, "first_sweep_id": "sweep-000",
            "last_sweep_id": "sweep-029", "min_hz": 100_000_000, "max_hz": 100_200_000, "points": 11, "sweeps": 30,
            "settings_variants": 1, "threshold": {"min_dbm": -84.0, "max_dbm": -70.0},
            "registered": {"exceeding_samples": 3, "samples": 330, "bins_with_exceedance": 1, "regions": 3}})
        # The signal of -80 dBm on 100.04 MHz is 4 dB over the strict limit of the valley.
        self.assertEqual(first["bins"], [
            {"offset": 2, "frequency_hz": 100_040_000, "exceeding": 3, "samples": 30, "max_excess_db": 4.0,
             "sweep_id": "sweep-003", "first_at": at(3), "last_at": at(5)}])
        self.assertEqual(period["regions"]["list"], [
            {"sweep_id": f"sweep-{number:03d}", "started_at": at(number), "from_hz": 100_040_000, "to_hz": 100_040_000,
             "offset_from": 2, "offset_to": 2, "points": 1, "peak_hz": 100_040_000, "peak_excess_db": 4.0, "run": 1}
            for number in (3, 4, 5)])
        self.assertEqual((period["regions"]["count"], period["regions"]["kept"]), (3, 3))
        self.assertEqual(period["registered"], {
            "exceeding_samples": 3, "samples": 330, "bins_with_exceedance": 1, "regions": 3, "region_points": 3})
        self.assertEqual(period["peak"], period["regions"]["list"][0])
        # The mask is named in the period by its hash only.
        self.assertEqual(sorted(period), ["conditions", "method", "not_established", "peak", "regions", "registered",
                                          "runs", "source"])
        self.assertTrue(same_json(period, json.loads(json.dumps(period, allow_nan=False))))

    def test_one_common_limit_sees_the_crest_and_loses_the_valley(self):
        period = build(record(), FLAT)
        first = period["runs"][0]
        # The two loud bins on the crest are 6 dB over the common limit ...
        self.assertEqual([(entry["frequency_hz"], entry["exceeding"], entry["max_excess_db"], entry["sweep_id"])
                          for entry in first["bins"]],
                         [(100_140_000, 3, 6.0, "sweep-012"), (100_160_000, 3, 6.0, "sweep-012")])
        self.assertEqual([(entry["sweep_id"], entry["from_hz"], entry["to_hz"], entry["points"], entry["peak_excess_db"])
                          for entry in period["regions"]["list"]],
                         [(f"sweep-{number:03d}", 100_140_000, 100_160_000, 2, 6.0) for number in (12, 13, 14)])
        self.assertEqual(period["registered"], {
            "exceeding_samples": 6, "samples": 330, "bins_with_exceedance": 2, "regions": 3, "region_points": 6})
        self.assertEqual(first["threshold"], {"min_dbm": -78.0, "max_dbm": -78.0})
        # ... while the weak signal of the valley, 14 dB over its floor, stays under it, and the four bins that
        # stand exactly on the line are not above it.
        self.assertNotIn(100_040_000, [entry["frequency_hz"] for entry in first["bins"]])
        self.assertEqual(period["peak"]["peak_excess_db"], 6.0)

    def test_the_line_is_interpolated_between_the_vertices(self):
        period = build(record(), SLOPE)
        first = period["runs"][0]
        self.assertEqual([(entry["frequency_hz"], entry["exceeding"], entry["max_excess_db"], entry["sweep_id"])
                          for entry in first["bins"]],
                         [(100_040_000, 3, 1.2, "sweep-003"), (100_140_000, 3, 2.2, "sweep-012"),
                          (100_160_000, 3, 0.8, "sweep-012")])
        self.assertEqual((first["threshold"], period["registered"], period["peak"]["peak_excess_db"]),
                         ({"min_dbm": -84.0, "max_dbm": -70.0},
                          {"exceeding_samples": 9, "samples": 330, "bins_with_exceedance": 3, "regions": 6,
                           "region_points": 9}, 2.2))
        # The line is that of the core; the rises are kept to six decimal places, without the noise of interpolation.
        core = calculate_sweep_mask("session", record()[0], mask_json=mask_text(SLOPE))
        self.assertEqual([round(level, 6) for level in core["threshold_levels"]],
                         [-84.0, -82.6, -81.2, -79.8, -78.4, -77.0, -75.6, -74.2, -72.8, -71.4, -70.0])
        self.assertNotEqual(core["excess_levels"][2], 1.2)
        self.assertEqual([entry["max_excess_db"] for entry in first["bins"]], [1.2, 2.2, 0.8])
        text = render_mask(period, SLOPE)
        self.assertIn("100.04 МГц — 3 из 30 (наибольшее превышение 1.2 dB); 100.14 МГц — 3 из 30 (наибольшее "
                      "превышение 2.2 dB); 100.16 МГц — 3 из 30 (наибольшее превышение 0.8 dB)", text)

    def test_nothing_above_the_mask(self):
        period = build(record(), HIGH)
        self.assertEqual((period["registered"], period["peak"], period["regions"]["list"]),
                         ({"exceeding_samples": 0, "samples": 330, "bins_with_exceedance": 0, "regions": 0,
                           "region_points": 0}, None, []))
        self.assertEqual(codes(period), ["selection", "absence", "probability", "missed_transmitter", "operator_mask",
                                         "known_band", "calibration", "grid", "tracking"])
        text = render_mask(period, HIGH)
        self.assertIn("Линия маски в участке — -60 dBm.", text)
        self.assertIn("Выше маски превышений не зарегистрировано: все 330 отсчётов (30 свипов × 11 частотных "
                      "отсчётов) не выше линии маски. Это не означает отсутствия устройств.", text)
        self.assertIn("Зарегистрированное за период. Выше маски превышений не зарегистрировано: все 330 отсчётов не "
                      "выше линии маски. Это не означает отсутствия устройств: сигнал под высоким пределом маски "
                      "остаётся под ней.", text)
        self.assertNotIn("Области выше маски", text)

    def test_three_runs_with_one_mask(self):
        period = build(three_grids(), BOTH)
        self.assertEqual([(run["points"], run["sweeps"], run["min_hz"], run["threshold"], run["registered"])
                          for run in period["runs"]], [
            (11, 13, 100_000_000, {"min_dbm": -84.0, "max_dbm": -84.0},
             {"exceeding_samples": 5, "samples": 143, "bins_with_exceedance": 3, "regions": 4}),
            (5, 1, 433_920_000, {"min_dbm": -84.0, "max_dbm": -84.0},
             {"exceeding_samples": 0, "samples": 5, "bins_with_exceedance": 0, "regions": 0}),
            (11, 16, 100_000_000, {"min_dbm": -84.0, "max_dbm": -84.0},
             {"exceeding_samples": 14, "samples": 176, "bins_with_exceedance": 4, "regions": 4})])
        # The widest first, among equals the earlier by the record; each region names its run.
        self.assertEqual([(entry["run"], entry["sweep_id"], entry["points"]) for entry in period["regions"]["list"]],
                         [(3, "sweep-020", 4), (3, "sweep-021", 4), (3, "sweep-022", 4), (1, "sweep-012", 2),
                          (3, "sweep-014", 2), (1, "sweep-003", 1), (1, "sweep-004", 1), (1, "sweep-005", 1)])
        self.assertEqual(period["registered"], {
            "exceeding_samples": 19, "samples": 324, "bins_with_exceedance": 7, "regions": 8, "region_points": 19})
        self.assertIn({"code": "several_runs", "text": RUNS_TEXT}, period["not_established"])
        text = render_mask(period, BOTH)
        self.assertEqual(text.count("Линия маски в участке — -84 dBm."), 3)
        self.assertIn("Зарегистрированное за период. Выше маски зарегистрировано 19 отсчётов из 324 — в 7 частотных "
                      "отсчётах из 27, 8 областей. Наибольшее превышение за период: 12 dB в свипе \"sweep-012\" на "
                      "частоте 100.14 МГц (с 100.14 МГц по 100.16 МГц), участок 1.", text)
        # The sweep on the other grid stayed under the mask and is not named.
        self.assertNotIn("other-1", text)

    def test_the_caps_of_the_text(self):
        sweeps = record() + [sweep_of(30 + number, levels(number), 30 + number) for number in range(30)]
        self.assertEqual((build(sweeps, VALLEY)["regions"]["count"], build(sweeps, VALLEY)["regions"]["kept"]), (6, 6))
        with patch.object(mask_period, "MAX_KEPT_REGIONS", 4):
            kept = build(sweeps, VALLEY)
        # Six regions of one bin were found: all are counted, the first four by the record stay in the artifact,
        # and the text names two of them.
        self.assertEqual((kept["regions"]["count"], kept["regions"]["kept"], kept["registered"]["region_points"],
                          [entry["sweep_id"] for entry in kept["regions"]["list"]]), (6, 4, 6, ["sweep-003", "sweep-004", "sweep-005", "sweep-033"]))
        with patch.object(mask_period, "MAX_SHOWN_REGIONS", 2):
            text = render_mask(kept, VALLEY)
        self.assertEqual(text.count('- свип "'), 2)
        self.assertIn("Ещё 4 области не показаны; в артефакте (--json) — 4 области широких.", text)
        with patch.object(mask_period, "MAX_SHOWN_BINS", 2):
            text = render_mask(build(record(), SLOPE), SLOPE)
        self.assertIn("в 3 частотных отсчётах из 11, 6 областей: 100.04 МГц — 3 из 30 (наибольшее превышение 1.2 dB); "
                      "100.14 МГц — 3 из 30 (наибольшее превышение 2.2 dB); полный список — в артефакте (--json).", text)
        observed = [sweep_of(number, FLOOR if number % 2 else [-100.0] * 5, number, grid=GRID if number % 2 else OTHER)
                    for number in range(6)]
        with patch.object(mask_period, "MAX_SHOWN_RUNS", 4):
            text = render_mask(build(observed, BOTH), BOTH)
        self.assertEqual(text.count("Участок "), 4)
        self.assertIn("Ещё 2 участка не показаны; их данные — в артефакте (--json).", text)
        self.assertEqual((mask_period.MAX_KEPT_REGIONS, mask_period.MAX_SHOWN_REGIONS, mask_period.MAX_SHOWN_BINS,
                          mask_period.MAX_SHOWN_RUNS), (1000, 20, 10, 10))

    def test_the_bounds_of_the_period_and_the_settings_come_into_the_result(self):
        sweeps = record()
        period = build(sweeps[2:20], VALLEY, start=at(0.5), until=at(19.5))
        conditions = period["conditions"]
        self.assertEqual((conditions["from"], conditions["until"], conditions["started_at"], conditions["ended_at"],
                          conditions["sweeps"], conditions["before_seconds"], conditions["after_seconds"]),
                         (at(0.5), at(19.5), at(2), at(19, 500), 18, 1.5, 0.0))
        self.assertEqual(period["registered"], {
            "exceeding_samples": 3, "samples": 198, "bins_with_exceedance": 1, "regions": 3, "region_points": 3})
        self.assertEqual(period["not_established"][-1], {"code": "period_edges", "text": EDGES_TEXT.format(
            edges="до первого свипа 1.5 с")})
        other = {"adapter": "simulator", "rbw_hz": 25_000}
        same = build([sweep_of(number, levels(number), settings=other) for number in range(30)], VALLEY)
        self.assertEqual(same["runs"][0]["settings_variants"], 1)
        self.assertNotIn("different_settings", codes(same))
        varied = build(sweeps[:3] + [sweep_of(number, levels(number), settings=other) for number in range(3, 30)], VALLEY)
        self.assertEqual(varied["runs"][0]["settings_variants"], 2)
        self.assertIn({"code": "different_settings", "text": SETTINGS_TEXT.format(where="участка 1")},
                      varied["not_established"])

    def test_what_the_period_does_not_establish(self):
        period = build(record(), VALLEY)
        self.assertEqual(codes(period), ["selection", "absence", "probability", "missed_transmitter", "operator_mask",
                                         "known_band", "calibration", "grid", "tracking", "identification"])
        self.assertEqual([entry["text"] for entry in period["not_established"][4:8]],
                         [OPERATOR_TEXT, KNOWN_TEXT, CALIBRATION_TEXT, GRID_TEXT])
        self.assertIn(f"сравнивает записанные уровни {REFERENCE}", texts(period)[2])
        # The limit of one frequency of the core does not hold for regions of neighbouring bins; no tracking does.
        self.assertNotIn("одной частоты", " ".join(texts(period)))
        self.assertIn("От свипа к свипу сигнал не прослеживается", texts(period)[8])

    def test_the_text_states_no_more_than_the_mask(self):
        period = build(record(), VALLEY)
        text = render_mask(period, VALLEY)
        for word in FORBIDDEN:
            self.assertNotIn(word, text)
        for line in texts(period):
            self.assertIn("- " + line, text)
        self.assertTrue(text.startswith("Маска по таблице за период по архиву сеанса\n\n"))
        self.assertIn("Описывает, где за период уровень стоял выше линии маски — пределов, заданных по частотам. Это не "
                      "заключение об отсутствии устройств.", text)
        self.assertIn("Порог каждого свипа — линия маски «Тихая низина строго, гребень с допуском — не норматив» из "
                      "4 вершин; между вершинами она идёт линейно в dBm; регистрируется уровень строго выше неё.", text)
        self.assertIn("Участок 1: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:29.500000Z, 29.5 с; диапазон "
                      "100 МГц–100.2 МГц, 11 частотных отсчётов, 30 свипов; настройки свипа одинаковы в участке. "
                      "Линия маски в участке — от -84 до -70 dBm.", text)
        self.assertIn("Выше маски зарегистрировано 3 отсчёта из 330 (30 свипов × 11 частотных отсчётов) — в 1 частотном "
                      "отсчёте из 11, 3 области: 100.04 МГц — 3 из 30 (наибольшее превышение 4 dB).", text)
        self.assertIn("Области выше маски (3 области, 3 отсчёта), широкими первыми.", text)
        self.assertIn("- свип \"sweep-003\", участок 1: 100.04 МГц, 1 частотный отсчёт, превышение 4 dB.", text)
        self.assertIn("Зарегистрированное за период. Выше маски зарегистрировано 3 отсчёта из 330 — в 1 частотном отсчёте "
                      "из 11, 3 области. Наибольшее превышение за период: 4 dB в свипе \"sweep-003\" на частоте "
                      "100.04 МГц, участок 1.", text)
        # A period with bounds is named by them; the count of vertices takes the case of the preposition.
        bounded = render_mask(build(record()[2:20], VALLEY, start=at(0.5), until=at(19.5)), VALLEY)
        self.assertIn("Период задан с 2026-12-07T08:00:00.500000Z по 2026-12-07T08:00:19.500000Z.", bounded)
        # A mask of two vertices is named with its name as well.
        self.assertIn("линия маски «Общий предел -78 dBm — не норматив» из 2 вершин;", render_mask(build(record(), FLAT), FLAT))

    def test_order_owner_boundary_and_a_period_without_sweeps(self):
        sweeps = record()
        for given, message in (([sweeps[1], sweeps[0]], "Свипы периода должны идти в порядке времени начала"),
                               ([sweeps[0], sweep_of(1, FLOOR, stream="other")], "Свипы периода принадлежат разным сеансам или потокам")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                build(given, VALLEY)
        for boundary in (None, -1, True, "30", 30.0):
            with self.subTest(boundary=boundary), self.assertRaisesRegex(ValueError, BOUNDARY):
                build(sweeps[:2], VALLEY, boundary=boundary)
        with self.assertRaisesRegex(ValueError, re.escape(mask_period.NO_SWEEPS)):
            build([], VALLEY)
        with self.assertRaisesRegex(ValueError, "Некорректное время начала периода: сейчас"):
            build(sweeps[:2], VALLEY, start="сейчас")

    def test_a_sweep_outside_the_mask_is_named(self):
        # The mask must cover every frequency of every sweep of the period; there is no extrapolation.
        shifted = record()[:1] + [sweep_of(1, FLOOR, grid=[100_010_000 + 20_000 * offset for offset in range(11)])]
        with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(sweep='"sweep-001"', reason=COVERAGE))):
            build(shifted, VALLEY)
        narrow = mask((100_000_000, -84), (100_040_000, -84))
        with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(sweep='"sweep-000"', reason=COVERAGE))):
            build(record(), narrow)
        # A sweep without recorded settings is refused by the gate of the core, by name too.
        bare = sweep_of(1, FLOOR, settings={})
        with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(
                sweep='"sweep-001"', reason="В свипе не записаны настройки измерения"))):
            build([record()[0], bare], VALLEY)

    def test_the_result_shares_nothing_with_its_inputs(self):
        items, line = entries(record()), checked_mask(VALLEY)
        period = build_mask(items, line, boundary=30)
        kept = json.dumps(period, sort_keys=True)
        line["vertices"][0]["limit_dbm"] = -1.0
        line["name"] = "Другая"
        items[3]["levels"][2] = -1.0
        self.assertEqual(json.dumps(period, sort_keys=True), kept)

    def test_the_period_is_what_the_core_gives_sweep_by_sweep(self):
        """The counts are those of the mask of the core over every sweep on its own."""
        for line in (VALLEY, SLOPE, BOTH):
            with self.subTest(name=line["name"]):
                period = build(three_grids() if line is BOTH else record(), line)
                counted, regions, peak = 0, 0, 0.0
                for source in three_grids() if line is BOTH else record():
                    core = calculate_sweep_mask("session", source, mask_json=mask_text(line))
                    counted += core["exceedance_points"]
                    regions += core["region_count"]
                    peak = max(peak, max((region["peak_excess_db"] for region in core["regions"]), default=0.0))
                self.assertEqual((period["registered"]["exceeding_samples"], period["registered"]["regions"],
                                  period["peak"]["peak_excess_db"]), (counted, regions, round(peak, 6)))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = Archive(self.root)
        self.addCleanup(self.archive.store.close)

    def library(self, path=None, mask=VALLEY, **options):
        return from_archive(str(path or self.archive.path), mask=None if mask is None else checked_mask(mask),
                            **dict({"session_id": "session"}, **options))

    def test_the_archive_of_the_store_gives_the_period_of_the_sweeps(self):
        loaded = self.library()
        self.assertEqual(sorted(loaded), ["mask", "period", "source"])
        self.assertTrue(same_json(without_digests(loaded["period"]), without_digests(build(record(), VALLEY))))
        self.assertTrue(same_json(loaded["mask"], checked_mask(VALLEY)))
        self.assertTrue(same_json(loaded["source"], loaded["period"]["source"]))
        self.assertEqual((loaded["source"]["boundary"], loaded["source"]["mask_sha256"], loaded["source"]["record_sha256"]),
                         (30, mask_digest(VALLEY), "684569f95d224ff9bd28c01a9168aceb036febc3a3bd64f0a17b02e2120f5481"))
        self.assertEqual(export_text(str(self.archive.path), mask=VALLEY, session_id="session"), EXAMPLE)
        source = loaded["source"]
        self.assertTrue(EXAMPLE.endswith(
            "Источник: архив сеанса, 30 свипов, маска «Тихая низина строго, гребень с допуском — не норматив» — "
            f"4 вершины, SHA-256 маски: {source['mask_sha256']}, SHA-256 записи: {source['record_sha256']}.\n"))

    def test_the_archive_is_read_only(self):
        before = self.root.joinpath("archive.sqlite").read_bytes()
        self.library()
        export_json(str(self.archive.path), mask=VALLEY, session_id="session")
        self.assertEqual(self.root.joinpath("archive.sqlite").read_bytes(), before)
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.listings(), [("session", "stream", 30)])

    def test_the_compact_archive_and_an_archive_without_a_journal_give_the_same_period(self):
        compact = Archive(self.root / "compact", compact=True)
        self.addCleanup(compact.store.close)
        self.assertEqual(self.library(compact.path)["period"], self.library()["period"])
        with self.archive.store._connection:
            self.archive.store._connection.execute("DROP TABLE events")
        self.assertEqual(self.library()["period"], self.library(compact.path)["period"])

    def test_a_sweep_that_arrived_later_stays_outside_the_recorded_boundary(self):
        raw = export_json(str(self.archive.path), mask=VALLEY, session_id="session")
        late = sweep_of(30, levels(3), 30)
        self.archive.store.record_sweeps([late], events=[SessionEvent(32, "sweep.received", late.interval.started_at,
                                                                       "session", {"sweep_id": late.id})])
        with ArchiveReader(self.archive.path) as reader:
            self.assertEqual(reader.boundary("session"), 31)
        later = self.library()["period"]
        self.assertEqual((later["source"]["sweeps"], later["registered"]["exceeding_samples"]), (31, 4))
        # The artifact of the thirty sweeps is checked against the archive as it was, and reads the same again.
        self.assertEqual(export_text(str(self.archive.path), artifact=raw), EXAMPLE)
        self.assertEqual(export_json(str(self.archive.path), artifact=raw), raw)

    def test_a_changed_sweep_of_the_record_is_another_source(self):
        raw = export_json(str(self.archive.path), mask=VALLEY, session_id="session")
        with patch_row(self.archive.store, "sweeps", "levels_json", json.dumps(levels(12)), "id", "sweep-017"):
            with self.assertRaisesRegex(ValueError, re.escape(OTHER_SOURCE)):
                from_archive(str(self.archive.path), artifact=raw)
        self.assertEqual(from_archive(str(self.archive.path), artifact=raw)["period"], self.library()["period"])

    def test_the_stream_is_the_one_given_or_the_only_one_of_the_period(self):
        two = Archive(self.root / "two", streams=("stream", "other"))
        self.addCleanup(two.store.close)
        two.store.record_sweeps([sweep_of(50, FLOOR, 3, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=3), "session", {"sweep_id": "sweep-050"})])
        with self.assertRaisesRegex(ValueError, re.escape(SEVERAL_STREAMS.format(streams="2 потока"))):
            self.library(two.path)
        later = self.library(two.path, start=at(10))["period"]
        self.assertEqual((later["source"]["stream_id"], later["conditions"]["sweeps"]), ("stream", 20))
        alone = self.library(two.path, stream_id="other")["period"]
        self.assertEqual((alone["source"]["stream_id"], alone["conditions"]["sweeps"],
                          alone["registered"]["exceeding_samples"]), ("other", 1, 0))
        with self.assertRaisesRegex(ValueError, re.escape(f'В потоке "other" за период с {at(10)} нет свипов')):
            self.library(two.path, stream_id="other", start=at(10))

    def test_a_damaged_sweep_is_refused_by_name(self):
        with patch_row(self.archive.store, "sweeps", "levels_json", "[-50,-50]", "id", "sweep-003"):
            with self.assertRaisesRegex(ValueError, re.escape(DAMAGED_SWEEP.format(sweep='"sweep-003"'))):
                self.library()
        with patch_row(self.archive.store, "sweeps", "settings_json", "{}", "id", "sweep-015"):
            with self.assertRaisesRegex(ValueError, re.escape(UNFIT.format(
                    sweep='"sweep-015"', reason="В свипе не записаны настройки измерения"))):
                self.library()
        self.assertEqual(self.library()["period"]["registered"]["exceeding_samples"], 3)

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
        period = from_archive(str(self.root / "service.sqlite"), mask=VALLEY, session_id="session")["period"]
        self.assertEqual((period["conditions"]["sweeps"], period["runs"][0]["points"],
                          period["runs"][0]["threshold"]), (6, 3, {"min_dbm": -84.0, "max_dbm": -70.0}))
        connection = sqlite3.connect(self.root / "service.sqlite")
        self.addCleanup(connection.close)
        rows = connection.execute("SELECT frequencies_json, levels_json, settings_json FROM sweeps ORDER BY started_at, id").fetchall()
        counted = sum(calculate_sweep_mask("session", sweep(
            number, (number, 0), (number, 500), json.loads(row[1]), grid=json.loads(row[0]), settings=json.loads(row[2])),
            mask_json=mask_text(VALLEY))["exceedance_points"] for number, row in enumerate(rows))
        self.assertEqual(period["registered"]["exceeding_samples"], counted)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        recording = Archive(self.root)
        self.addCleanup(recording.store.close)
        self.archive = str(recording.path)
        for name, line in ((VALLEY_FILE, VALLEY), ("flat-mask.json", FLAT)):
            (self.root / name).write_text(json.dumps(line, ensure_ascii=False), encoding="utf-8")
        self.options = mask_options(self.root)
        self.text = export_text(self.archive, mask=VALLEY, session_id="session")
        self.artifact = export_json(self.archive, mask=VALLEY, session_id="session")

    def call(self, *arguments):
        return run([self.archive, *arguments])

    def test_text_by_default_json_with_the_option_and_the_artifact_reads_back(self):
        target = self.root / "mask.txt"
        code, _, error = self.call(*self.options, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), self.text.encode("utf-8"))
        artifact = self.root / "mask.json"
        code, _, error = self.call(*self.options, "--output", str(artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), self.artifact)
        payload = json.loads(self.artifact)
        self.assertEqual((payload["format"], payload["format_version"]), (FORMAT, 1))
        self.assertEqual(sorted(payload["data"]), ["mask", "period", "source"])
        # The mask is carried once, in the order of the core, and the period names it by its hash.
        self.assertTrue(same_json(payload["data"]["mask"], checked_mask(VALLEY)))
        self.assertEqual(list(payload["data"]["mask"]), ["format", "format_version", "name", "frequency_unit",
                                                         "level_unit", "interpolation", "vertices"])
        self.assertNotIn("mask", payload["data"]["period"])
        self.assertEqual(payload["data"]["source"], payload["data"]["period"]["source"])
        check = self.root / "check.txt"
        code, _, error = self.call(str(artifact), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), target.read_bytes())
        again = self.root / "again.json"
        code, _, error = self.call(str(artifact), "--output", str(again), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), self.artifact)
        self.assertEqual(sorted(name.name for name in self.root.iterdir() if not name.name.startswith("archive.sqlite")),
                         ["again.json", "check.txt", "flat-mask.json", "mask.json", "mask.txt", "valley-mask.json"])

    def test_another_mask_travels_with_the_artifact(self):
        flat = self.root / "flat.json"
        code, _, error = self.call("--mask", str(self.root / "flat-mask.json"), "--session", "session", "--output",
                                   str(flat), "--json")
        self.assertEqual((code, error), (0, ""))
        data = json.loads(flat.read_text(encoding="utf-8"))["data"]
        self.assertTrue(same_json(data["mask"], checked_mask(FLAT)))
        self.assertNotEqual(data["source"]["mask_sha256"], json.loads(self.artifact)["data"]["source"]["mask_sha256"])
        self.assertEqual(data["source"]["record_sha256"], json.loads(self.artifact)["data"]["source"]["record_sha256"])
        self.assertNotEqual(data["period"]["registered"], json.loads(self.artifact)["data"]["period"]["registered"])
        check = self.root / "flat-check.txt"
        code, _, error = self.call(str(flat), "--output", str(check))
        self.assertEqual((code, error), (0, ""))
        direct = self.root / "flat.txt"
        code, _, error = self.call("--mask", str(self.root / "flat-mask.json"), "--session", "session", "--output", str(direct))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), direct.read_bytes())
        self.assertIn("Области выше маски (3 области, 6 отсчётов), широкими первыми.", direct.read_text(encoding="utf-8"))

    def test_the_formatting_of_the_mask_file_does_not_count(self):
        spaced = self.root / "spaced.json"
        spaced.write_text(json.dumps(dict(reversed(list(VALLEY.items()))), ensure_ascii=False, indent=4) + "\n\n",
                          encoding="utf-8")
        spaced_artifact = self.root / "spaced-out.json"
        code, _, error = self.call("--mask", str(spaced), "--session", "session", "--output", str(spaced_artifact), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(spaced_artifact.read_bytes(), self.artifact)
        value = json.loads(self.artifact)
        for vertex in value["data"]["mask"]["vertices"]:
            vertex["limit_dbm"] = int(vertex["limit_dbm"])
        whole = self.root / "whole.json"
        whole.write_text(json.dumps(value), encoding="utf-8")
        read_back = self.root / "whole-read-back.json"
        code, _, error = self.call(str(whole), "--output", str(read_back), "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(read_back.read_bytes(), self.artifact)

    def test_the_artifact_is_checked_against_the_archive(self):
        target, spoiled = self.root / "out.txt", self.root / "spoiled.json"
        edits = (
            ("period count", lambda data: data["period"]["registered"].__setitem__("exceeding_samples", 9), SPOILED),
            ("period limits", lambda data: data["period"]["not_established"].pop(), SPOILED),
            ("period peak", lambda data: data["period"]["peak"].__setitem__("run", 2), SPOILED),
            ("period regions", lambda data: data["period"]["regions"]["list"].pop(), SPOILED),
            ("period conditions", lambda data: data["period"]["conditions"].__setitem__("sweeps", 29), SPOILED),
            ("period hash", lambda data: data["period"]["source"].__setitem__("mask_sha256", "0" * 64), SPOILED),
            ("mask name", lambda data: data["mask"].__setitem__("name", "Ложь"), OTHER_MASK),
            ("mask limit", lambda data: data["mask"]["vertices"][0].__setitem__("limit_dbm", -80.0), OTHER_MASK),
            ("mask hash", lambda data: data["source"].__setitem__("mask_sha256", "0" * 64), OTHER_MASK),
            ("record hash", lambda data: data["source"].__setitem__("record_sha256", "0" * 64), OTHER_SOURCE),
            ("sweeps", lambda data: data["source"].__setitem__("sweeps", 29), OTHER_SOURCE),
            ("boundary", lambda data: data["source"].__setitem__("boundary", 29), OTHER_SOURCE),
            ("boundary type", lambda data: data["source"].__setitem__("boundary", -1), DAMAGED),
            ("boundary bool", lambda data: data["source"].__setitem__("boundary", True), DAMAGED),
            ("sweeps zero", lambda data: data["source"].__setitem__("sweeps", 0), DAMAGED),
            ("stream empty", lambda data: data["source"].__setitem__("stream_id", ""), DAMAGED),
            ("from number", lambda data: data["source"].__setitem__("from", 12), DAMAGED),
            ("mask hash short", lambda data: data["source"].__setitem__("mask_sha256", "zz"), DAMAGED),
            ("source key missing", lambda data: data["source"].pop("mask_sha256"), DAMAGED),
            ("source extra", lambda data: data["source"].__setitem__("extra", 1), DAMAGED),
            ("mask key missing", lambda data: data["mask"].pop("name"), DAMAGED),
            ("mask extra", lambda data: data["mask"].__setitem__("extra", 1), DAMAGED),
            ("mask format", lambda data: data["mask"].__setitem__("format", "other"), DAMAGED),
            ("mask vertices", lambda data: data["mask"].__setitem__("vertices", []), DAMAGED),
            ("mask name empty", lambda data: data["mask"].__setitem__("name", ""), DAMAGED),
            ("data key missing", lambda data: data.pop("mask"), DAMAGED),
            ("data extra", lambda data: data.__setitem__("extra", 1), DAMAGED),
            ("format_version", lambda data: data.__setitem__("format_version", 2), DAMAGED),
        )
        for name, change, message in edits:
            with self.subTest(name=name):
                value = json.loads(self.artifact)
                change(value["data"])
                spoiled.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
                code, _, error = self.call(str(spoiled), "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        value = json.loads(self.artifact)
        value["format"] = "openradioinspector-relative-threshold"
        spoiled.write_text(json.dumps(value), encoding="utf-8")
        code, _, error = self.call(str(spoiled), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Нужен артефакт маски за период\n"))
        for raw, message in ((b"[]", DAMAGED), (b"{}", DAMAGED),
                             (b'{"format": 1, "format_version": 1, "data": {}}', "Нужен артефакт маски за период"),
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
        target, artifact = self.root / "out.txt", self.root / "mask.json"
        artifact.write_bytes(self.artifact)
        for option in (("--mask", str(self.root / VALLEY_FILE)), ("--session", "session"), ("--stream", "stream"),
                       ("--from", at(0)), ("--until", at(20))):
            with self.subTest(option=option):
                code, _, error = self.call(str(artifact), *option, "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {CARRIED}\n"))
                self.assertFalse(target.exists())
        oversized = self.root / "big.json"
        oversized.write_bytes(b" " * (2_100_000 + 1))
        code, _, error = self.call(str(oversized), "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Файл превышает 2 100 000 байт\n"))
        with patch.object(mask_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaisesRegex(
                ValueError, "JSON превышает 2 100 000 байт; сохраните текст или сузьте период"):
            export_json(self.archive, mask=VALLEY, session_id="session")

    def test_the_mask_file_is_read_by_the_core(self):
        target = self.root / "out.txt"
        good = self.root / VALLEY_FILE
        self.assertEqual(read_mask(good), checked_mask(VALLEY))
        (self.root / "big-mask.json").write_bytes(b" " * 65_537)
        (self.root / "latin.json").write_bytes(json.dumps(VALLEY, ensure_ascii=False).encode("utf-8").replace(
            "норматив".encode("utf-8"), b"\xff"))
        cases = (
            ("big-mask.json", "Файл маски превышает 65 536 байт"),
            ("latin.json", "Файл маски должен быть корректным UTF-8"),
        )
        for name, message in cases:
            with self.subTest(name=name):
                code, _, error = self.call("--mask", str(self.root / name), "--session", "session", "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        # Everything the core refuses in a mask is refused with the words of the core.
        refused = (
            ("[]", "Некорректные поля спектральной маски"),
            ("", "Некорректный JSON UTF-8"),
            (json.dumps({**VALLEY, "format": "other"}), "Неподдерживаемый формат или версия спектральной маски"),
            (json.dumps({**VALLEY, "extra": 1}), "Некорректные поля спектральной маски"),
            (json.dumps({**VALLEY, "level_unit": "dBV"}), "Маска требует Hz, dBm и linear_dbm"),
            (json.dumps({**VALLEY, "name": ""}), "Имя эталона должно содержать 1–80 символов"),
            (json.dumps({**VALLEY, "vertices": VALLEY["vertices"][:1]}), "Маска должна содержать от 2 до 128 вершин"),
            (json.dumps(mask((100_200_000, -84), (100_000_000, -70))), "Частоты вершин должны строго возрастать в диапазоне безопасных целых Hz"),
            (json.dumps(mask((100_000_000, "тихо"), (100_200_000, -70))), "limit_dbm должен быть конечным числом"),
            (json.dumps(VALLEY)[:-1] + ', "name": "Дубль"}', "Поля JSON не должны повторяться"),
        )
        for number, (text, message) in enumerate(refused):
            with self.subTest(message=message):
                (self.root / f"bad-{number}.json").write_text(text, encoding="utf-8")
                code, _, error = self.call("--mask", str(self.root / f"bad-{number}.json"), "--session", "session",
                                           "--output", str(target))
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())

    def test_refusals_of_the_command(self):
        target = self.root / "out.txt"
        mask_file = str(self.root / VALLEY_FILE)
        for option, message in (
                (self.options, "Нужен --output: файл результата"),
                (("--mask", mask_file, "--output", str(target)), "Для маски за период нужна --session"),
                (("--session", "session", "--output", str(target)), NEED_MASK),
                (("--output", str(target)), "Для маски за период нужны --mask, --session"),
                ((*self.options, "--from", "сейчас", "--output", str(target)), "Некорректное время начала периода: сейчас"),
                ((*self.options, "--until", "п" * 300, "--output", str(target)),
                 "Некорректное время конца периода: значение не показано, оно длиннее 200 символов"),
                ((*self.options, "--from", at(20), "--until", at(12), "--output", str(target)), "Конец периода должен быть позже начала"),
                (("--mask", mask_file, "--session", "missing", "--output", str(target)), 'Сеанс "missing" не найден в архиве'),
                ((*self.options, "--stream", "missing", "--output", str(target)), 'В потоке "missing" нет свипов'),
                ((*self.options, "--from", at(60), "--output", str(target)), f'В сеансе "session" за период с {at(60)} нет свипов'),
                ((*self.options, "--stream", "stream", "--from", at(60), "--until", at(70), "--output", str(target)),
                 f'В потоке "stream" за период с {at(60)} по {at(70)} нет свипов'),
                ((*self.options, "--until", at(0), "--output", str(target)), f'В сеансе "session" за период до {at(0)} нет свипов')):
            with self.subTest(option=option):
                code, _, error = self.call(*option)
                self.assertEqual((code, error), (2, f"Ошибка экспорта: {message}\n"))
                self.assertFalse(target.exists())
        # A sweep outside the mask stops the command by its name.
        narrow = self.root / "narrow.json"
        narrow.write_text(json.dumps(mask((100_000_000, -84), (100_040_000, -84))), encoding="utf-8")
        code, _, error = self.call("--mask", str(narrow), "--session", "session", "--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: " + UNFIT.format(sweep='"sweep-000"', reason=COVERAGE) + "\n"))
        code, _, error = self.call(*self.options, "--output", str(target))
        self.assertEqual((code, error), (0, ""))
        code, _, error = self.call(*self.options, "--output", str(target))
        self.assertEqual((code, error), (2, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие "
                                            "файлы не заменяются\n"))

    def test_list_names_the_sessions_and_streams_of_the_archive(self):
        code, out, error = self.call("--list")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(out, 'Сеанс "session": 1 поток, 30 свипов\n  поток "stream": 30 свипов\n')
        for option in (("--mask", str(self.root / VALLEY_FILE)), ("--session", "session"), ("--output", str(self.root / "x.txt"))):
            with self.subTest(option=option):
                code, out, error = self.call("--list", *option)
                self.assertEqual((code, out, error), (2, "", "Ошибка экспорта: С ключом --list другие ключи не задаются\n"))
        code, out, error = run([str(self.root / "nowhere.txt"), "--list"])
        self.assertEqual((code, out, error),
                         (2, "", "Ошибка экспорта: Архив не открывается для чтения: unable to open database file\n"))

    def test_the_module_runs_as_a_command(self):
        done = subprocess.run([sys.executable, "-m", "radioinspector.mask_export", "--help"], capture_output=True,
                              text=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("Проверить за период архив сеанса по маске", done.stdout)
        for name in ("--mask MASK", "--list", "--session ID", "--stream ID", "--from TIME", "--until TIME",
                     "--output OUTPUT", "--json"):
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
        self.mask_file = self.root / VALLEY_FILE
        self.mask_file.write_text(json.dumps(VALLEY, ensure_ascii=False), encoding="utf-8")
        self.artifact = self.root / "mask.json"
        self.artifact.write_bytes(export_json(self.archive, mask=VALLEY, session_id="session"))
        self.target = self.root / "out.txt"

    def at_(self, expected, archive, *arguments):
        """The command refuses this archive with exactly ``expected`` and nothing else on the screen."""
        with patch("sys.stderr", io.StringIO()) as errors:
            self.assertEqual(main([str(archive), *arguments]), 2, arguments)
        self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {expected}\n", arguments)
        return expected

    def cli(self, expected, *arguments):
        return self.at_(expected, self.archive, *arguments)

    def library(self, path=None, mask=VALLEY, **options):
        """The refusal of the library for this archive, as one line."""
        with self.assertRaises(ValueError) as caught:
            from_archive(str(path or self.archive), mask=None if mask is None else checked_mask(mask),
                         **dict({"session_id": "session"}, **options))
        return str(caught.exception)

    def test_every_refusal_is_one_russian_line_and_the_document_names_it(self):
        document = " ".join((ROOT / "docs" / "mask-period.md").read_text(encoding="utf-8").split())

        def same(message):
            return message

        def dotted(*names):
            """The document keeps the name of the sweep, of the session or of the system text, not the value."""
            def replace(message):
                for name in names:
                    message = message.replace(name, "…")
                return message
            return replace

        mask_path = str(self.mask_file)
        out = str(self.target)
        options = mask_options(self.root)
        empty, missing = self.root / "empty.sqlite", str(self.root / "missing.sqlite")
        empty.write_bytes(b"")
        big, nowhere = self.root / "big.json", str(self.root / "nowhere" / "x.txt")
        big.write_bytes(b" " * (2_100_000 + 1))
        big_mask = self.root / "big-mask.json"
        big_mask.write_bytes(b" " * 65_537)
        latin = self.root / "latin.json"
        latin.write_bytes(json.dumps(VALLEY, ensure_ascii=False).encode("utf-8").replace("норматив".encode("utf-8"), b"\xff"))
        wrong, spoiled = self.root / "wrong.json", self.root / "spoiled.json"
        wrong.write_text(json.dumps({"format": "other", "format_version": 1, "data": {}}), encoding="utf-8")
        spoiled.write_text("[]", encoding="utf-8")
        changed, foreign, renamed = (self.root / f"{name}.json" for name in ("changed", "foreign", "renamed"))
        for name, edit in (("changed", lambda data: data["period"]["conditions"].__setitem__("sweeps", 29)),
                           ("foreign", lambda data: data["source"].__setitem__("record_sha256", "0" * 64)),
                           ("renamed", lambda data: data["mask"].__setitem__("name", "Ложь"))):
            value = json.loads(self.artifact.read_bytes())
            edit(value["data"])
            (self.root / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
        second = Archive(self.root / "second", streams=("stream", "other"))
        self.addCleanup(second.store.close)
        second.store.record_sweeps([sweep_of(50, FLOOR, 3, stream="other")], events=[
            SessionEvent(42, "sweep.received", BASE + timedelta(seconds=3), "session", {"sweep_id": "sweep-050"})])
        old = Archive(self.root / "old")
        self.addCleanup(old.store.close)
        with old.store._connection:
            old.store._connection.execute("DROP TABLE sweep_ingestion")
        broken = Archive(self.root / "unscheduled")
        self.addCleanup(broken.store.close)
        with broken.store._connection:
            broken.store._connection.execute("DELETE FROM sweep_ingestion WHERE sweep_id = 'sweep-003'")
        narrow = self.root / "narrow.json"
        narrow.write_text(json.dumps(mask((100_000_000, -84), (100_040_000, -84))), encoding="utf-8")

        def system_text():
            """About a missing output directory the command passes the text of the system."""
            with patch("sys.stderr", io.StringIO()) as errors:
                self.assertEqual(main([self.archive, *options, "--output", nowhere]), 2)
            self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: "), errors.getvalue())
            self.assertNotIn("\n", errors.getvalue().rstrip("\n"))
            return "о отсутствующем каталоге вывода печатается системный текст после «Ошибка экспорта: »"

        def missing_mask():
            """A mask file that is not there: the text of the system."""
            with patch("sys.stderr", io.StringIO()) as errors:
                self.assertEqual(main([self.archive, "--mask", nowhere, "--session", "session", "--output", out]), 2)
            self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: [Errno 2] No such file or directory: "),
                            errors.getvalue())
            return "об отсутствующем файле маски печатается системный текст после «Ошибка экспорта: »"

        def damaged(column, value):
            """Damage one sweep of the record, read the refusal it causes, and put the row back."""
            with patch_row(self.recording.store, "sweeps", column, value, "id", "sweep-003"):
                return self.library()

        def too_large():
            with patch.object(mask_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
                export_json(self.archive, mask=VALLEY, session_id="session")
            return str(caught.exception)

        def too_many():
            with patch.object(archive_reader, "MAX_PERIOD_SWEEPS", 20):
                return self.cli("За период записано 30 свипов, это больше 20; разделите период ключами --from и "
                                "--until или укажите один поток ключом --stream", *options, "--output", out)

        def existing():
            self.target.write_text("", encoding="utf-8")
            message = self.cli(f"Не записываю: {self.target} уже существует; существующие файлы не заменяются",
                               *options, "--output", out)
            self.assertEqual(self.target.read_text(encoding="utf-8"), "")
            return message.replace(out, "…")

        def core_refusal(text):
            """A mask file the core refuses: its words, as the command prints them."""
            path = self.root / "refused.json"
            path.write_text(text, encoding="utf-8")
            with patch("sys.stderr", io.StringIO()) as errors:
                self.assertEqual(main([self.archive, "--mask", str(path), "--session", "session", "--output", out]), 2)
            message = errors.getvalue().rstrip("\n").removeprefix("Ошибка экспорта: ")
            self.assertNotIn("\n", message)
            return message

        cases = [
            (lambda: self.cli("Нужен --output: файл результата", *options), same),
            (lambda: self.cli(NEED_MASK, "--session", "session", "--output", out), same),
            (lambda: self.cli("Для маски за период нужна --session", "--mask", mask_path, "--output", out), same),
            (lambda: self.cli("Для маски за период нужны --mask, --session", "--output", out), same),
            (lambda: self.at_(CARRIED, self.archive, str(self.artifact), "--mask", mask_path, "--output", out), same),
            (lambda: self.cli("С ключом --list другие ключи не задаются", "--list", "--mask", mask_path), same),
            (lambda: self.cli("Некорректное время начала периода: сейчас", *options, "--from", "сейчас", "--output", out),
             dotted("сейчас")),
            (lambda: self.cli("Некорректное время конца периода: потом", *options, "--until", "потом", "--output", out),
             dotted("потом")),
            (lambda: self.cli("Конец периода должен быть позже начала", *options, "--from", at(20), "--until", at(12),
                              "--output", out), same),
            (system_text, same),
            (missing_mask, same),
            (lambda: self.at_("Файл маски превышает 65 536 байт", self.archive, "--mask", str(big_mask), "--session",
                              "session", "--output", out), same),
            (lambda: self.at_("Файл маски должен быть корректным UTF-8", self.archive, "--mask", str(latin), "--session",
                              "session", "--output", out), same),
            (lambda: core_refusal("[]"), same),
            (lambda: core_refusal(""), same),
            (lambda: core_refusal(json.dumps({**VALLEY, "format": "other"})), same),
            (lambda: core_refusal(json.dumps({**VALLEY, "level_unit": "dBV"})), same),
            (lambda: core_refusal(json.dumps({**VALLEY, "name": ""})), same),
            (lambda: core_refusal(json.dumps({**VALLEY, "name": "a\nb"})), same),
            (lambda: core_refusal(json.dumps({**VALLEY, "name": 5})), same),
            (lambda: core_refusal(json.dumps({**VALLEY, "vertices": VALLEY["vertices"][:1]})), same),
            (lambda: core_refusal(json.dumps(mask((100_200_000, -84), (100_000_000, -70)))), same),
            (lambda: core_refusal(json.dumps(mask((100_000_000, "тихо"), (100_200_000, -70)))), same),
            (lambda: core_refusal(json.dumps({**VALLEY, "vertices": [
                {"frequency_hz": 100_000_000, "limit_dbm": -84, "x": 1}, VALLEY["vertices"][1]]})), same),
            (lambda: core_refusal(json.dumps(VALLEY)[:-1] + ', "name": "Дубль"}'), same),
            (lambda: self.at_("Архив не открывается для чтения: unable to open database file", missing, "--list"),
             dotted("unable to open database file")),
            (lambda: self.assertEqual(self.library(empty), NOT_ARCHIVE) or NOT_ARCHIVE, same),
            (lambda: self.assertEqual(self.library(old.path), NO_ORDER) or NO_ORDER, same),
            (lambda: self.library(broken.path), same),
            (too_many, lambda message: message.replace("30 свипов, это больше 20", "N свипов, это больше 500 000")),
            (lambda: self.cli('Сеанс "missing" не найден в архиве', "--mask", mask_path, "--session", "missing",
                              "--output", out), dotted("missing")),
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
            (lambda: self.at_(UNFIT.format(sweep='"sweep-000"', reason=COVERAGE), self.archive, "--mask", str(narrow),
                              "--session", "session", "--output", out), dotted("sweep-000")),
            (lambda: self.assertEqual(damaged("levels_json", "[-50,-50]"), DAMAGED_SWEEP.format(sweep='"sweep-003"'))
             or DAMAGED_SWEEP.format(sweep='"sweep-003"'), dotted("sweep-003")),
            (lambda: self.at_("Нужен артефакт маски за период", self.archive, str(wrong), "--output", out), same),
            (lambda: self.at_(DAMAGED, self.archive, str(spoiled), "--output", out), same),
            (lambda: self.at_("Файл превышает 2 100 000 байт", self.archive, str(big), "--output", out), same),
            (lambda: self.at_(OTHER_SOURCE, self.archive, str(foreign), "--output", out), same),
            (lambda: self.at_(OTHER_MASK, self.archive, str(renamed), "--output", out), same),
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
        self.assertIn(OTHER_MASK, document)
        self.assertIn(NOT_MASK, document)


if __name__ == "__main__":
    unittest.main()
