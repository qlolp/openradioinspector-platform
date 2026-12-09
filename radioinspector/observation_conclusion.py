"""A conclusion for one observed sweep window; never a claim that no device is present.

The conclusion names the conditions of the observation and what was recorded in
them, then states what the timing of the sweeps does and does not allow to
conclude. The timing part repeats the estimates of ``sweep_intercept`` and adds
no probability: the signal level, the detector and the time spent on a frequency
are not known here. What is registered is a comparison with one threshold; the
events of the session are not part of a window and are not listed.
"""

from __future__ import annotations

import copy
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR
import math
from typing import Any

from .contracts import parse_time
from .report_text import (
    BINS, LACKING, SAMPLES, SWEEPS, decimal_text, frequency_text, is_one, percent_text, plain_text, plural,
    settings_text, shown,
)
from .sweep_intercept import validate_intercept_request
from .sweep_occupancy import summarize_occupancy

METHOD = 'window_observation_conclusion'
MICROSECOND = timedelta(microseconds=1)
MAX_TOP_BINS = 5

# What no conclusion of a window establishes, whatever it registered.
LIMITS = (
    ('absence',
     '«Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, '
     'оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.'),
    ('probability',
     'Вероятность обнаружения не оценивалась: расчёт использует только интервалы свипов, без уровня сигнала, '
     'отношения сигнал/шум и детектора.'),
    ('missed_transmitter',
     'Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного '
     'динамического диапазона или сильного соседнего сигнала.'),
    ('one_frequency',
     'Оценки даны для одной частоты сетки: время на частоте, скачки частоты и сигналы шире шага сетки '
     'не моделировались.'),
)
IDENTIFICATION_TEXT = (
    'Превышение порога — не опознание источника: зарегистрированный сигнал может быть и легальным, '
    'и сторонним; отождествление здесь не выполняется.'
)


def probability_text(reference: str) -> str:
    """What no conclusion over recorded levels establishes about the probability of detection."""
    return (f'Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни {reference} и не '
            'моделирует приёмник, отношение сигнал/шум и детектор.')


def level_limits(reference: str) -> list:
    """The limits of a conclusion over levels: those of every conclusion, the probability said for ``reference``.

    The conclusion over a window reads no level and says so. A threshold over a period or a shift, a candidate
    frequency and a baseline over a period do read the levels: of them ``LIMITS`` would say what is not true.
    """
    return [{'code': 'probability', 'text': probability_text(reference)} if code == 'probability'
            else {'code': code, 'text': text} for code, text in LIMITS]


def threshold_value(threshold: Any) -> float | None:
    """The threshold as a float, ``None`` without one; whatever else is refused."""
    if threshold is None:
        return None
    try:
        valid = type(threshold) in (int, float) and math.isfinite(threshold)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError('Порог должен быть конечным числом dBm')
    return float(threshold)


def validate_conclusion_request(payload: Any) -> tuple[dict[str, Any], list[float], float | None]:
    """Validate a read-only window observation conclusion request."""
    if not isinstance(payload, dict):
        raise ValueError('Некорректный запрос заключения по окну наблюдения')
    required = {'sweep_id', 'before', 'after', 'durations_seconds'}
    allowed = required | {'threshold_dbm'}
    if not required <= set(payload) <= allowed:
        raise ValueError(
            'Запрос заключения принимает sweep_id, before, after, durations_seconds и необязательный threshold_dbm'
        )
    threshold = threshold_value(payload.get('threshold_dbm'))
    intercept_payload = {key: payload[key] for key in ('sweep_id', 'before', 'after', 'durations_seconds')}
    context_request, durations = validate_intercept_request(intercept_payload)
    return context_request, durations, threshold


def _peak(items: list[dict]) -> tuple[Any, int, str]:
    """The highest level of the window: the first one in archived order among equals."""
    best = None
    for item in items:
        for offset, level in enumerate(item['levels']):
            if best is None or level > best[0]:
                best = (level, offset, item['id'])
    return best


def registered_summary(threshold_dbm: float, comparison: str, counts: list, grid: list, samples: int) -> dict:
    """What was registered against the threshold: every count per bin and the most exceeded bins first.

    ``counts`` is one count per bin, ``samples`` the sweeps every bin was
    measured in. The conclusion of a window, of a shift and of a period all
    report it in one shape.
    """
    ranked = sorted((index for index, count in enumerate(counts) if count), key=lambda index: (-counts[index], index))
    return {
        'threshold_dbm': threshold_dbm,
        'comparison': comparison,
        'exceeding_samples': sum(counts),
        'sample_count': samples,
        'bins_with_exceedance': len(ranked),
        'bins': len(counts),
        'exceedance_counts': counts,
        'top_bins': [
            {'offset': index, 'frequency_hz': grid[index], 'exceeding': counts[index], 'samples': samples}
            for index in ranked[:MAX_TOP_BINS]
        ],
    }


