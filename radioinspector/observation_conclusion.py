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
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN
import json
import math
import re
from datetime import timedelta
from typing import Any

from .contracts import parse_time
from .occupancy_export import MAX_MESSAGE_CHARS
from .sweep_occupancy import summarize_occupancy

METHOD = 'window_observation_conclusion'
MICROSECOND = timedelta(microseconds=1)
MAX_TOP_BINS = 5
# An identifier is shown as a JSON string; a longer one is cut. The full one stays in the artifact.
MAX_SHOWN_ID_CHARS = 80
MAX_SHOWN_SETTINGS_CHARS = 200
# Control characters of a shown unit: written as their codes, never sent to a terminal as they are.
_CONTROL_TEXT = re.compile('[\x00-\x1f\x7f-\x9f]')
SWEEPS = ('свип', 'свипа', 'свипов')
# With «не хватает» the noun is in the genitive: 1 свипа, 2 свипов, 5 свипов.
LACKING = ('свипа', 'свипов', 'свипов')
BINS = ('частотный отсчёт', 'частотных отсчёта', 'частотных отсчётов')
SAMPLES = ('отсчёт', 'отсчёта', 'отсчётов')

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


def _peak(items: list[dict]) -> tuple[Any, int, str]:
    """The highest level of the window: the first one in archived order among equals."""
    best = None
    for item in items:
        for offset, level in enumerate(item['levels']):
            if best is None or level > best[0]:
                best = (level, offset, item['id'])
    return best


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
        counts = occupancy['exceedance_counts']
        # The most exceeded bins first; among equals the lower frequency.
        ranked = sorted((index for index, count in enumerate(counts) if count),
                        key=lambda index: (-counts[index], index))
        registered = {
            'threshold_dbm': threshold_dbm,
            'comparison': occupancy['comparison'],
            'exceeding_samples': sum(counts),
            'sample_count': occupancy['sample_count'],
            'bins_with_exceedance': len(ranked),
            'bins': len(counts),
            'exceedance_counts': counts,
            'top_bins': [
                {'offset': index, 'frequency_hz': grid[index], 'exceeding': counts[index], 'samples': len(items)}
                for index in ranked[:MAX_TOP_BINS]
            ],
        }
    level, offset, sweep_id = _peak(items)
    limits = [{'code': code, 'text': text} for code, text in LIMITS]
    if registered and registered['exceeding_samples']:
        limits.append({'code': 'identification', 'text': IDENTIFICATION_TEXT})
    if not window['complete']:
        limits.append({
            'code': 'incomplete_window',
            'text': 'Окно неполное: не хватает ' + _plural(missing['before'], *LACKING) + ' до и '
                    + _plural(missing['after'], *LACKING)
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
        'timing': {
            'cycle_count': summary['cycle_count'],
            'bounds': [
                {'seconds': row['seconds'], 'at_least': row['lower'], 'sequential': row['sequential'],
                 'at_most': row['upper']}
                for row in summary['intercept']
            ],
            # Under the lower model: the shortest transmission that meets a sample from every start moment.
            'shortest_covering_seconds': summary['guaranteed_seconds']['lower'],
            'blind_median_seconds': summary['blind_seconds']['median'],
            'blind_max_seconds': summary['blind_seconds']['max'],
        },
        'detection_probability': None,
        'not_established': limits,
    }


def _is_one(count: int) -> bool:
    return count % 10 == 1 and count % 100 != 11


def _plural(count: int, one: str, few: str, many: str) -> str:
    """A number with a Russian noun in the form of the count: 1 свип, 2 свипа, 5 свипов."""
    if _is_one(count):
        word = one
    elif 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        word = few
    else:
        word = many
    return f'{count} {word}'


def _decimal(value: float) -> str:
    """A number as plain text, exact: six fractional digits when they read back as the same number."""
    text = f'{value:.6f}'
    if float(text) != value:
        return repr(value)
    return text.rstrip('0').rstrip('.')


def _frequency(hz: int) -> str:
    """A frequency in whole hertz as text, exact, with the unit of its order: 100 Гц, 100.1 МГц."""
    for scale, unit in ((1_000_000_000, 'ГГц'), (1_000_000, 'МГц'), (1_000, 'кГц')):
        if hz >= scale:
            text = format(Decimal(hz) / scale, 'f')
            return (text.rstrip('0').rstrip('.') if '.' in text else text) + ' ' + unit
    return f'{hz} Гц'


def _percent(share: float, rounding: str = ROUND_HALF_EVEN) -> str:
    """A share as a percent. A bound is rounded outwards, so the shown bracket still holds."""
    value = Decimal(share) * 100
    digits = '0.01' if not value or abs(value) >= Decimal('0.01') else '0.000001'
    text = format(value.quantize(Decimal(digits), rounding=rounding), 'f')
    return text.rstrip('0').rstrip('.') + ' %'


def _shown(value: str) -> str:
    """An identifier as a JSON string: quoted, its control characters written as their codes."""
    if len(json.dumps(value, ensure_ascii=False)) > MAX_SHOWN_ID_CHARS + 16:
        value = value[:MAX_SHOWN_ID_CHARS] + '…'
    return json.dumps(value, ensure_ascii=False)


def _unit_text(value: str) -> str:
    """The recorded unit as text: bounded and without raw control characters."""
    return _CONTROL_TEXT.sub(lambda found: f'\\x{ord(found[0]):02x}', value)[:MAX_MESSAGE_CHARS]


def _settings_text(settings: dict) -> str:
    """The settings as JSON, or a note: a long configuration would fill the text."""
    shown = json.dumps(settings, ensure_ascii=False, sort_keys=True)
    if len(shown) > MAX_SHOWN_SETTINGS_CHARS:
        return f'не показаны: JSON настроек длиннее {MAX_SHOWN_SETTINGS_CHARS} символов'
    return shown


def _conditions_text(conditions: dict) -> str:
    requested, missing = conditions['requested'], conditions['missing']
    return (
        f"Условия. Период наблюдения: с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{_decimal(conditions['duration_seconds'])} с. Диапазон: {_frequency(conditions['min_hz'])}–"
        f"{_frequency(conditions['max_hz'])}, {_plural(conditions['points'], *BINS)}; "
        f"уровни в {_unit_text(conditions['level_unit'])}. В окне "
        f"{_plural(conditions['sweeps'], *SWEEPS)} вокруг опорного свипа "
        f"{_shown(conditions['anchor_id'])} сеанса {_shown(conditions['session_id'])}, поток "
        f"{_shown(conditions['stream_id'])}: запрошено {_plural(requested['before'], *SWEEPS)} до опорного и "
        f"{_plural(requested['after'], *SWEEPS)} после опорного, недостаёт "
        f"{_plural(missing['before'], *LACKING)} до и {_plural(missing['after'], *LACKING)} "
        f"после; окно {'полное' if conditions['complete'] else 'неполное'}. Настройки опорного свипа: "
        f"{_settings_text(conditions['settings'])}. Каждая частота сетки измерена по одному разу за свип."
    )


def _registered_text(peak: dict, registered: dict | None, unit: str) -> str:
    unit = _unit_text(unit)
    lines = []
    if registered is None:
        lines.append('Зарегистрированное. Порог не задан: уровни с порогом не сравнивались; события сеанса '
                     'в заключение не входят.')
    else:
        head = f"По порогу {_decimal(registered['threshold_dbm'])} {unit} (строго выше) "
        total = registered['sample_count'] * registered['bins']
        scale = f"{_plural(registered['sample_count'], *SWEEPS)} × {_plural(registered['bins'], *BINS)}"
        exceeding = registered['exceeding_samples']
        if exceeding:
            listed = ', '.join(f"{_frequency(entry['frequency_hz'])} — {entry['exceeding']} из {entry['samples']}"
                               for entry in registered['top_bins'])
            places = registered['bins_with_exceedance']
            where = f'{places} частотном отсчёте' if _is_one(places) else f'{places} частотных отсчётах'
            more = ('; полный список — в артефакте заключения (--json)'
                    if places > len(registered['top_bins']) else '')
            lines.append(
                f"{head}{'зарегистрирован' if _is_one(exceeding) else 'зарегистрировано'} "
                f"{_plural(exceeding, *SAMPLES)} из {total} ({scale}) — в {where} из {registered['bins']}: "
                f"{listed}{more}.")
        else:
            every = ('единственный отсчёт' if total == 1
                     else 'все ' + _plural(total, *SAMPLES) + f' ({scale})')
            lines.append(f'{head}превышений не зарегистрировано: {every} не выше порога. '
                         'Это не означает отсутствия устройств.')
    lines.append(f"Наибольший уровень в окне: {_decimal(peak['level'])} {unit} на частоте "
                 f"{_frequency(peak['frequency_hz'])}, свип {_shown(peak['sweep_id'])}.")
    return ' '.join(lines)


def _timing_text(timing: dict) -> str:
    lines = ['Границы по времени.']
    shortest = timing['shortest_covering_seconds']
    if shortest is None:
        # No start moment to relate a transmission to: no next sweep, or all the sweeps started together.
        lines.append('В окне один свип, циклов обзора нет: границы по времени не оцениваются.'
                     if not timing['cycle_count'] else
                     'Все свипы окна начались одновременно: циклы обзора длятся 0 с, '
                     'границы по времени не оцениваются.')
        return ' '.join(lines)
    bounds = timing['bounds']
    if any(row['at_least'] != row['at_most'] for row in bounds):
        lines.append('Для непрерывной передачи на одной частоте сетки, которая начинается в случайный момент '
                     'времени, — при какой доле моментов начала передача совпадает по времени с отсчётом своей '
                     'частоты. Нижняя граница верна при любом порядке обзора, верхняя — если весь свип считать '
                     'временем на частоте.')
    for index, row in enumerate(bounds):
        lower, upper = row['at_least'], row['at_most']
        share = (f'ровно при {_percent(lower)}' if lower == upper else
                 f'не менее чем при {_percent(lower, ROUND_FLOOR)}, '
                 f'не более чем при {_percent(upper, ROUND_CEILING)}')
        # The list ends the sentence.
        lines.append(f"- длительность {_decimal(row['seconds'])} с — {share}{';' if index < len(bounds) - 1 else '.'}")
    lines.append(f"Передача длительностью не менее {_decimal(shortest)} с совпадает с отсчётом при любом "
                 f"моменте начала; передача короче могла пройти между отсчётами.")
    if timing['blind_max_seconds']:
        lines.append(f"Слепое время циклов (возврат без времени свипа): медиана "
                     f"{_decimal(timing['blind_median_seconds'])} с, наибольшее "
                     f"{_decimal(timing['blind_max_seconds'])} с.")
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
        _timing_text(conclusion['timing']),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in conclusion['not_established']),
        '',
    ])
