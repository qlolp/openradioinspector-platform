"""A pilot rehearsal without hardware: a scripted scenario recorded by the simulator.

The pilot of ``pilot_metrics`` needs a transmitter, a receiver and a clock. A
rehearsal needs none of them. The scenario says what is transmitted and when;
the tinySA simulator of the device worker sweeps by a scripted clock, and the
session service records the sweeps the way it records a session. The recording
window and the protocol are the artifacts the pilot command reads, so one
command scores the rehearsal and the field pilot alike, and a rehearsal repeats
to the same bytes.

The simulator adds one assumption to the model of a sweep: a bin is measured
at one instant of its sweep, on a ramp from the first frequency to the last.
"""

from __future__ import annotations

import argparse
from datetime import timedelta
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Callable

from .conclusion_export import parse_threshold
from .contracts import Sweep, TimeInterval, parse_time, to_primitive
from .device_workers import TinySASimulator
from .intercept_export import OCCUPANCY_FORMAT, read_envelope
from .occupancy_export import MAX_ARTIFACT_BYTES
from .observation_conclusion import threshold_value
from .pilot_export import PROTOCOL_FORMAT, export_text
from .pilot_metrics import MAX_TRANSMISSIONS, OPTIONAL_KEYS, conditions_of, validate_protocol
from .report_text import shown
from .session_service import SessionService
from .session_store import SQLiteSessionStore
from .sweep_context import MAX_CONTEXT_NEIGHBOURS, MAX_CONTEXT_TOTAL_POINTS

FORMAT = 'openradioinspector-pilot-scenario'
MAX_SWEEPS = 2 * MAX_CONTEXT_NEIGHBOURS + 1
MAX_POINTS = 4096
MAX_HZ = 20_000_000_000
MAX_SEED = 2_147_483_647
MAX_SECONDS = 86_400.0
MICROSECOND = 1_000_000
ROW_KEYS = ('id', 'class', 'started_at', 'ended_at', 'frequency_hz', 'emitting')
RF_KEYS = ('bandwidth_hz', 'level_dbm')
# What a transmission passes to its object of the protocol as it is.
PASS_KEYS = ('position', 'group')
RECEIVER_KEYS = ('start_hz', 'stop_hz', 'points', 'noise_dbm', 'noise_sigma_db', 'seed', 'sweeps',
                 'sweep_seconds', 'pause_seconds', 'origin')
# Fixed, so that one scenario records to the same bytes every time.
SESSION_ID = 'pilot-rehearsal'
STREAM_ID = 'receiver'
SWEEP_ID = 'rehearsal-{:03d}'
FILES = ('window.json', 'protocol.json', 'report.txt')
_MOMENT = timedelta(microseconds=1)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'{name} должен быть целым числом от {minimum} до {maximum}')
    return value


def _number(value: Any, name: str, minimum: float | None = None) -> float:
    """A finite number, not below ``minimum`` when one is given; a boolean is not a number."""
    try:
        valid = (type(value) in (int, float) and math.isfinite(value)
                 and (minimum is None or value >= minimum))
    except OverflowError:
        valid = False
    if not valid:
        above = '' if minimum is None else f' не меньше {minimum:g}'
        raise ValueError(f'{name} должен быть конечным числом{above}')
    return float(value)


def _span(value: Any, name: str, minimum: float, written: str) -> float:
    """A span of the scenario in seconds: from ``minimum`` to a day."""
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and minimum <= value <= MAX_SECONDS
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f'{name} должен быть конечным числом секунд от {written} до 86400')
    return float(value)


def _origin(value: Any):
    try:
        origin = parse_time(value) if isinstance(value, str) else None
    except (ValueError, TypeError, AttributeError, OverflowError):
        origin = None
    # The message of the core carries the spoiled value: it is not repeated here.
    _require(origin is not None, 'origin должен быть ISO-строкой времени с часовым поясом')
    return origin