def timing_block(summary: dict) -> dict:
    """The timing estimates of a conclusion, from the summary of ``sweep_intercept``.

    The bounds for the durations, the shortest transmission seen from every
    start moment and the blind time of the cycles.
    """
    return {
        'cycle_count': summary['cycle_count'],
        'bounds': [
            {'seconds': row['seconds'], 'at_least': row['lower'], 'sequential': row['sequential'],
             'at_most': row['upper']}
            for row in summary['intercept']
        ],
        'shortest_covering_seconds': summary['guaranteed_seconds']['lower'],
        'blind_median_seconds': summary['blind_seconds']['median'],
        'blind_max_seconds': summary['blind_seconds']['max'],
    }


def build_conclusion(window: dict, threshold_dbm: Any = None) -> dict:
    """Consume a validated window, as ``intercept_export.load_window`` returns it.

    ``threshold_dbm`` is the one threshold the levels are compared with, by the
    rule of ``summarize_occupancy``; it comes into the result as a float.
    ``None`` registers nothing, and the conclusion says so. A window whose
    missing sweeps or completeness flag disagree is refused. The result is a
    detached snapshot: it shares no mutable object with the window.
    """
    items = window['items']
    if not items:
        raise ValueError('Окно наблюдения пустое: заключение не строится')
    # A window with more sweeps than requested, or a completeness flag of its own, would be told amiss.
    missing = window['missing']
    counted = (isinstance(missing, dict) and set(missing) == {'before', 'after'}
               and all(type(count) is int and count >= 0 for count in missing.values()))
    if not counted or window['complete'] is not (not any(missing.values())):
        raise ValueError('Окно наблюдения несогласовано: число свипов не соответствует запросу')
    threshold_dbm = threshold_value(threshold_dbm)
    grid = window['frequencies_hz']
    summary = window['intercept']
    first = min(items, key=lambda item: parse_time(item['interval']['started_at']))
    last = max(items, key=lambda item: parse_time(item['interval']['ended_at']))
    # Whole microseconds, as the estimates are: the period has the resolution of the record.
    span = (parse_time(last['interval']['ended_at']) - parse_time(first['interval']['started_at'])) // MICROSECOND
    registered = None
    if threshold_dbm is not None:
        occupancy = summarize_occupancy(window, threshold_dbm)
        registered = registered_summary(threshold_dbm, occupancy['comparison'], occupancy['exceedance_counts'],
                                        grid, len(items))
    level, offset, sweep_id = _peak(items)
    limits = [{'code': code, 'text': text} for code, text in LIMITS]
    if registered and registered['exceeding_samples']:
        limits.append({'code': 'identification', 'text': IDENTIFICATION_TEXT})
    if not window['complete']:
        limits.append({
            'code': 'incomplete_window',
            'text': 'Окно неполное: не хватает ' + plural(missing['before'], *LACKING) + ' до и '
                    + plural(missing['after'], *LACKING)
                    + ' после опорного; наблюдение вне попавших в окно свипов не оценивалось.',
        })
    return {
        'method': METHOD,
        'conditions': {
            'started_at': first['interval']['started_at'],
            'ended_at': last['interval']['ended_at'],
            'duration_seconds': span / 1_000_000,
            'min_hz': grid[0],
            'max_hz': grid[-1],
            'points': window['points'],
            'level_unit': window['level_unit'],
            'sweeps': len(items),
            'anchor_id': window['anchor_id'],
            'stream_id': window['stream_id'],
            'session_id': window['session_id'],
            # The completeness flag and the missing counts are checked to agree above.
            'requested': copy.deepcopy(window['requested']),
            'missing': copy.deepcopy(missing),
            'complete': window['complete'],
            # The measurement settings are the same in every sweep of a compatible window.
            'settings': copy.deepcopy(next(item for item in items if item['id'] == window['anchor_id'])['settings']),
        },
        'peak': {'level': level, 'frequency_hz': grid[offset], 'offset': offset, 'sweep_id': sweep_id},
        'registered': registered,
        # Under the lower model: the shortest transmission that meets a sample from every start moment.
        'timing': timing_block(summary),
        'detection_probability': None,
        'not_established': limits,
    }


def _conditions_text(conditions: dict) -> str:
    requested, missing = conditions['requested'], conditions['missing']
    return (
        f"Условия. Период наблюдения: с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{decimal_text(conditions['duration_seconds'])} с. Диапазон: {frequency_text(conditions['min_hz'])}–"
        f"{frequency_text(conditions['max_hz'])}, {plural(conditions['points'], *BINS)}; "
        f"уровни в {plain_text(conditions['level_unit'])}. В окне "
        f"{plural(conditions['sweeps'], *SWEEPS)} вокруг опорного свипа "
        f"{shown(conditions['anchor_id'])} сеанса {shown(conditions['session_id'])}, поток "
        f"{shown(conditions['stream_id'])}: запрошено {plural(requested['before'], *SWEEPS)} до опорного и "
        f"{plural(requested['after'], *SWEEPS)} после опорного, недостаёт "
        f"{plural(missing['before'], *LACKING)} до и {plural(missing['after'], *LACKING)} "
        f"после; окно {'полное' if conditions['complete'] else 'неполное'}. Настройки опорного свипа: "
        f"{settings_text(conditions['settings'])}. Каждая частота сетки измерена по одному разу за свип."
    )


