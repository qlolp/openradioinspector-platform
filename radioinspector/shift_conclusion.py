"""A conclusion for several observed windows of one session; never a claim that no device is present.

One window holds thirty-three sweeps at most, seconds or minutes of a stream.
A shift lasts hours. This conclusion merges the windows a person exported
from one session and stream, checks that they belong together, and says of
the whole what the conclusion of one window says of it: the conditions of
the observation, what was registered in them against one threshold, and what
the timing of the sweeps allows to conclude. It covers the sweeps that came
into the windows and nothing else: the time between the windows is counted
as blind, and a transmission there was not looked for.
"""

from __future__ import annotations

import copy
from datetime import timedelta
import json

from .contracts import parse_time
from .observation_conclusion import (
    IDENTIFICATION_TEXT, LIMITS, MAX_TOP_BINS, _peak, threshold_value, timing_text,
)
from .report_text import BINS, SAMPLES, SWEEPS, decimal_text, frequency_text, is_one, plural, plain_text, shown
from .sweep_intercept import summarize_intercept, validate_intercept_request
from .sweep_occupancy import summarize_occupancy

METHOD = 'shift_observation_conclusion'
MICROSECOND = timedelta(microseconds=1)
MAX_WINDOWS = 1000
WINDOWS = ('окно', 'окна', 'окон')
SELECTION_TEXT = ('Заключение относится к свипам, попавшим в эти окна: остальное время периода поток полосу '
                  'не наблюдал, либо его свипы не вошли в окна.')
INCOMPLETE_TEXT = ('Неполных окон {count}: в них не хватает свипов до и после опорного; наблюдение вне попавших '
                   'в окно свипов не оценивалось.')
SETTINGS_TEXT = ('Настройки свипа в окнах различаются ({count} различных набора): уровни сравнивались с одним '
                 'порогом при разных условиях измерения.')
DURATIONS_TEXT = 'Из длительностей окон не вышел список для расчёта: задайте длительности ключом --durations'


def _same(windows: list, key: str, message: str) -> None:
    if any(window[key] != windows[0][key] for window in windows[1:]):
        raise ValueError(message)


