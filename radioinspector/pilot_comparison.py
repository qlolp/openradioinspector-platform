"""Two pilots side by side: the same transmissions, two recordings, no verdict.

A pilot is compared with another pilot, not with a brochure: both transmit the
same objects, and each is scored against its own recording. The comparison
puts every number next to its counterpart and adds what one run alone has not:
the interval of the difference between two shares. It does not say which run is
better. The conditions of the two runs, their thresholds and small numbers stay
in view, and the verdict is the operator's.
"""

from __future__ import annotations

import copy
from decimal import ROUND_CEILING, ROUND_FLOOR
import math

from .pilot_metrics import (
    CONDITION_LABELS, HOPS, bound_percent, measured_percent, plural, validate_protocol, wilson_interval,
)
from .report_text import SWEEPS, decimal_text, plain_text, shown

METHOD = 'controlled_transmission_comparison'
SIDES = ('first', 'second')
TITLES = {'first': ('Первый', 'первого'), 'second': ('Второй', 'второго')}
# What a comparison of two runs does not establish, whatever it shows.
LIMITS = (
    ('no_verdict', 'Вердикт не выносит расчёт: он ставит числа рядом, а сравнивает оператор.'),
    ('independent_trials',
     'Интервал разности считает передачи независимыми испытаниями: расписание, привязанное к циклу свипов записи, '
     'это нарушает.'),
    ('zero_inside',
     'Ноль внутри интервала разности не означает равенства: при малом числе передач он внутри почти всегда.'),
    ('detector',
     'Детектор — один отсчёт строго выше порога в обоих прогонах; пороги и записи прогонов могут различаться.'),
    ('latency_bracket', 'Задержка дана интервалом: момент отсчёта внутри свипа в записи не сохранён.'),
    ('close_transmissions',
     'Передачи на одной частоте, попавшие в один свип, не различаются: свип, увидевший одну из них, '
     'засчитывается каждой.'),
    ('false_alarm_meaning',
     'Ложная тревога — отсчёт выше порога, которого протокол не объясняет: легальный сигнал, не внесённый '
     'в протокол, тоже попадает в это число.'),
)
DIFFERENT_CONDITIONS_TEXT = ('Условия прогонов различаются: разность относится к этим двум прогонам в этих '
                             'условиях, а не к приборам или программам самим по себе.')
NO_CONDITIONS_TEXT = ('Условия хотя бы одного прогона не записаны: к каким приёмникам, антеннам и площадкам '
                      'относятся числа, неизвестно.')


def _difference(one: dict, two: dict) -> dict:
    """The difference of two shares with its 95 % interval, built from their Wilson intervals.

    The interval of Newcombe: the difference less the reach of the first share
    down and of the second up; the difference plus the reach of the first up
    and of the second down. It is wide with a few trials, as it should be.
    """
    first, second = one['pd'], two['pd']
    low_one, high_one = wilson_interval(one['detected'], one['transmitted'])
    low_two, high_two = wilson_interval(two['detected'], two['transmitted'])
    reach = first - second
    lower, upper = reach - math.hypot(first - low_one, high_two - second), reach + math.hypot(high_one - first, second - low_two)
    # A share lies between 0 and 1, and so does the interval of a difference of two.
    lower, upper = max(-1.0, lower), min(1.0, upper)
    return {'first_minus_second': reach, 'newcombe_95': [lower, upper], 'excludes_zero': lower > 0 or upper < 0}


def _run(run: dict) -> dict:
    result = run['result']
    return {
        'recording': copy.deepcopy(result['recording']),
        'threshold_dbm': run['threshold_dbm'],
        'protocol': copy.deepcopy(result['protocol']),
        'false_alarms': result['alerts']['false'],
        'per_day': result['alerts']['per_day'],
    }


def compare_pilots(first: dict, second: dict) -> dict:
    """Put two scored pilots side by side; the two protocols must carry the same transmissions.

    ``first`` and ``second`` are two pilots as ``pilot_export.load_pilot``
    returns them: a recording, its protocol, the threshold and the metrics. A
    class of one run is compared with the same class of the other,
    transmission by transmission: a protocol that names other objects, or the
    same ones at other times, is refused. The conditions may differ — two
    receivers are what a comparison is for — and are carried side by side.
    """
    rows = [sorted(validate_protocol(run['protocol']), key=lambda row: row['id']) for run in (first, second)]
    if rows[0] != rows[1]:
        raise ValueError('Протоколы прогонов различаются: сравнивать можно прогоны с одними и теми же передачами')
    one, two = first['result'], second['result']
    classes = {}
    for name in sorted(one['classes']):
        classes[name] = {'first': copy.deepcopy(one['classes'][name]), 'second': copy.deepcopy(two['classes'][name]),
                         'difference': _difference(one['classes'][name], two['classes'][name])}
    conditions = {'first': copy.deepcopy(one['conditions']), 'second': copy.deepcopy(two['conditions'])}
    limits = [{'code': code, 'text': text} for code, text in LIMITS]
    if conditions['first'] is None or conditions['second'] is None:
        limits.append({'code': 'no_conditions', 'text': NO_CONDITIONS_TEXT})
    elif conditions['first'] != conditions['second']:
        limits.append({'code': 'different_conditions', 'text': DIFFERENT_CONDITIONS_TEXT})
    return {
        'method': METHOD,
        'runs': [_run(first), _run(second)],
        'conditions': conditions,
        'classes': classes,
        # The protocols are the same, so the groups of hops are: caught per transmitter in each run.
        'groups': None if one['groups'] is None else {
            name: {'first': {key: one['groups'][name][key] for key in ('hops', 'caught')},
                   'second': {key: two['groups'][name][key] for key in ('hops', 'caught')}}
            for name in sorted(one['groups'])},
        'false_alarms': {'first': one['alerts']['false'], 'second': two['alerts']['false']},
        'not_established': limits,
    }


