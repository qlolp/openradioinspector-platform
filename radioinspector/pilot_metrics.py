"""Pilot metrics for controlled transmissions against one recorded sweep window.

A pilot does not infer the intercept of a transmission from the sweep speed: it
transmits with a known start, end, frequency and class, records, and counts
what was seen. The detector here is the plain one of the occupancy summary — a
sweep sample strictly above a threshold — and the recording is one validated
sweep window. Detection completeness is reported per class with its counts and
an interval, the latency as a bracket (the instant of a sample inside its sweep
is not recorded), and the alerts nobody transmitted as false alarms. Next to
every completeness stands the timing-only estimate of ``sweep_intercept``: the
pilot measures what that estimate only bounds.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR
import math
import statistics
from bisect import bisect_left, bisect_right
from datetime import timedelta
from typing import Any

from .contracts import parse_time
from .observation_conclusion import threshold_value
from .report_text import (
    BINS, EVENTS, HOPS, OBJECTS, SWEEPS, decimal_text, frequency_text, percent_text, plain_text, plural, shown,
)
from .sweep_context import MAX_CONTEXT_ID_LENGTH, MAX_FREQUENCY_HZ
from .sweep_intercept import summarize_intercept, validate_intercept_request

METHOD = 'controlled_transmission_metrics'
MAX_TRANSMISSIONS = 2000
MAX_CLASS_CHARS = 64
# Two-sided 95 % quantile of the normal distribution, for the Wilson interval of a share.
Z95 = 1.959963984540054
# A rate per day is scaled from a recording at least this long; a shorter one gives no rate.
MIN_RATE_SECONDS = 3600
MAX_EXAMPLES = 5
MICROSECOND = timedelta(microseconds=1)
ROW_KEYS = {'id', 'class', 'started_at', 'ended_at', 'frequency_hz', 'emitting'}
# What an object of the protocol may say in addition: the level it was transmitted with, where it
# stood, and the transmitter whose hops it is one of.
OPTIONAL_KEYS = ('level_dbm', 'position', 'group')
MAX_LABEL_CHARS = 64
# The conditions a pilot is compared under, with their names in the report.
CONDITION_LABELS = (
    ('receiver', 'Приёмник'), ('serial_number', 'Серийный номер'), ('firmware', 'Прошивка'),
    ('gain', 'Усиление'), ('antenna', 'Антенна'), ('site', 'Площадка'), ('time_source', 'Источник времени'),
    ('software', 'ПО'), ('notes', 'Заметка'),
)
MAX_CONDITION_CHARS = 120

# What the metrics of one pilot run do not establish.
LIMITS = (
    ('detector',
     'Детектор — один отсчёт строго выше порога; другие детекторы продукта в этом прогоне не участвовали.'),
    ('latency_bracket',
     'Задержка дана интервалом: момент отсчёта внутри свипа в записи не сохранён.'),
    ('one_frequency',
     'Каждый объект протокола — на одной частоте сетки записи; сигналы шире шага сетки не оценивались.'),
    ('close_transmissions',
     'Передачи на одной частоте, попавшие в один свип, не различаются: свип, увидевший одну из них, '
     'засчитывается каждой.'),
    ('conditions',
     'Полнота относится к этим передачам в этих условиях: на другие уровни, частоты и время она не переносится.'),
    ('counts',
     'Смотрите число переданных и интервал 95 %: при малом числе передач оценка широка.'),
    ('timing_estimate',
     'Расчётные границы по времени — не измерение: они считают только интервалы свипов и предполагают '
     'сигнал, который детектор видит.'),
    ('false_alarm_meaning',
     'Ложная тревога здесь — отсчёт выше порога, которого протокол не объясняет: легальный сигнал, '
     'не внесённый в протокол, тоже попадает в это число.'),
)
NO_RATE_TEXT = 'Запись короче часа: ложные тревоги в сутки не пересчитывались.'
NO_CONDITIONS_TEXT = ('Условия пилота в протоколе не записаны: к какому приёмнику, антенне и площадке '
                      'относится полнота, неизвестно.')
HOP_TEXT = ('Доля пойманных скачков — счёт по записи, а не вероятность: число пойманных зависит от моментов '
            'отсчётов внутри свипов.')


def _transmission(row: Any, seen: set) -> dict:
    if (not isinstance(row, dict) or not ROW_KEYS <= set(row)
            or set(row) - ROW_KEYS - set(OPTIONAL_KEYS)):
        raise ValueError('Каждый объект протокола содержит id, class, started_at, ended_at, frequency_hz и '
                         'emitting и может содержать ещё level_dbm, position и group')
    for key, limit in (('id', MAX_CONTEXT_ID_LENGTH), ('class', MAX_CLASS_CHARS)):
        value = row[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f'{key} должен быть непустой строкой не длиннее {limit} символов')
    if row['id'] in seen:
        raise ValueError('id объектов протокола должны быть различными')
    seen.add(row['id'])
    if type(row['emitting']) is not bool:
        raise ValueError('emitting должен быть true или false')
    hz = row['frequency_hz']
    if type(hz) is not int or not 0 <= hz <= MAX_FREQUENCY_HZ:
        raise ValueError('frequency_hz должен быть целым числом герц в безопасном диапазоне')
    try:
        # The message of the core carries the spoiled value: it is not repeated here.
        start, end = parse_time(row['started_at']), parse_time(row['ended_at'])
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError('Время объекта протокола должно быть ISO-строкой UTC с началом и окончанием') from exc
    if end <= start:
        raise ValueError('ended_at объекта протокола должен быть позже started_at')
    extra = {key: None for key in OPTIONAL_KEYS}
    if 'level_dbm' in row:
        try:
            valid = type(row['level_dbm']) in (int, float) and math.isfinite(row['level_dbm'])
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError('level_dbm должен быть конечным числом dBm')
        extra['level_dbm'] = float(row['level_dbm'])
    for key in ('position', 'group'):
        value = row.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > MAX_LABEL_CHARS):
            raise ValueError(f'{key} должен быть непустой строкой не длиннее {MAX_LABEL_CHARS} символов')
        extra[key] = value
    # An object that does not emit transmits at no level and hops nowhere.
    if not row['emitting'] and (extra['level_dbm'] is not None or extra['group'] is not None):
        raise ValueError('Неизлучающий объект протокола не задаёт level_dbm и group')
    return {'id': row['id'], 'class': row['class'], 'start': start, 'end': end,
            'frequency_hz': hz, 'emitting': row['emitting'], **extra}


def conditions_of(protocol: dict) -> dict | None:
    """The conditions recorded in a protocol, validated; None when the protocol records none.

    Every condition is a short text: the receiver, its serial number and firmware,
    the gain, the antenna, the site, the source of time, the software and a note.
    """
    value = protocol.get('conditions')
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {key for key, _ in CONDITION_LABELS}:
        raise ValueError('conditions должен быть объектом с ключами receiver, serial_number, firmware, gain, '
                         'antenna, site, time_source, software и notes')
    recorded = {}
    for key, _ in CONDITION_LABELS:
        if key not in value:
            continue
        text = value[key]
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_CONDITION_CHARS:
            raise ValueError(f'Условие {key} должно быть непустой строкой не длиннее {MAX_CONDITION_CHARS} символов')
        recorded[key] = text
    return recorded or None


def validate_protocol(data: Any) -> list[dict]:
    """Return the objects of a pilot protocol, validated.

    Each object is a continuous transmission on one frequency, or an object
    that does not emit at all: the negative control of the pilot. An emitting
    object may also say the level it was transmitted with, where it stood and
    the transmitter whose hops it is one of. Whether the recording can see an
    object at all is checked against the recording, by ``score_pilot``.
    """
    if (not isinstance(data, dict) or not {'transmissions'} <= set(data)
            or set(data) - {'transmissions', 'conditions'}):
        raise ValueError('Протокол должен содержать transmissions и может содержать ещё conditions')
    # The conditions are checked before the list: they belong to the envelope, not to one object.
    conditions_of(data)
    rows = data['transmissions']
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TRANSMISSIONS:
        raise ValueError(f'transmissions должен быть списком из 1–{MAX_TRANSMISSIONS} объектов протокола')
    seen = set()
    return [_transmission(row, seen) for row in rows]


def protocol_durations(protocol: dict) -> list[float]:
    """The distinct durations of the objects of a protocol, shortest first.

    A window read from an occupancy export needs durations to carry its timing
    estimates. For a pilot the objects of the protocol are the natural ones.
    What the core cannot take as durations is refused here, so that the reader
    is told to name them instead of receiving a complaint about a list it never
    passed.
    """
    durations = sorted({_seconds(row['end'] - row['start']) for row in validate_protocol(protocol)})
    try:
        validate_intercept_request(
            {'sweep_id': 'durations', 'before': 0, 'after': 0, 'durations_seconds': durations}
        )
    except ValueError as exc:
        raise ValueError('Из длительностей передач протокола не вышел список для записи: задайте длительности '
                         'ключом --durations') from exc
    return durations


def wilson_interval(detected: int, total: int) -> list[float]:
    """The 95 % Wilson interval of a share: it stays wide with a few trials, as it should."""
    ratio = detected / total
    scale = 1 + Z95 * Z95 / total
    center = (ratio + Z95 * Z95 / (2 * total)) / scale
    radius = Z95 * math.sqrt((ratio * (1 - ratio) + Z95 * Z95 / (4 * total)) / total) / scale
    # The closed forms at the edges: without a success the lower bound is 0, with all of them the upper
    # bound is 1. The formula in floats may miss them by a digit: 20 of 20 gave 0.9999999999999999.
    lower = 0.0 if not detected else center - radius
    upper = 1.0 if detected == total else center + radius
    return [max(0.0, lower), min(1.0, upper)]


def _spread(values: list, microseconds: bool = False) -> dict:
    """The least, the median and the largest of the values; all None without values.

    Latencies are mediated in whole microseconds: the mean of two floats is
    not the mean of the numbers they stand for, and it printed 0.075 s as
    0.07500000000000001.
    """
    if not values:
        return {'min': None, 'median': None, 'max': None}
    middle = statistics.median([round(value * 1_000_000) for value in values]) if microseconds else statistics.median(values)
    return {'min': min(values), 'median': middle / 1_000_000 if microseconds else middle, 'max': max(values)}


def _seconds(span: timedelta) -> float:
    """A span of the record in seconds, in whole microseconds: the resolution of the record."""
    return (span // MICROSECOND) / 1_000_000


def _window_times(window: dict) -> tuple:
    """The sweeps of a validated recording with their starts and ends, checked for order."""
    items = window['items']
    if not items:
        raise ValueError('Запись пустая: метрики пилота не считаются')
    starts = [parse_time(item['interval']['started_at']) for item in items]
    ends = [parse_time(item['interval']['ended_at']) for item in items]
    if any(end < start for start, end in zip(starts, ends)) or any(b < a for a, b in zip(starts, starts[1:])):
        raise ValueError('Свипы записи должны быть упорядочены по времени начала с корректными интервалами')
    return items, starts, ends


def _check_observed(rows: list, items: list, starts: list, ends: list, grid: list) -> tuple:
    """Refuse what the recording could not see: outside its period, or off its grid.

    Returns the first and the last sweep of the period and, for each frequency
    of the grid, its bins: a frequency may occur more than once, and each of its
    bins observes the object.
    """
    first = min(range(len(items)), key=lambda s: (starts[s], items[s]['id']))
    last = max(range(len(items)), key=lambda s: (ends[s], items[s]['id']))
    if any(row['start'] < starts[first] or row['end'] > ends[last] for row in rows):
        raise ValueError('Объект протокола вне периода записи: вне записи его увидеть не могли')
    bins_of: dict[int, list[int]] = {}
    for index, hz in enumerate(grid):
        bins_of.setdefault(hz, []).append(index)
    if any(row['frequency_hz'] not in bins_of for row in rows):
        raise ValueError('Объект протокола на частоте вне сетки записи: свип её не измеряет')
    return first, last, bins_of


def _check_hops(rows: list) -> None:
    """A transmitter hops one frequency at a time: the hops of one group do not overlap in time."""
    groups = {}
    for row in rows:
        if row['group'] is not None:
            groups.setdefault(row['group'], []).append(row)
    for hops in groups.values():
        ordered = sorted(hops, key=lambda row: (row['start'], row['id']))
        if any(later['start'] < earlier['end'] for earlier, later in zip(ordered, ordered[1:])):
            raise ValueError('Скачки одной группы не должны пересекаться по времени')


def _prefix_max_ends(ends: list) -> list:
    result = []
    current = None
    for end in ends:
        current = end if current is None or end > current else current
        result.append(current)
    return result


def _overlap_bounds(row: dict, starts: list, prefix_max_ends: list) -> range:
    lo = bisect_left(prefix_max_ends, row['start'])
    hi = bisect_right(starts, row['end'])
    return range(lo, hi)


def _detect(
    row: dict, items: list, starts: list, ends: list, prefix_max_ends: list, above: list, bins: list
) -> list:
    """The sweeps that hold a sample above the threshold at the frequency of the object.

    Only the sweeps overlapping the object count. The intervals are closed: a
    sweep that only touches the object may still hold its sample.
    """
    hits = []
    for s in _overlap_bounds(row, starts, prefix_max_ends):
        if max(starts[s], row['start']) <= min(ends[s], row['end']):
            seen_here = [index for index in bins if index in above[s]]
            if seen_here:
                hits.append((s, seen_here))
    return hits


def _measured(row: dict, hits: list, items: list, starts: list, ends: list, window: dict, estimates: dict) -> dict:
    """The result of one emitting object: detected or missed, with its latency bracket."""
    duration = _seconds(row['end'] - row['start'])
    if duration not in estimates:
        estimate = summarize_intercept(window, [duration])['intercept'][0]
        estimates[duration] = {'at_least': estimate['lower'], 'at_most': estimate['upper']}
    detected = [s for s, _ in hits]
    # The earliest of the detecting sweeps; the sample lies somewhere inside it.
    earliest = min(detected, key=lambda s: (starts[s], items[s]['id'])) if detected else None
    return {
        'id': row['id'],
        'class': row['class'],
        'frequency_hz': row['frequency_hz'],
        'level_dbm': row['level_dbm'],
        'position': row['position'],
        'group': row['group'],
        'duration_seconds': duration,
        'detected': bool(detected),
        'detecting_sweeps': len(detected),
        # The latency is a bracket, not a number: the instant of the sample is not recorded.
        'latency_min_seconds': _seconds(max(starts[earliest], row['start']) - row['start']) if detected else None,
        'latency_max_seconds': _seconds(min(ends[earliest], row['end']) - row['start']) if detected else None,
        'timing': estimates[duration],
    }


def _completeness(mine: list) -> dict:
    """Detection completeness of a group of transmissions, with what a few trials leave uncertain."""
    found = [entry for entry in mine if entry['detected']]
    lowers = [entry['timing']['at_least'] for entry in mine]
    uppers = [entry['timing']['at_most'] for entry in mine]
    return {
        'transmitted': len(mine),
        'detected': len(found),
        'pd': len(found) / len(mine),
        'wilson_95': wilson_interval(len(found), len(mine)),
        'missed': [entry['id'] for entry in mine if not entry['detected']],
        'detecting_sweeps': _spread([entry['detecting_sweeps'] for entry in found]),
        'latency_min_seconds': _spread([entry['latency_min_seconds'] for entry in found], microseconds=True),
        'latency_max_seconds': _spread([entry['latency_max_seconds'] for entry in found], microseconds=True),
        # None without cycles of review: there is nothing to compare the share with.
        'timing_at_least_median': statistics.median(lowers) if None not in lowers else None,
        'timing_at_most_median': statistics.median(uppers) if None not in uppers else None,
    }


def _breakdowns(transmissions: list) -> dict:
    """Completeness by class, always, and by level and by position where the protocol says them.

    Easy and hard cases are not averaged into one number: a class, a level and a
    position are counted each on its own.
    """
    classes, levels, positions = {}, {}, {}
    for entry in transmissions:
        classes.setdefault(entry['class'], []).append(entry)
        if entry['level_dbm'] is not None:
            levels.setdefault(entry['level_dbm'], []).append(entry)
        if entry['position'] is not None:
            positions.setdefault(entry['position'], []).append(entry)
    return {
        'classes': {name: _completeness(classes[name]) for name in sorted(classes)},
        # None when no transmission says its level or its position: there is nothing to break down.
        'levels': {decimal_text(level): _completeness(levels[level]) for level in sorted(levels)} or None,
        'positions': {name: _completeness(positions[name]) for name in sorted(positions)} or None,
    }


def _by_group(rows: list, measured: list) -> dict | None:
    """The hops of every transmitter, caught and missed; None where the protocol has no groups.

    ``rows`` are the emitting objects of the protocol and ``measured`` their
    results, in the same order. The hops of one transmitter are counted, not
    turned into a probability: they are not independent trials. The first hop
    caught is placed by a bracket counted from the first hop of the transmitter.
    """
    groups = {}
    for row, entry in zip(rows, measured):
        if row['group'] is not None:
            groups.setdefault(row['group'], []).append((row, entry))
    if not groups:
        return None
    result = {}
    for name in sorted(groups):
        # The hops in time, then by id: one transmitter hops one frequency at a time.
        hops = sorted(groups[name], key=lambda pair: (pair[0]['start'], pair[0]['id']))
        found = [pair for pair in hops if pair[1]['detected']]
        lower = upper = None
        if found:
            # Whole microseconds, so that the bracket is summed without the noise of floats.
            shift = (found[0][0]['start'] - hops[0][0]['start']) // MICROSECOND
            lower = (round(found[0][1]['latency_min_seconds'] * 1_000_000) + shift) / 1_000_000
            upper = (round(found[0][1]['latency_max_seconds'] * 1_000_000) + shift) / 1_000_000
        result[name] = {
            'hops': len(hops), 'caught': len(found), 'share': len(found) / len(hops),
            'missed': [entry['id'] for _, entry in hops if not entry['detected']],
            'first_hop_latency_min_seconds': lower, 'first_hop_latency_max_seconds': upper,
        }
    return result


def _alerts(items: list, grid: list, above: list, explained: list, starts: list, observation: float) -> dict:
    """The samples above the threshold, and those of them that no emitting object explains."""
    unexplained = [above[s] - explained[s] for s in range(len(items))]
    per_bin = [0] * len(grid)
    examples = []
    for s, rest in enumerate(unexplained):
        for index in rest:
            per_bin[index] += 1
            examples.append((starts[s], items[s]['id'], index))
    false = sum(len(rest) for rest in unexplained)
    return {
        'above_threshold': sum(len(rest) for rest in above),
        'explained': sum(len(rest) for rest in explained),
        'false': false,
        'per_bin': per_bin,
        'top_bins': [
            {'offset': index, 'frequency_hz': grid[index], 'count': per_bin[index]}
            for index in sorted(range(len(grid)), key=lambda index: (-per_bin[index], index))[:MAX_EXAMPLES]
            if per_bin[index]
        ],
        'first': [
            {'sweep_id': sweep_id, 'frequency_hz': grid[index]}
            for _, sweep_id, index in sorted(examples)[:MAX_EXAMPLES]
        ],
        'observation_seconds': observation,
        # A rate per day is scaled from a recording at least an hour long; a shorter one gives none.
        'per_day': false * 86400 / observation if observation >= MIN_RATE_SECONDS else None,
    }


def list_events(window: dict, protocol: dict | None = None, threshold_dbm: Any = None) -> dict:
    """Every sample of a window strictly above a threshold, with what explains it.

    An event is one sample: its sweep, its bin, the frequency and the level.
    Its time is the interval of the sweep, for the instant of the sample inside
    it is not recorded. With a protocol every event names the emitting objects
    that explain it and the objects that do not emit while it covers: a sample
    is explained by every object at its frequency that overlaps its sweep, as in
    ``score_pilot``. Without a protocol nothing is explained and nothing is a
    false alarm: the protocol was not given.
    """
    threshold = threshold_value(threshold_dbm)
    if threshold is None:
        raise ValueError('Для событий по порогу нужен порог dBm')
    items, starts, ends = _window_times(window)
    grid = window['frequencies_hz']
    with_protocol = protocol is not None
    explained: list[dict] = [{} for _ in items]
    controlled: list[dict] = [{} for _ in items]
    if with_protocol:
        # The protocol is checked the way the pilot checks it: one protocol, one verdict.
        rows = validate_protocol(protocol)
        _, _, bins_of = _check_observed(rows, items, starts, ends, grid)
        _check_hops(rows)
        prefix_max_ends = _prefix_max_ends(ends)
        for row in rows:
            marks = explained if row['emitting'] else controlled
            for s in _overlap_bounds(row, starts, prefix_max_ends):
                if max(starts[s], row['start']) <= min(ends[s], row['end']):
                    for index in bins_of[row['frequency_hz']]:
                        marks[s].setdefault(index, []).append(row['id'])
    events = []
    for s, item in enumerate(items):
        for index, level in enumerate(item['levels']):
            if level > threshold:
                event = {'sweep_id': item['id'], 'offset': item['offset'], 'interval': dict(item['interval']),
                         'bin_index': index, 'frequency_hz': grid[index], 'level_dbm': level}
                if with_protocol:
                    event['explained_by'] = explained[s].get(index, [])
                    event['control_of'] = controlled[s].get(index, [])
                events.append(event)
    explained_count = sum(1 for event in events if event['explained_by']) if with_protocol else None
    return {
        'events': events,
        'summary': {
            'events': len(events),
            'samples': len(items) * len(grid),
            'above_fraction': len(events) / (len(items) * len(grid)),
            'sweeps_with_events': len({event['sweep_id'] for event in events}),
            # None without a protocol: there is nothing to explain with, and no false alarm either.
            'explained': explained_count,
            'unexplained': len(events) - explained_count if with_protocol else None,
            'on_controls': sum(1 for event in events if event['control_of'] and not event['explained_by'])
            if with_protocol else None,
        },
    }


def score_pilot(window: dict, protocol: dict, threshold_dbm: Any = None) -> dict:
    """Score the objects of a pilot protocol against a validated window.

    ``protocol`` is the data of a protocol artifact; it is validated here. An
    emitting object is detected when a sweep that overlaps it has a sample
    strictly above the threshold at its frequency. Every object must lie inside
    the recorded period and on a frequency of the grid: outside them nothing
    was observed, and a share over such objects would tell nothing.
    """
    threshold = threshold_value(threshold_dbm)
    if threshold is None:
        raise ValueError('Для метрик пилота нужен порог dBm')
    items, starts, ends = _window_times(window)
    grid = window['frequencies_hz']
    rows = validate_protocol(protocol)
    first, last, bins_of = _check_observed(rows, items, starts, ends, grid)
    _check_hops(rows)
    prefix_max_ends = _prefix_max_ends(ends)
    above = [{index for index, level in enumerate(item['levels']) if level > threshold} for item in items]
    explained = [set() for _ in items]
    controlled = [set() for _ in items]
    estimates: dict[float, dict] = {}
    distinct_durations = sorted({_seconds(row['end'] - row['start']) for row in rows if row['emitting']})
    for offset in range(0, len(distinct_durations), 16):
        chunk = distinct_durations[offset:offset + 16]
        for entry in summarize_intercept(window, chunk)['intercept']:
            estimates[entry['seconds']] = {'at_least': entry['lower'], 'at_most': entry['upper']}
    emitting, transmissions = [], []
    for row in rows:
        hits = _detect(row, items, starts, ends, prefix_max_ends, above, bins_of[row['frequency_hz']])
        marks = explained if row['emitting'] else controlled
        for s, seen_here in hits:
            marks[s].update(seen_here)
        if row['emitting']:
            emitting.append(row)
            transmissions.append(_measured(row, hits, items, starts, ends, window, estimates))
    observation = _seconds(ends[last] - starts[first])
    alerts = _alerts(items, grid, above, explained, starts, observation)
    conditions = conditions_of(protocol)
    groups = _by_group(emitting, transmissions)
    limits = [{'code': code, 'text': text} for code, text in LIMITS]
    if conditions is None:
        limits.append({'code': 'no_conditions', 'text': NO_CONDITIONS_TEXT})
    if groups is not None:
        limits.append({'code': 'hop_share', 'text': HOP_TEXT})
    if alerts['false'] and observation < MIN_RATE_SECONDS:
        limits.append({'code': 'no_rate', 'text': NO_RATE_TEXT})
    return {
        'method': METHOD,
        'threshold_dbm': threshold,
        'comparison': 'strictly_greater',
        'recording': {
            'started_at': items[first]['interval']['started_at'],
            'ended_at': items[last]['interval']['ended_at'],
            'duration_seconds': observation,
            'sweeps': len(items),
            'bins': len(grid),
            'min_hz': grid[0],
            'max_hz': grid[-1],
            'level_unit': window['level_unit'],
        },
        'protocol': {'objects': len(rows), 'emitting': len(transmissions)},
        'conditions': conditions,
        **_breakdowns(transmissions),
        'groups': groups,
        # An alert on an object that does not emit is not explained: the negative control counts them.
        'negative_controls': {
            'objects': len(rows) - len(transmissions),
            'events': sum(len(controlled[s] - explained[s]) for s in range(len(items))),
        },
        'alerts': alerts,
        'transmissions': transmissions,
        'not_established': limits,
    }


def _number(share: float) -> str:
    """A measured share in percent with one fractional digit, without the sign: an estimate, not a bound."""
    return f'{share * 100:.1f}'.rstrip('0').rstrip('.')


def measured_percent(share: float) -> str:
    """A measured share in percent with one fractional digit: an estimate, not a bound."""
    return _number(share) + ' %'


def bound_percent(share: float, rounding: str) -> str:
    """A bound in percent, rounded outwards, with the sign and without the unit."""
    return percent_text(share, rounding).removesuffix(' %')


def _class_text(name: str, entry: dict) -> str:
    lower, upper = entry['wilson_95']
    parts = [
        f"- {plain_text(name)}: обнаружено {entry['detected']} из {entry['transmitted']} "
        f"({measured_percent(entry['pd'])}, интервал 95 %: {_number(lower)}–{_number(upper)} %)",
    ]
    least, most = entry['timing_at_least_median'], entry['timing_at_most_median']
    parts.append('расчёт по времени не оценивается' if least is None else
                 f"расчёт по времени {bound_percent(least, ROUND_FLOOR)}–{bound_percent(most, ROUND_CEILING)} %")
    if entry['missed']:
        listed = ', '.join(shown(identifier) for identifier in entry['missed'][:MAX_EXAMPLES])
        parts.append('пропущены: ' + listed
                     + (f' и ещё {len(entry["missed"]) - MAX_EXAMPLES}' if len(entry['missed']) > MAX_EXAMPLES else ''))
    if not entry['detected']:
        parts.append('задержка не измерена')
    else:
        sweeps = entry['detecting_sweeps']
        parts.append(f"увидели {plural(sweeps['min'], *SWEEPS)}" if sweeps['min'] == sweeps['max'] else
                     f"увидели от {sweeps['min']} до {sweeps['max']} свипов (медиана {sweeps['median']})")
        # The lower and the upper bound of the latency are summed each by its median.
        parts.append(f"задержка от {decimal_text(entry['latency_min_seconds']['median'])} до "
                     f"{decimal_text(entry['latency_max_seconds']['median'])} с (медианы), наибольшая "
                     f"возможная {decimal_text(entry['latency_max_seconds']['max'])} с")
    return '; '.join(parts) + '.'


def _recording_text(result: dict) -> str:
    recording, protocol = result['recording'], result['protocol']
    unit = plain_text(recording['level_unit'])
    return (
        f"Запись: с {recording['started_at']} по {recording['ended_at']}, "
        f"{decimal_text(recording['duration_seconds'])} с; {plural(recording['sweeps'], *SWEEPS)}; диапазон "
        f"{frequency_text(recording['min_hz'])}–{frequency_text(recording['max_hz'])}, "
        f"{plural(recording['bins'], *BINS)}; уровни в {unit}. Детектор — отсчёт строго выше порога "
        f"{decimal_text(result['threshold_dbm'])} {unit}. Протокол: {plural(protocol['objects'], *OBJECTS)}, "
        f"из них излучают {protocol['emitting']}."
    )


def _alerts_text(alerts: dict) -> list[str]:
    text = (f"Ложные тревоги. Отсчётов выше порога {alerts['above_threshold']}: протокол объясняет "
            f"{alerts['explained']}, без объяснения {alerts['false']}")
    if alerts['false']:
        listed = ', '.join(f"{frequency_text(entry['frequency_hz'])} — {entry['count']}"
                           for entry in alerts['top_bins'])
        text += f' ({listed})'
        earliest = ', '.join(f"свип {shown(entry['sweep_id'])}, {frequency_text(entry['frequency_hz'])}"
                             for entry in alerts['first'])
        text += f'; первые: {earliest}'
    text += '.'
    if alerts['per_day'] is not None:
        # A rate per day comes from the limits when the recording is too short to give one.
        text += f" В сутки: {decimal_text(alerts['per_day'])}."
    return [text, '']


def _negative_text(controls: dict) -> str:
    return (f"Отрицательный контроль. Неизлучающих {plural(controls['objects'], *OBJECTS)}; отсчётов выше "
            f"порога на них без объяснения протоколом — {plural(controls['events'], *EVENTS)}.")


def _group_text(name: str, entry: dict) -> str:
    parts = [f"- {shown(name)}: поймано {entry['caught']} из {plural(entry['hops'], *HOPS)}"]
    if entry['missed']:
        listed = ', '.join(shown(identifier) for identifier in entry['missed'][:MAX_EXAMPLES])
        parts[0] += '; пропущены: ' + listed
        if len(entry['missed']) > MAX_EXAMPLES:
            parts[0] += f' и ещё {len(entry["missed"]) - MAX_EXAMPLES}'
    if entry['first_hop_latency_min_seconds'] is None:
        parts.append('ни один скачок не пойман')
    else:
        parts.append(f"первый пойман через {decimal_text(entry['first_hop_latency_min_seconds'])}–"
                     f"{decimal_text(entry['first_hop_latency_max_seconds'])} с после начала первого")
    return '; '.join(parts) + '.'


def _breakdown_text(title: str, groups: dict | None, named) -> list[str]:
    if not groups:
        return []
    # Every breakdown is a paragraph of its own.
    return ['', title, *(_class_text(named(name), entry) for name, entry in groups.items())]


def _conditions_text(conditions: dict | None) -> list[str]:
    if conditions is None:
        return []
    return ['Условия пилота.',
            *(f"- {label}: {plain_text(conditions[key])}" for key, label in CONDITION_LABELS if key in conditions),
            '']


def render_pilot(result: dict) -> str:
    """Return the metrics as Russian text for a report of the pilot.

    Every count of the text is in the result, and nothing is rounded into a
    claim: a share comes with its counts and its interval, a latency with its
    bracket. Identifiers come out as JSON strings, so a file cannot add a line
    of its own.
    """
    emitting = bool(result['classes'])
    return '\n'.join([
        'Метрики пилота по контрольным передачам',
        '',
        'Сравнивает то, что увидел детектор по записи, с тем, что передавалось по протоколу. '
        'Относится к этим передачам в этих условиях и на другие не переносится.',
        '',
        _recording_text(result),
        '',
        *_conditions_text(result['conditions']),
        'Полнота обнаружения по классам.',
        *(_class_text(name, entry) for name, entry in result['classes'].items()),
        *(('Излучающих передач в протоколе нет: полнота не оценивается.',) if not emitting else ()),
        *_breakdown_text('Полнота обнаружения по уровням.', result['levels'], lambda level: f'уровень {level} dBm'),
        *_breakdown_text('Полнота обнаружения по положениям.', result['positions'], lambda name: f'положение {name}'),
        *(('', 'Скачки частоты.', *(_group_text(name, entry) for name, entry in result['groups'].items()))
          if result['groups'] is not None else ()),
        '',
        *_alerts_text(result['alerts']),
        _negative_text(result['negative_controls']),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in result['not_established']),
        '',
    ])