def build_shift(windows: list, thresholds: list, durations_seconds: list) -> dict:
    """Consume validated windows together; return the conclusion over all of them.

    ``windows`` are windows as ``intercept_export.load_window`` returns them,
    in the order the reader gave them. ``thresholds`` is the threshold each
    window was read with: one threshold for the whole shift, or a refusal.
    ``durations_seconds`` are the durations of the timing bounds of the
    whole period. The windows must belong to one session and stream, share a
    grid and a unit, and hold different sweeps that do not overlap in time:
    a sample counted twice would inflate what was registered. The result is a
    detached snapshot: it shares no mutable object with the windows.
    """
    if not 1 <= len(windows) <= MAX_WINDOWS:
        raise ValueError(f'Для заключения за смену нужно от 1 до {MAX_WINDOWS} окон')
    values = [threshold_value(value) for value in thresholds]
    if values[0] is None:
        raise ValueError('Для заключения за смену нужен порог dBm')
    if any(value != values[0] for value in values[1:]):
        raise ValueError('Пороги окон различаются: для смены нужен один порог')
    threshold = values[0]
    _same(windows, 'session_id', 'Окна принадлежат разным сеансам записи')
    _same(windows, 'stream_id', 'Окна принадлежат разным потокам записи')
    for key in ('frequencies_hz', 'points'):
        _same(windows, key, 'Окна записаны с разной сеткой частот')
    _same(windows, 'level_unit', 'Окна записаны с разными единицами уровня')
    items = sorted((item for window in windows for item in window['items']),
                   key=lambda item: (parse_time(item['interval']['started_at']), item['id']))
    if len({item['id'] for item in items}) != len(items):
        raise ValueError('Окна повторяют одни и те же свипы')
    starts = [parse_time(item['interval']['started_at']) for item in items]
    ends = [parse_time(item['interval']['ended_at']) for item in items]
    if any(later < earlier for earlier, later in zip(ends, starts[1:])):
        raise ValueError('Свипы окон пересекаются по времени')
    try:
        _, durations = validate_intercept_request(
            {'sweep_id': 'durations', 'before': 0, 'after': 0, 'durations_seconds': durations_seconds}
        )
    except (ValueError, TypeError) as exc:
        raise ValueError(DURATIONS_TEXT) from exc
    # The summaries read the items and the points of a window only: the merged sweeps are one long window to them.
    merged = {'items': items, 'points': windows[0]['points']}
    grid = windows[0]['frequencies_hz']
    occupancy = summarize_occupancy(merged, threshold)
    counts = occupancy['exceedance_counts']
    ranked = sorted((index for index, count in enumerate(counts) if count), key=lambda index: (-counts[index], index))
    registered = {
        'threshold_dbm': threshold,
        'comparison': occupancy['comparison'],
        'exceeding_samples': sum(counts),
        'sample_count': occupancy['sample_count'],
        'bins_with_exceedance': len(ranked),
        'bins': len(counts),
        'exceedance_counts': counts,
        'top_bins': [{'offset': index, 'frequency_hz': grid[index], 'exceeding': counts[index], 'samples': len(items)}
                     for index in ranked[:MAX_TOP_BINS]],
    }
    settings = {json.dumps(item['settings'], sort_keys=True, ensure_ascii=False) for item in items}
    per_window = []
    for window in windows:
        own = summarize_occupancy(window, threshold)
        level, _, _ = _peak(window['items'])
        per_window.append({
            'anchor_id': window['anchor_id'],
            'started_at': min((item['interval']['started_at'] for item in window['items']), key=parse_time),
            'ended_at': max((item['interval']['ended_at'] for item in window['items']), key=parse_time),
            'sweeps': len(window['items']),
            'complete': window['complete'],
            'missing': copy.deepcopy(window['missing']),
            'exceeding_samples': sum(own['exceedance_counts']),
            'peak_level': level,
        })
    # Whole microseconds, as the estimates are: the period has the resolution of the record.
    span = (max(ends) - min(starts)) // MICROSECOND
    limits = [{'code': 'selection', 'text': SELECTION_TEXT}, *({'code': code, 'text': text} for code, text in LIMITS)]
    if registered['exceeding_samples']:
        limits.append({'code': 'identification', 'text': IDENTIFICATION_TEXT})
    incomplete = sum(1 for window in windows if not window['complete'])
    if incomplete:
        limits.append({'code': 'incomplete_windows', 'text': INCOMPLETE_TEXT.format(count=incomplete)})
    if len(settings) > 1:
        limits.append({'code': 'different_settings', 'text': SETTINGS_TEXT.format(count=len(settings))})
    level, offset, sweep_id = _peak(items)
    summary = summarize_intercept(merged, durations)
    return {
        'method': METHOD,
        'conditions': {
            'started_at': items[0]['interval']['started_at'],
            'ended_at': max(items, key=lambda item: parse_time(item['interval']['ended_at']))['interval']['ended_at'],
            'duration_seconds': span / 1_000_000,
            'min_hz': grid[0],
            'max_hz': grid[-1],
            'points': windows[0]['points'],
            'level_unit': windows[0]['level_unit'],
            'sweeps': len(items),
            'windows': len(windows),
            'incomplete_windows': incomplete,
            'session_id': windows[0]['session_id'],
            'stream_id': windows[0]['stream_id'],
            'settings_variants': len(settings),
        },
        'windows': per_window,
        'peak': {'level': level, 'frequency_hz': grid[offset], 'offset': offset, 'sweep_id': sweep_id},
        'registered': registered,
        'timing': {
            'cycle_count': summary['cycle_count'],
            'bounds': [
                {'seconds': row['seconds'], 'at_least': row['lower'], 'sequential': row['sequential'],
                 'at_most': row['upper']}
                for row in summary['intercept']
            ],
            'shortest_covering_seconds': summary['guaranteed_seconds']['lower'],
            'blind_median_seconds': summary['blind_seconds']['median'],
            'blind_max_seconds': summary['blind_seconds']['max'],
        },
        'durations_seconds': durations,
        'detection_probability': None,
        'not_established': limits,
    }


