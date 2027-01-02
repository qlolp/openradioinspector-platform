"""What a period of a session archive shows against the local threshold of every sweep; never a name for a source.

An absolute threshold asks the same level of a quiet valley and of a noisy
crest. The adaptive threshold of the core asks of every bin what its
neighbours carry: the rolling median of a window of bins plus a margin, sweep
by sweep. This module runs that calculation of the core over every sweep of a
period and keeps what the period adds — how often a bin stood above the
threshold of its own sweep, when and by how much, and the regions of
neighbouring bins that rose together. The local median follows the floor but
does not prove the floor to be noise: a signal as wide as the window lifts
the median itself and may not cross it. What is found is counted, placed in
time and named by its sweeps; who is on the air is not among the things an
archive of levels says.
"""

from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .archive_baseline import IN_RUNS, MAX_SHOWN_BINS, MAX_SHOWN_RUNS, OF_RUNS
from .archive_reader import _UtcClock
from .contracts import Sweep
from .exceedance_period import MAX_KEPT_REGIONS, TRACK_TEXT, Builder, Voice, _exact, render
from .observation_conclusion import IDENTIFICATION_TEXT, level_limits
from .period_conclusion import EDGES_TEXT, SELECTION_TEXT, _edges, _period_text, period_bounds
from .report_text import BINS, SWEEPS, decimal_text, plural, shown
from .sweep_comparison import MAX_COMPARISON_POINTS
from .sweep_settings import SettingsKeyCache
from .sweep_threshold import (
    ThresholdIncompatibleError,
    _median,
    calculate_sweep_threshold,
    exceedance_regions,
    validate_threshold_parameters,
)

METHOD = 'archive_relative_threshold_period'
MAX_SHOWN_REGIONS = 20
# The first settings of the clients of the core: settings, not calibrated or normative values.
DEFAULT_WINDOW_POINTS = 21
DEFAULT_MARGIN_DB = 6.0
NO_SWEEPS = 'За период нет свипов: относительный порог не строится'
UNFIT = 'Свип {sweep} в архиве непригоден для относительного порога: {reason}'
REFERENCE = 'с локальным порогом своего свипа'
BROAD_TEXT = ('Локальная медиана следует фону, но не доказывает, что фон — шум: сигнал шириной в окно или больше '
              'поднимает её сам и может порога не превысить.')
EDGE_TEXT = ('Окно задаётся в отсчётах, а не в герцах, и у краёв сетки короче: неравномерный шаг сетки не '
             'учитывается, а медиана у краёв считается по меньшему числу отсчётов.')
SETTINGS_TEXT = 'Настройки свипа различаются внутри {where}: порог считался по уровням, записанным при разных условиях измерения.'
RUNS_TEXT = ('Сетка частот в периоде менялась: каждый участок считается со своим порогом, отсчёты одной частоты '
             'из разных участков не складываются.')
# How the text names the line of a sweep, the rise over it and what a level stands under.
VOICE = Voice(line='Порог по свипам участка', phrase='По относительному порогу', under='порога своего свипа',
              rise='запас', most='наибольший запас', most_period='Наибольший запас за период',
              regions='Области превышения', lost='сигнал шириной в окно или больше порога не превышает')


def _threshold(item: dict, window_points: int, margin_db: float) -> dict:
    """The calculation of the core over one sweep of the archive; a sweep it cannot take is named."""
    try:
        return calculate_sweep_threshold(item['session_id'], Sweep.from_dict(item), window_points=window_points,
                                         margin_db=margin_db)
    except ThresholdIncompatibleError as exc:
        raise ValueError(UNFIT.format(sweep=shown(item['id']), reason=exc)) from exc