def _receiver(value: Any) -> dict:
    """The receiver of the scenario: the grid, the timing and the noise of its sweeps."""
    _require(isinstance(value, dict) and set(value) == set(RECEIVER_KEYS),
             'receiver должен содержать только start_hz, stop_hz, points, noise_dbm, noise_sigma_db, seed, '
             'sweeps, sweep_seconds, pause_seconds и origin')
    start_hz = _integer(value['start_hz'], 'start_hz', 1, MAX_HZ)
    stop_hz = _integer(value['stop_hz'], 'stop_hz', 2, MAX_HZ)
    _require(stop_hz > start_hz, 'stop_hz должен быть больше start_hz')
    points = _integer(value['points'], 'points', 2, MAX_POINTS)
    sweeps = _integer(value['sweeps'], 'sweeps', 1, MAX_SWEEPS)
    _require(points * sweeps <= MAX_CONTEXT_TOTAL_POINTS,
             f'Точек сетки, умноженных на число свипов, должно быть не больше {MAX_CONTEXT_TOTAL_POINTS}')
    sweep_seconds = _span(value['sweep_seconds'], 'sweep_seconds', 1 / MICROSECOND, '0.000001')
    pause_seconds = _span(value['pause_seconds'], 'pause_seconds', 0, '0')
    # Spans are counted in decimal microseconds, as the scenario writes them.
    step = (Decimal(str(sweep_seconds)) + Decimal(str(pause_seconds))) * MICROSECOND
    length = Decimal(str(sweep_seconds)) * MICROSECOND
    origin = _origin(value['origin'])
    return {
        'start_hz': start_hz, 'stop_hz': stop_hz, 'points': points, 'sweeps': sweeps,
        'noise_dbm': _number(value['noise_dbm'], 'noise_dbm'),
        'noise_sigma_db': _number(value['noise_sigma_db'], 'noise_sigma_db', 0),
        'seed': _integer(value['seed'], 'seed', 0, MAX_SEED),
        'origin': origin, 'step': step, 'length': length,
        'first': origin, 'last': origin + timedelta(microseconds=int(step * (sweeps - 1)) + int(length)),
        'grid': tuple(start_hz + round((stop_hz - start_hz) * index / (points - 1)) for index in range(points)),
    }


def _sources(rows: Any, grid: tuple, first, last) -> list[dict]:
    """The transmissions of the scenario: the protocol rows with the RF of those that emit.

    The level a source radiates with is the level its object of the protocol
    was transmitted with: the rehearsal needs no second number.
    """
    _require(isinstance(rows, list) and 1 <= len(rows) <= MAX_TRANSMISSIONS,
             f'transmissions должен быть списком из 1–{MAX_TRANSMISSIONS} передач')
    for row in rows:
        _require(isinstance(row, dict), 'Каждая передача должна быть объектом')
        _require(set(ROW_KEYS) <= set(row), 'Каждая передача содержит id, class, started_at, ended_at, '
                 'frequency_hz и emitting')
    projection = ROW_KEYS + PASS_KEYS
    checked = validate_protocol({'transmissions': [{key: row[key] for key in projection if key in row}
                                                   for row in rows]})
    sources = []
    for row, item in zip(rows, checked):
        if item['emitting']:
            _require(set(RF_KEYS) <= set(row) <= set(ROW_KEYS + RF_KEYS + PASS_KEYS),
                     'Излучающая передача содержит ещё bandwidth_hz и level_dbm и может содержать position и group')
            bandwidth_hz = _integer(row['bandwidth_hz'], 'bandwidth_hz', 1, MAX_HZ)
            level_dbm = _number(row['level_dbm'], 'level_dbm')
        else:
            _require(set(row) <= set(ROW_KEYS + PASS_KEYS),
                     'Неизлучающая передача не задаёт bandwidth_hz и level_dbm')
            bandwidth_hz = level_dbm = None
        _require(item['start'] >= first and item['end'] <= last,
                 f'Передача {shown(row["id"])} выходит за период съёмки сценария: с {to_primitive(first)} по '
                 f'{to_primitive(last)}')
        _require(item['frequency_hz'] in grid,
                 f'Передача {shown(row["id"])} на частоте вне сетки приёмника сценария')
        sources.append(dict(item, started_at=to_primitive(item['start']), ended_at=to_primitive(item['end']),
                            bandwidth_hz=bandwidth_hz, level_dbm=level_dbm))
    return sources


def _scenario(data: Any) -> dict:
    _require(isinstance(data, dict) and {'receiver', 'transmissions'} <= set(data)
             and not set(data) - {'receiver', 'transmissions', 'conditions'},
             'Сценарий должен содержать receiver и transmissions и может содержать ещё conditions')
    receiver = _receiver(data['receiver'])
    return {'receiver': receiver,
            'transmissions': _sources(data['transmissions'], receiver['grid'], receiver['first'], receiver['last']),
            'conditions': conditions_of(data)}