def _registered_text(peak: dict, registered: dict | None, unit: str) -> str:
    unit = plain_text(unit)
    lines = []
    if registered is None:
        lines.append('Зарегистрированное. Порог не задан: уровни с порогом не сравнивались; события сеанса '
                     'в заключение не входят.')
    else:
        head = f"По порогу {decimal_text(registered['threshold_dbm'])} {unit} (строго выше) "
        total = registered['sample_count'] * registered['bins']
        scale = f"{plural(registered['sample_count'], *SWEEPS)} × {plural(registered['bins'], *BINS)}"
        exceeding = registered['exceeding_samples']
        if exceeding:
            listed = ', '.join(f"{frequency_text(entry['frequency_hz'])} — {entry['exceeding']} из {entry['samples']}"
                               for entry in registered['top_bins'])
            places = registered['bins_with_exceedance']
            where = f'{places} частотном отсчёте' if is_one(places) else f'{places} частотных отсчётах'
            more = ('; полный список — в артефакте заключения (--json)'
                    if places > len(registered['top_bins']) else '')
            lines.append(
                f"{head}{'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} "
                f"{plural(exceeding, *SAMPLES)} из {total} ({scale}) — в {where} из {registered['bins']}: "
                f"{listed}{more}.")
        else:
            every = ('единственный отсчёт' if total == 1
                     else 'все ' + plural(total, *SAMPLES) + f' ({scale})')
            lines.append(f'{head}превышений не зарегистрировано: {every} не выше порога. '
                         'Это не означает отсутствия устройств.')
    lines.append(f"Наибольший уровень в окне: {decimal_text(peak['level'])} {unit} на частоте "
                 f"{frequency_text(peak['frequency_hz'])}, свип {shown(peak['sweep_id'])}.")
    return ' '.join(lines)


def timing_text(timing: dict, scope: tuple = ('окне', 'окна'), explain: bool = True) -> str:
    """The timing estimates as text.

    ``scope`` names the place of the sweeps in the prepositional and in the
    genitive: a window, or a run of one grid inside a period. ``explain``
    prints the sentence that says what the bounds are: a period prints it with
    its first run only.
    """
    lines = ['Границы по времени.']
    shortest = timing['shortest_covering_seconds']
    if shortest is None:
        # No start moment to relate a transmission to: no next sweep, or all the sweeps started together.
        lines.append(f'В {scope[0]} один свип, циклов обзора нет: границы по времени не оцениваются.'
                     if not timing['cycle_count'] else
                     f'Все свипы {scope[1]} начались одновременно: циклы обзора длятся 0 с, '
                     'границы по времени не оцениваются.')
        return ' '.join(lines)
    bounds = timing['bounds']
    if explain and any(row['at_least'] != row['at_most'] for row in bounds):
        lines.append('Для непрерывной передачи на одной частоте сетки, которая начинается в случайный момент '
                     'времени, — при какой доле моментов начала передача совпадает по времени с отсчётом своей '
                     'частоты. Нижняя граница верна при любом порядке обзора, верхняя — если весь свип считать '
                     'временем на частоте.')
    for index, row in enumerate(bounds):
        lower, upper = row['at_least'], row['at_most']
        share = (f'ровно при {percent_text(lower)}' if lower == upper else
                 f'не менее чем при {percent_text(lower, ROUND_FLOOR)}, '
                 f'не более чем при {percent_text(upper, ROUND_CEILING)}')
        # The list ends the sentence.
        lines.append(f"- длительность {decimal_text(row['seconds'])} с — {share}{';' if index < len(bounds) - 1 else '.'}")
    lines.append(f"Передача длительностью не менее {decimal_text(shortest)} с совпадает с отсчётом при любом "
                 f"моменте начала; передача короче могла пройти между отсчётами.")
    if timing['blind_max_seconds']:
        lines.append(f"Слепое время циклов (возврат без времени свипа): медиана "
                     f"{decimal_text(timing['blind_median_seconds'])} с, наибольшее "
                     f"{decimal_text(timing['blind_max_seconds'])} с.")
    else:
        lines.append('Слепого времени нет: время каждого цикла проходит под свипом.')
    lines.append('Совпадение по времени с отсчётом не означает обнаружения: оно зависит от уровня сигнала '
                 'и детектора.')
    return '\n'.join(lines)


def render_conclusion(conclusion: dict) -> str:
    """Return the conclusion as Russian text for a report.

    Every number of the text is in the conclusion, and no sentence of it claims
    more: what the window does not establish is the last section. Identifiers
    come out as JSON strings, so a file cannot add a line of its own.
    """
    return '\n'.join([
        'Заключение по окну наблюдения',
        '',
        'Описывает условия наблюдения и то, что в них зарегистрировано, с границами этих данных. '
        'Это не заключение об отсутствии устройств.',
        '',
        _conditions_text(conclusion['conditions']),
        '',
        _registered_text(conclusion['peak'], conclusion['registered'], conclusion['conditions']['level_unit']),
        '',
        timing_text(conclusion['timing']),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in conclusion['not_established']),
        '',
    ])