class _FastRelativeKernel:
    """Bit-exact fast path for calculate_sweep_threshold over archive sweep dicts."""

    __slots__ = ('window_points', 'radius', 'margin_db', 'clock', 'settings_cache', '_last_grid')

    def __init__(self, window_points: int, margin_db: float) -> None:
        self.window_points = window_points
        self.radius = window_points // 2
        self.margin_db = margin_db
        self.clock = _UtcClock()
        self.settings_cache = SettingsKeyCache()
        self._last_grid: list | None = None

    def __call__(self, item: dict) -> dict:
        try:
            session_id = item['session_id']
            stream_id = item['stream_id']
            interval = item['interval']
            grid = item['frequencies_hz']
            levels = item['levels']
            if not (isinstance(session_id, str) and session_id.strip() and session_id == session_id.strip()
                    and isinstance(stream_id, str) and stream_id.strip()
                    and item.get('level_unit') == 'dBm'
                    and isinstance(interval, dict) and 'started_at' in interval and 'ended_at' in interval
                    and isinstance(grid, (list, tuple)) and 3 <= len(grid) <= MAX_COMPARISON_POINTS
                    and isinstance(levels, (list, tuple)) and len(levels) == len(grid)):
                return _threshold(item, self.window_points, self.margin_db)
            st_us, _ = self.clock.parse(interval['started_at'])
            en_us, _ = self.clock.parse(interval['ended_at'])
            if en_us < st_us:
                return _threshold(item, self.window_points, self.margin_db)
            if grid != self._last_grid:
                if (any(isinstance(hz, bool) or not isinstance(hz, int) or hz < 0 for hz in grid)
                        or any(b < a for a, b in zip(grid, grid[1:]))):
                    return _threshold(item, self.window_points, self.margin_db)
                self._last_grid = list(grid)
            if not set(map(type, levels)) <= {int, float}:
                return _threshold(item, self.window_points, self.margin_db)
            levels_arr = np.asarray(levels, dtype=np.float64)
            if not np.isfinite(levels_arr).all():
                return _threshold(item, self.window_points, self.margin_db)
            settings_key = self.settings_cache.key(item.get('settings'))
        except Exception:
            return _threshold(item, self.window_points, self.margin_db)

        points = len(grid)
        radius = self.radius
        win = self.window_points
        if points >= win:
            baseline_arr = np.empty(points, dtype=np.float64)
            for idx in range(radius):
                baseline_arr[idx] = _median(levels[0:idx + radius + 1])
            windows = sliding_window_view(levels_arr, win)
            baseline_arr[radius:points - radius] = np.partition(windows, radius, axis=1)[:, radius]
            for idx in range(points - radius, points):
                baseline_arr[idx] = _median(levels[idx - radius:points])
        else:
            baseline_arr = np.asarray(
                [_median(levels[max(0, idx - radius):min(points, idx + radius + 1)]) for idx in range(points)],
                dtype=np.float64,
            )
        with np.errstate(over='ignore', invalid='ignore'):
            threshold_arr = baseline_arr + self.margin_db
            excess_arr = levels_arr - threshold_arr
        if not (np.isfinite(baseline_arr).all() and np.isfinite(threshold_arr).all() and np.isfinite(excess_arr).all()):
            return _threshold(item, self.window_points, self.margin_db)
        bounds = (_exact(float(threshold_arr.min())), _exact(float(threshold_arr.max())))
        if float(excess_arr.max()) <= 0.0:
            return {
                '_threshold_bounds': bounds, '_settings_key': settings_key,
                'excess_levels': (), 'regions': (), 'exceedance_points': 0, 'region_count': 0,
            }
        excess_list = excess_arr.tolist()
        regions = exceedance_regions(grid, excess_list)
        return {
            '_threshold_bounds': bounds, '_settings_key': settings_key,
            'excess_levels': excess_list, 'regions': regions,
            'exceedance_points': sum(r['points'] for r in regions), 'region_count': len(regions),
        }


def validate_relative_request(payload) -> tuple:
    """Validate a read-only relative-threshold period HTTP request."""
    from .contracts import format_time

    if not isinstance(payload, dict):
        raise ValueError('Некорректный запрос относительного порога за период')
    allowed = {'stream_id', 'from', 'until', 'window_points', 'margin_db'}
    if not set(payload) <= allowed:
        raise ValueError(
            'Запрос относительного порога за период принимает необязательные stream_id, from, until, window_points, margin_db'
        )
    window_points, margin_db = validate_threshold_parameters(
        payload.get('window_points', DEFAULT_WINDOW_POINTS),
        payload.get('margin_db', DEFAULT_MARGIN_DB),
    )
    stream_id = payload.get('stream_id')
    if stream_id is not None:
        if not isinstance(stream_id, str) or not stream_id.strip() or len(stream_id) > 128:
            raise ValueError('stream_id должен быть непустой строкой до 128 символов или null')
    raw_from, raw_until = payload.get('from'), payload.get('until')
    if raw_from is not None and not isinstance(raw_from, str):
        raise ValueError('время начала периода должно быть ISO-строкой')
    if raw_until is not None and not isinstance(raw_until, str):
        raise ValueError('время конца периода должно быть ISO-строкой')
    begin, end = period_bounds(raw_from, raw_until)
    return (
        stream_id,
        None if begin is None else format_time(begin),
        None if end is None else format_time(end),
        window_points,
        margin_db,
    )