def load_scenario(raw: bytes) -> dict:
    """Return the scenario of a rehearsal, validated.

    Its transmissions are the objects of a pilot protocol, each one lying
    inside the recorded period and on a frequency of the receiver's grid; an
    emitting one also says its bandwidth and level. The conditions of the
    protocol are passed to the report as they are.
    """
    try:
        artifact = read_envelope(raw, 'Некорректный артефакт сценария')
        _require(artifact['format'] == FORMAT, 'Нужен артефакт сценария пилота')
        return _scenario(artifact['data'])
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError('Некорректный артефакт сценария') from exc


def protocol_of(scenario: dict) -> dict:
    """The ground truth of the rehearsal: the protocol artifact data of its transmissions.

    An emitting transmission brings the level of its source as the level it was
    transmitted with, and any transmission its position and its group of hops.
    """
    rows = []
    for source in scenario['transmissions']:
        row = {key: source[key] for key in ROW_KEYS}
        for key in OPTIONAL_KEYS:
            if source[key] is not None:
                row[key] = source[key]
        rows.append(row)
    protocol = {'transmissions': rows}
    if scenario['conditions'] is not None:
        protocol['conditions'] = scenario['conditions']
    return protocol


def _file(fmt: str, data: dict) -> bytes:
    """An artifact as a file a person can read, in the layout the export commands write."""
    return (json.dumps({'format': fmt, 'format_version': 1, 'data': data}, ensure_ascii=False, indent=2,
                       allow_nan=False) + '\n').encode('utf-8')


class _RehearsalAdapter(TinySASimulator):
    """The tinySA simulator on a scripted clock, with sources that transmit by a schedule.

    The noise and the profile of a source are those of the simulator. A bin is
    measured at one instant of its sweep, on a ramp from the first frequency to
    the last; a source is seen at a bin when its transmission covers that
    instant, ends included.
    """

    adapter_name = 'pilot-sim'

    def __init__(self, stream, sources: list[dict], origin, clock: Callable):
        super().__init__(stream, clock=clock)
        self._origin = origin
        self._grid = tuple(self.start_hz + round((self.stop_hz - self.start_hz) * index / (self.points - 1))
                           for index in range(self.points))
        self._sources = []
        # An object that does not emit has nothing to radiate: it is the negative control of the pilot.
        for source in sources:
            if not source['emitting']:
                continue
            half = max(source['bandwidth_hz'] / 2.0, 1.0)
            self._sources.append((source['frequency_hz'], half, source['level_dbm'],
                                  self._relative(source['start']), self._relative(source['end']),
                                  self._reach(source['frequency_hz'], half)))

    def _relative(self, moment) -> int:
        """A moment of the scenario in whole microseconds from its origin."""
        return (moment - self._origin) // _MOMENT

    def _reach(self, center_hz: int, half: float) -> tuple[int, int]:
        """The first and the last bin of the grid a source can raise."""
        low = high = self._grid.index(center_hz)
        while low > 0 and abs(self._grid[low - 1] - center_hz) <= half:
            low -= 1
        while high + 1 < len(self._grid) and abs(self._grid[high + 1] - center_hz) <= half:
            high += 1
        return low, high

    def poll(self) -> Sweep:
        started_at, ended_at = self._clock(), self._clock()
        levels = [self.noise_dbm + self._rng.gauss(0.0, self.noise_sigma_db) for _ in self._grid]
        begin, finish = self._relative(started_at), self._relative(ended_at)
        last = self.points - 1
        for center_hz, half, peak_dbm, from_us, till_us, (low, high) in self._sources:
            if from_us > finish or till_us < begin:
                continue
            for index in range(low, high + 1):
                # The instant of the bin as a fraction of the sweep, kept in whole numbers.
                moment = begin * last + (finish - begin) * index
                if not from_us * last <= moment <= till_us * last:
                    continue
                profile_db = 30.0 * (abs(self._grid[index] - center_hz) / half) ** 2
                levels[index] = max(levels[index], peak_dbm - profile_db)
        self._sequence += 1
        return Sweep(
            session_id=self.stream.session_id, stream_id=self.stream.id,
            interval=TimeInterval(started_at, ended_at), frequencies_hz=self._grid, levels=tuple(levels),
            level_unit='dBm', id=SWEEP_ID.format(self._sequence - 1),
            settings={'adapter': self.adapter_name, 'rbw_hz': self.rbw_hz, 'sequence': self._sequence,
                      'simulated': True, 'generator_output': 'off'},
        )