def _run_text(title: str, run: dict) -> str:
    recording = run['recording']
    return (f"{title}: запись с {recording['started_at']} по {recording['ended_at']}, "
            f"{decimal_text(recording['duration_seconds'])} с; {plural(recording['sweeps'], *SWEEPS)}; "
            f"порог {decimal_text(run['threshold_dbm'])} {plain_text(recording['level_unit'])} (строго выше); "
            f"протокол: {run['protocol']['objects']} объектов, из них излучают {run['protocol']['emitting']}.")


def _conditions_text(conditions: dict) -> list[str]:
    one, two = conditions['first'], conditions['second']
    if one is None and two is None:
        return ['Условия пилота не записаны ни в одном прогоне: к каким приёмникам, антеннам и площадкам относятся '
                'числа, неизвестно.', '']
    value = lambda recorded, key: plain_text(recorded[key]) if recorded and key in recorded else '—'
    lines = ['Условия прогонов: первый | второй.']
    lines += [f"- {label}: {value(one, key)} | {value(two, key)}"
              for key, label in CONDITION_LABELS if key in (one or {}) or key in (two or {})]
    missing = [TITLES[side][1] for side, recorded in zip(SIDES, (one, two)) if recorded is None]
    if missing:
        lines.append(f"Условия {' и '.join(missing)} прогона не записаны.")
    return [*lines, '']


def _share_text(entry: dict) -> str:
    lower, upper = entry['wilson_95']
    return (f"обнаружено {entry['detected']} из {entry['transmitted']} ({measured_percent(entry['pd'])}, "
            f"интервал 95 %: {measured_percent(lower).removesuffix(' %')}–{measured_percent(upper)})")


def _class_text(name: str, entry: dict) -> str:
    difference = entry['difference']
    lower, upper = difference['newcombe_95']
    verdict = ('ноль вне интервала: различие установлено' if difference['excludes_zero']
               else 'ноль внутри интервала: различие не установлено')
    return (f"- {plain_text(name)}: {_share_text(entry['first'])} против {_share_text(entry['second'])}; "
            f"разность {measured_percent(difference['first_minus_second'])}, интервал 95 %: "
            f"от {bound_percent(lower, ROUND_FLOOR)} % до {bound_percent(upper, ROUND_CEILING)} %; {verdict}.")


def _group_text(name: str, entry: dict) -> str:
    one, two = entry['first'], entry['second']
    return (f"- {shown(name)}: поймано {one['caught']} из {plural(one['hops'], *HOPS)} против "
            f"{two['caught']} из {plural(two['hops'], *HOPS)}.")


def _latency_side(entry: dict) -> str:
    if not entry['detected']:
        return 'не измерена'
    return (f"от {decimal_text(entry['latency_min_seconds']['median'])} до "
            f"{decimal_text(entry['latency_max_seconds']['median'])} с, наибольшая возможная "
            f"{decimal_text(entry['latency_max_seconds']['max'])} с")


def _alerts_text(alerts: dict, runs: list) -> str:
    text = (f"Ложные тревоги. {alerts['first']} против {alerts['second']} (отсчётов выше порога без объяснения "
            "протоколом)")
    # A rate per day comes from a recording at least an hour long; a shorter one gives none.
    details = [f"{TITLES[side][0]} прогон: в сутки {decimal_text(run['per_day'])}" if run['per_day'] is not None
               else f"запись {TITLES[side][1]} прогона короче часа: в сутки не пересчитывалась"
               for side, run in zip(SIDES, runs) if alerts[side]]
    return text + ('; ' + '; '.join(details) if details else '') + '.'


def render_comparison(comparison: dict) -> str:
    """Return the comparison as Russian text; the difference is the first run minus the second."""
    one, two = comparison['runs']
    classes = comparison['classes']
    measured = [name for name, entry in classes.items() if entry['first']['detected'] or entry['second']['detected']]
    return '\n'.join([
        'Сравнение двух прогонов пилота',
        '',
        'Ставит рядом два прогона с одними и теми же передачами. Относится к этим прогонам в этих условиях '
        'и на другие не переносится. Разность — полнота первого прогона минус полнота второго.',
        '',
        _run_text('Первый прогон', one),
        _run_text('Второй прогон', two),
        '',
        *_conditions_text(comparison['conditions']),
        'Полнота обнаружения по классам.',
        *(_class_text(name, entry) for name, entry in classes.items()),
        *(('', 'Скачки частоты.', *(_group_text(name, entry) for name, entry in comparison['groups'].items()))
          if comparison['groups'] is not None else ()),
        '',
        _alerts_text(comparison['false_alarms'], comparison['runs']),
        *(('', 'Задержка (медианы).',
           *(f"- {plain_text(name)}: {_latency_side(classes[name]['first'])} против "
             f"{_latency_side(classes[name]['second'])}." for name in measured)) if measured else ()),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in comparison['not_established']),
        '',
    ])