def _conditions_text(conditions: dict) -> str:
    windows, sweeps = conditions['windows'], conditions['sweeps']
    incomplete = conditions['incomplete_windows']
    variants = conditions['settings_variants']
    settings = ('одинаковы во всех свипах' if variants == 1 else
                f'различаются: {variants} {"различный набор" if is_one(variants) else "различных наборов"}')
    return (
        f"Условия. Период наблюдения: с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{decimal_text(conditions['duration_seconds'])} с. Диапазон: {frequency_text(conditions['min_hz'])}–"
        f"{frequency_text(conditions['max_hz'])}, {plural(conditions['points'], *BINS)}; уровни в "
        f"{plain_text(conditions['level_unit'])}. Период собран из {plural(windows, 'окна', 'окон', 'окон')}: "
        f"{plural(sweeps, *SWEEPS)}" + (f", неполных окон {incomplete}" if incomplete else "")
        + f". Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. Настройки свипа "
        f"{settings}. Каждая частота сетки измерена по одному разу за свип."
    )


def _registered_text(conclusion: dict) -> str:
    registered, conditions = conclusion['registered'], conclusion['conditions']
    unit = plain_text(conditions['level_unit'])
    head = f"По порогу {decimal_text(registered['threshold_dbm'])} {unit} (строго выше) "
    total = registered['sample_count'] * registered['bins']
    scale = f"{plural(registered['sample_count'], *SWEEPS)} × {plural(registered['bins'], *BINS)}"
    exceeding = registered['exceeding_samples']
    if not exceeding:
        every = 'единственный отсчёт' if total == 1 else 'все ' + plural(total, *SAMPLES) + f' ({scale})'
        return head + f'превышений не зарегистрировано: {every} не выше порога. Это не означает отсутствия устройств.'
    listed = ', '.join(f"{frequency_text(entry['frequency_hz'])} — {entry['exceeding']} из {entry['samples']}"
                       for entry in registered['top_bins'])
    places = registered['bins_with_exceedance']
    where = f'{places} частотном отсчёте' if is_one(places) else f'{places} частотных отсчётах'
    more = ('; полный список — в артефакте заключения (--json)'
            if places > len(registered['top_bins']) else '')
    with_exceedance = sum(1 for window in conclusion['windows'] if window['exceeding_samples'])
    peak = conclusion['peak']
    return (
        f"{head}{'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} {plural(exceeding, *SAMPLES)} "
        f"из {total} ({scale}) — в {where} из {registered['bins']}: {listed}{more}; превышения есть в "
        f"{plural(with_exceedance, 'окне', 'окнах', 'окнах')} из "
        f"{conditions['windows']}. Наибольший уровень за период: {decimal_text(peak['level'])} {unit} на частоте "
        f"{frequency_text(peak['frequency_hz'])}, свип {shown(peak['sweep_id'])}."
    )


def render_shift(conclusion: dict) -> str:
    """Return the conclusion over several windows as Russian text for a report."""
    return '\n'.join([
        'Заключение за смену',
        '',
        'Описывает условия наблюдения за период, собранный из окон, и то, что в них зарегистрировано, с границами '
        'этих данных. Это не заключение об отсутствии устройств.',
        '',
        _conditions_text(conclusion['conditions']),
        '',
        _registered_text(conclusion),
        '',
        timing_text(conclusion['timing']),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in conclusion['not_established']),
        '',
    ])