def _record(scenario: dict, threshold_dbm: float) -> dict:
    """Record the scenario through the session service; return the window with its occupancy."""
    receiver, sources = scenario['receiver'], scenario['transmissions']
    moments = []
    for number in range(receiver['sweeps']):
        start = receiver['first'] + timedelta(microseconds=int(receiver['step'] * number))
        moments += [start, start + timedelta(microseconds=int(receiver['length']))]
    position = iter(moments)
    service = SessionService(store=SQLiteSessionStore(':memory:'))
    try:
        session = service.create_session({
            'id': SESSION_ID, 'name': 'Репетиция пилота',
            'streams': [{
                'id': STREAM_ID, 'device': 'tinySA Ultra', 'role': 'spectrum_analyzer', 'level_unit': 'dBm',
                'port': 'sim://tinysa', 'capabilities': ['sweep'],
                'settings': {'adapter': 'tinysa-sim', 'start_hz': receiver['start_hz'],
                             'stop_hz': receiver['stop_hz'], 'points': receiver['points'],
                             'noise_dbm': receiver['noise_dbm'], 'noise_sigma_db': receiver['noise_sigma_db'],
                             'seed': receiver['seed'], 'period_s': 0, 'emitters': []},
            }],
        })
        adapter = _RehearsalAdapter(session.streams[0], sources, receiver['origin'], lambda: next(position))
        for _ in range(receiver['sweeps']):
            service.ingest_sweep(adapter.poll())
        # The anchor sits where the requested neighbours hold every sweep recorded.
        anchor = min(receiver['sweeps'] - 1, MAX_CONTEXT_NEIGHBOURS)
        return service.sweep_occupancy(SESSION_ID, {
            'sweep_id': SWEEP_ID.format(anchor), 'before': anchor,
            'after': receiver['sweeps'] - 1 - anchor, 'threshold_dbm': threshold_dbm})
    finally:
        service.close()


def rehearse(raw: bytes, threshold_dbm=None) -> dict:
    """Rehearse a pilot: return its recording window, its protocol and the report of both.

    The window is an occupancy export and the protocol a protocol artifact, so
    the report is what ``pilot_export`` writes for them. One scenario with one
    threshold records to the same bytes every time.
    """
    scenario = load_scenario(raw)
    threshold = threshold_value(threshold_dbm)
    if threshold is None:
        raise ValueError('Для репетиции пилота нужен порог dBm')
    window = _file(OCCUPANCY_FORMAT, _record(scenario, threshold))
    _require(len(window) <= MAX_ARTIFACT_BYTES,
             'Запись репетиции превышает 2 100 000 байт; уменьшите число точек или свипов')
    protocol = _file(PROTOCOL_FORMAT, protocol_of(scenario))
    return {'window': window, 'protocol': protocol, 'report': export_text(window, protocol)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Репетиция пилота по контрольным передачам на симуляторе, без оборудования')
    parser.add_argument('scenario', type=Path, help='артефакт сценария: что и когда передаётся')
    parser.add_argument('--threshold', metavar='DBM', required=True,
                        help='порог детектора в dBm, например --threshold=-75')
    parser.add_argument('--output-dir', type=Path, required=True,
                        help='новый каталог для window.json, protocol.json и report.txt; существующий каталог '
                             'не заменяется')
    args = parser.parse_args(argv)
    staging = None
    try:
        with args.scenario.open('rb') as source:
            raw = source.read(MAX_ARTIFACT_BYTES + 1)
        rehearsal = rehearse(raw, parse_threshold(args.threshold))
        _require(not os.path.lexists(args.output_dir),
                 f'Не записываю: {args.output_dir} уже существует; выберите новый каталог')
        # The rehearsal is written whole or not at all: the files are staged and the directory is renamed.
        staging = Path(tempfile.mkdtemp(prefix='.pilot-rehearsal-', dir=args.output_dir.parent))
        for name, payload in zip(FILES, (rehearsal['window'], rehearsal['protocol'],
                                         rehearsal['report'].encode('utf-8'))):
            with (staging / name).open('wb') as target:
                target.write(payload); target.flush(); os.fsync(target.fileno())
        os.replace(staging, args.output_dir)
    except (OSError, ValueError) as exc:
        print(f'Ошибка репетиции: {exc}', file=sys.stderr)
        return 2
    finally:
        if staging is not None:
            # A staging directory of this run only: it is removed when the rehearsal did not leave it.
            shutil.rmtree(staging, ignore_errors=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
