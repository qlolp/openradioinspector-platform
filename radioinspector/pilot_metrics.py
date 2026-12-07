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
from datetime import timedelta
from typing import Any

from .contracts import parse_time
from .observation_conclusion import threshold_value
from .report_text import (
    BINS, EVENTS, OBJECTS, SWEEPS, decimal_text, frequency_text, percent_text, plain_text, plural, shown,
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

# What the metrics of one pilot run do not establish.
LIMITS = (
    ('detector',
     'Детектор — один отсчёт строго выше порога; другие детекторы продукта в этом прогоне не участвовали.'),
    ('latency_bracket',
     'Задержка дана интервалом: момент отсчёта внутри свипа в записи не сохранён.'),
    ('one_frequency',
     'Каждый объект протокола — на одной частоте сетки записи; скачки частоты и сигналы шире шага сетки '
     'не оценивались.'),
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


def _transmission(row: Any, seen: set) -> dict:
    if not isinstance(row, dict) or set(row) != ROW_KEYS:
        raise ValueError('Каждый объект протокола содержит только id, class, started_at, ended_at, '
                         'frequency_hz и emitting')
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
    return {'id': row['id'], 'class': row['class'], 'start': start, 'end': end,
            'frequency_hz': hz, 'emitting': row['emitting']}


def validate_protocol(data: Any) -> list[dict]:
    """Return the objects of a pilot protocol, validated.

    Each object is a continuous transmission on one frequency, or an object
    that does not emit at all: the negative control of the pilot. Whether the
    recording can see an object at all is checked against the recording, by
    ``score_pilot``.
    """
    if not isinstance(data, dict) or set(data) != {'transmissions'}:
        raise ValueError('Протокол должен содержать только transmissions')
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


def _wilson(detected: int, total: int) -> list[float]:
    """The 95 % Wilson interval of a share: it stays wide with a few trials, as it should."""
    ratio = detected / total
    scale = 1 + Z95 * Z95 / total
    center = (ratio + Z95 * Z95 / (2 * total)) / scale
    radius = Z95 * math.sqrt((ratio * (1 - ratio) + Z95 * Z95 / (4 * total)) / total) / scale
    return [max(0.0, center - radius), min(1.0, center + radius)]


def _spread(values: list) -> dict:
    """The least, the median and the largest of the values; all None without values."""
    if not values:
        return {'min': None, 'median': None, 'max': None}
    return {'min': min(values), 'median': statistics.median(values), 'max': max(values)}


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


def _detect(row: dict, items: list, starts: list, ends: list, above: list, bins: list) -> list:
    """The sweeps that hold a sample above the threshold at the frequency of the object.

    Only the sweeps overlapping the object count. The intervals are closed: a
    sweep that only touches the object may still hold its sample.
    """
    hits = []
    for s in range(len(items)):
        if max(starts[s], row['start']) <= min(ends[s], row['end']):
            seen_here = [index for index in bins if index in above[s]]
            if seen_here:
                hits.append((s, seen_here))
    return hits


def _measured(row: dict, hits: list, items: list, starts: list, ends: list, window: dict, estimates: dict) -> dict:
    """The result of one emitting object: detected or missed, with its latency bracket."""
    length = row['end'] - row['start']
    if length not in estimates:
        estimate = summarize_intercept(window, [_seconds(length)])['intercept'][0]
        estimates[length] = {'at_least': estimate['lower'], 'at_most': estimate['upper']}
    detected = [s for s, _ in hits]
    # The earliest of the detecting sweeps; the sample lies somewhere inside it.
    earliest = min(detected, key=lambda s: (starts[s], items[s]['id'])) if detected else None
    return {
        'id': row['id'],
        'class': row['class'],
        'frequency_hz': row['frequency_hz'],
        'duration_seconds': _seconds(length),
        'detected': bool(detected),
        'detecting_sweeps': len(detected),
        # The latency is a bracket, not a number: the instant of the sample is not recorded.
        'latency_min_seconds': _seconds(max(starts[earliest], row['start']) - row['start']) if detected else None,
        'latency_max_seconds': _seconds(min(ends[earliest], row['end']) - row['start']) if detected else None,
        'timing': estimates[length],
    }


def _by_class(transmissions: list) -> dict:
    """Detection completeness of every class, with what a few trials leave uncertain."""
    classes = {}
    for name in sorted({entry['class'] for entry in transmissions}):
        mine = [entry for entry in transmissions if entry['class'] == name]
        found = [entry for entry in mine if entry['detected']]
        lowers = [entry['timing']['at_least'] for entry in mine]
        uppers = [entry['timing']['at_most'] for entry in mine]
        classes[name] = {
            'transmitted': len(mine),
            'detected': len(found),
            'pd': len(found) / len(mine),
            'wilson_95': _wilson(len(found), len(mine)),
            'missed': [entry['id'] for entry in mine if not entry['detected']],
            'detecting_sweeps': _spread([entry['detecting_sweeps'] for entry in found]),
            'latency_min_seconds': _spread([entry['latency_min_seconds'] for entry in found]),
            'latency_max_seconds': _spread([entry['latency_max_seconds'] for entry in found]),
            # None without cycles of review: there is nothing to compare the share with.
            'timing_at_least_median': statistics.median(lowers) if None not in lowers else None,
            'timing_at_most_median': statistics.median(uppers) if None not in uppers else None,
        }
    return classes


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
    above = [{index for index, level in enumerate(item['levels']) if level > threshold} for item in items]
    explained = [set() for _ in items]
    controlled = [set() for _ in items]
    estimates: dict[int, dict] = {}
    transmissions = []
    for row in rows:
        hits = _detect(row, items, starts, ends, above, bins_of[row['frequency_hz']])
        marks = explained if row['emitting'] else controlled
        for s, seen_here in hits:
            marks[s].update(seen_here)
        if row['emitting']:
            transmissions.append(_measured(row, hits, items, starts, ends, window, estimates))
    observation = _seconds(ends[last] - starts[first])
    alerts = _alerts(items, grid, above, explained, starts, observation)
    limits = [{'code': code, 'text': text} for code, text in LIMITS]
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
        'classes': _by_class(transmissions),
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


def _measured_percent(share: float) -> str:
    return _number(share) + ' %'


def _bound_number(share: float, rounding: str) -> str:
    """A bound of the timing estimate in percent, rounded outwards, without the sign."""
    return percent_text(share, rounding).removesuffix(' %')


def _class_text(name: str, entry: dict) -> str:
    lower, upper = entry['wilson_95']
    parts = [
        f"- {plain_text(name)}: обнаружено {entry['detected']} из {entry['transmitted']} "
        f"({_measured_percent(entry['pd'])}, интервал 95 %: {_number(lower)}–{_number(upper)} %)",
    ]
    least, most = entry['timing_at_least_median'], entry['timing_at_most_median']
    parts.append('расчёт по времени не оценивается' if least is None else
                 f"расчёт по времени {_bound_number(least, ROUND_FLOOR)}–{_bound_number(most, ROUND_CEILING)} %")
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


def render_pilot(result: dict) -> str:
    """Return the metrics as Russian text for a report of the pilot.

    Every count of the text is in the result, and nothing is rounded into a
    claim: a share comes with its counts and its interval, a latency with its
    bracket. Identifiers come out as JSON strings, so a file cannot add a line
    of its own.
    """
    return '\n'.join([
        'Метрики пилота по контрольным передачам',
        '',
        'Сравнивает то, что увидел детектор по записи, с тем, что передавалось по протоколу. '
        'Относится к этим передачам в этих условиях и на другие не переносится.',
        '',
        _recording_text(result),
        '',
        'Полнота обнаружения по классам.',
        *(_class_text(name, entry) for name, entry in result['classes'].items()),
        *(('Излучающих передач в протоколе нет: полнота не оценивается.',)
          if not result['classes'] else ()),
        '',
        *_alerts_text(result['alerts']),
        _negative_text(result['negative_controls']),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in result['not_established']),
        '',
    ])