def build_relative(items, *, window_points=DEFAULT_WINDOW_POINTS, margin_db=DEFAULT_MARGIN_DB, start=None, until=None,
                   boundary=None) -> dict:
    """Consume the sweeps of a period as ``archive_reader.period`` yields them; return what they show.

    Every sweep is given to the adaptive threshold of the core with its
    ``window_points`` and ``margin_db``; a sweep the core cannot take is
    refused by name. ``boundary`` is the last ordinal of arrival that was
    seen; it comes into the result as its source. The result shares no
    mutable object with the sweeps.
    """
    window_points, margin_db = validate_threshold_parameters(window_points, margin_db)
    period_bounds(start, until)
    if type(boundary) is not int or boundary < 0:
        raise ValueError('Граница поступления должна быть целым неотрицательным числом')
    builder = Builder(_FastRelativeKernel(window_points, margin_db), MAX_KEPT_REGIONS)
    for item in items:
        builder.add(item)
    found = builder.found(start, until, boundary, NO_SWEEPS)
    conditions, runs, registered = found['conditions'], found['runs'], found['registered']
    return {
        'method': METHOD,
        'source': {
            'session_id': conditions['session_id'], 'stream_id': conditions['stream_id'],
            'from': conditions['from'], 'until': conditions['until'], 'boundary': boundary,
            'sweeps': conditions['sweeps'], 'record_sha256': found['record_sha256'],
        },
        'parameters': {
            'method': 'rolling_median', 'window_points': window_points, 'margin_db': margin_db,
            'edge_policy': 'clip', 'comparison': 'strictly_greater',
        },
        'conditions': conditions,
        'runs': runs,
        'registered': registered,
        'regions': found['regions'],
        'peak': found['peak'],
        'not_established': _limits(conditions, runs, registered),
    }


def _limits(conditions: dict, runs: list, registered: dict) -> list:
    """What no period against a local threshold establishes, whatever it registered."""
    # The regions span neighbouring bins inside one sweep: the limit of one frequency of the core is replaced by
    # what holds here — the window counted in bins, and no tracking from sweep to sweep.
    limits = [{'code': 'selection', 'text': SELECTION_TEXT},
              *(entry for entry in level_limits(REFERENCE) if entry['code'] != 'one_frequency'),
              {'code': 'broad', 'text': BROAD_TEXT}, {'code': 'edges', 'text': EDGE_TEXT},
              {'code': 'tracking', 'text': TRACK_TEXT}]
    if registered['exceeding_samples']:
        limits.append({'code': 'identification', 'text': IDENTIFICATION_TEXT})
    varied = [(number, run['settings_variants']) for number, run in enumerate(runs, start=1)
              if run['settings_variants'] > 1]
    if varied:
        where = (' и '.join(f'участка {number}' for number, _ in varied) if len(varied) <= 3
                 else plural(len(varied), *OF_RUNS))
        limits.append({'code': 'different_settings', 'text': SETTINGS_TEXT.format(where=where)})
    before, after = conditions['before_seconds'], conditions['after_seconds']
    if (before is not None and before > 0) or (after is not None and after > 0):
        limits.append({'code': 'period_edges', 'text': EDGES_TEXT.format(edges=_edges(before, after))})
    if len(runs) > 1:
        limits.append({'code': 'several_runs', 'text': RUNS_TEXT})
    return limits


def _conditions_text(relative: dict) -> str:
    conditions, parameters = relative['conditions'], relative['parameters']
    return (
        f"Условия. Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. "
        f"{_period_text(conditions)} Свипы записаны с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{decimal_text(conditions['duration_seconds'])} с: {plural(conditions['sweeps'], *SWEEPS)} в "
        f"{plural(conditions['runs'], *IN_RUNS)} с постоянной сеткой частот; учтены свипы, поступившие в архив с "
        f"порядковым номером не больше {conditions['boundary']}. Порог каждого свипа — скользящая медиана в окне "
        f"{plural(parameters['window_points'], *BINS)} с запасом {decimal_text(parameters['margin_db'])} dB, у краёв "
        'сетки окно короче; регистрируется уровень строго выше него.'
    )


def render_relative(relative: dict) -> str:
    """Return the period against the local threshold as Russian text for a report.

    Every number of the text is in the result. At most ``MAX_SHOWN_RUNS``
    runs are described and in each at most ``MAX_SHOWN_BINS`` bins; at most
    ``MAX_SHOWN_REGIONS`` regions are listed; the rest is counted, and what
    the period does not establish is the last part.
    """
    return render(
        relative, VOICE, 'Относительный порог за период по архиву сеанса',
        'Описывает, где за период уровень стоял выше порога своего свипа — локальной медианы соседних отсчётов с '
        'запасом. Это не заключение об отсутствии устройств.',
        _conditions_text(relative), (MAX_SHOWN_RUNS, MAX_SHOWN_BINS, MAX_SHOWN_REGIONS))
