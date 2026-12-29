"""What a period of a session archive shows above the mask by table of the operator; never a name for a source.

One common limit asks the same level of a quiet valley and of a legal
transmitter's band. The mask by table of the core lets the operator set the
limit per frequency — strict where nothing should be on the air, permissive
where a known device works — but checks one sweep at a time. This module runs
that calculation of the core over every sweep of a period and keeps what the
period adds: how often a bin stood above the mask, when and by how much, and
the regions of neighbouring bins that rose together. The mask is the
operator's: it describes the shape of a spectrum, not its owner, and a high
limit over a known band hides whatever is under it. What is found is counted,
placed in time and named by its sweeps; who is on the air is not among the
things an archive of levels says.
"""

from __future__ import annotations

import hashlib
import json
import numpy as np

from .archive_baseline import IN_RUNS, MAX_SHOWN_BINS, MAX_SHOWN_RUNS, OF_RUNS
from .archive_reader import _UtcClock
from .contracts import Sweep
from .exceedance_period import MAX_KEPT_REGIONS, TRACK_TEXT, Builder, Voice, _exact, render
from .observation_conclusion import IDENTIFICATION_TEXT, level_limits
from .period_conclusion import EDGES_TEXT, SELECTION_TEXT, _edges, _period_text, period_bounds
from .report_text import SWEEPS, decimal_text, plural, shown
from .spectral_mask import MAX_FREQUENCY_HZ, MaskIncompatibleError, _interpolate, calculate_sweep_mask, parse_spectral_mask
from .sweep_comparison import MAX_COMPARISON_POINTS
from .sweep_settings import SettingsKeyCache
from .sweep_threshold import exceedance_regions

METHOD = 'archive_spectral_mask_period'
MAX_SHOWN_REGIONS = 20
NO_SWEEPS = 'За период нет свипов: маска не проверяется'
NOT_MASK = 'Нужна маска по таблице — артефакт openradioinspector-spectral-mask, разобранный ядром'
UNFIT = 'Свип {sweep} в архиве не проверяется по маске: {reason}'
REFERENCE = 'с линией заданной маски'
OPERATOR_TEXT = 'Маска задана оператором и не является нормативом: превышение её линии — не нарушение и не доказательство помехи.'
KNOWN_TEXT = 'Маска различает частоты, а не владельцев: высокий предел над известной полосой скрывает и сторонний сигнал под ним.'
CALIBRATION_TEXT = ('Пределы маски — абсолютные уровни: они предполагают тот же тракт, антенну и калибровку, '
                    'при которых маска составлялась.')
GRID_TEXT = ('Линия маски между вершинами интерполируется в dBm и считается на записанных частотах свипа: границы '
             'области — координаты соседних отсчётов, а не измеренная полоса сигнала.')
SETTINGS_TEXT = 'Настройки свипа различаются внутри {where}: уровни сравнивались с маской при разных условиях измерения.'
RUNS_TEXT = ('Сетка частот в периоде менялась: каждый участок считается со своей линией маски, отсчёты одной частоты '
             'из разных участков не складываются.')
VERTICES = ('вершина', 'вершины', 'вершин')
OF_VERTICES = ('вершины', 'вершин', 'вершин')
# How the text names the line of a sweep, the rise over it and what a level stands under.
VOICE = Voice(line='Линия маски в участке', phrase='Выше маски', under='линии маски', rise='превышение',
              most='наибольшее превышение', most_period='Наибольшее превышение за период', regions='Области выше маски',
              lost='сигнал под высоким пределом маски остаётся под ней')


def mask_text(mask: dict) -> str:
    """The canonical text of a mask: the form the calculation of the core is given in and the hash is taken of."""
    return json.dumps(mask, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def mask_digest(mask) -> str:
    """SHA-256 of the canonical text of a mask as the core parses it.

    The formatting of the file does not count: whitespace, the order of the
    keys and whole-number limits give one hash; the name and a limit do.
    """
    return hashlib.sha256(mask_text(checked_mask(mask)).encode('utf-8')).hexdigest()


def checked_mask(mask) -> dict:
    """The mask as the core returns it from its canonical text; a document the core refuses is refused with its words."""
    try:
        text = mask_text(mask)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError(NOT_MASK) from exc
    return parse_spectral_mask(text)


def _line(item: dict, text: str) -> dict:
    """The calculation of the core over one sweep of the archive against the mask; a sweep it cannot take is named."""
    try:
        return calculate_sweep_mask(item['session_id'], Sweep.from_dict(item), mask_json=text)
    except MaskIncompatibleError as exc:
        raise ValueError(UNFIT.format(sweep=shown(item['id']), reason=exc)) from exc


class _FastMaskKernel:
    """Bit-exact fast path for calculate_sweep_mask over archive sweep dicts with constant mask."""

    __slots__ = (
        'vertices', 'text', 'clock', 'settings_cache',
        '_cached_grid', '_threshold_arr', '_bounds',
    )

    def __init__(self, checked: dict, text: str) -> None:
        self.vertices = checked['vertices']
        self.text = text
        self.clock = _UtcClock()
        self.settings_cache = SettingsKeyCache()
        self._cached_grid: list | None = None
        self._threshold_arr: np.ndarray | None = None
        self._bounds: tuple[float, float] = (0.0, 0.0)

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
                    and isinstance(grid, (list, tuple)) and 1 <= len(grid) <= MAX_COMPARISON_POINTS
                    and isinstance(levels, (list, tuple)) and len(levels) == len(grid)):
                return _line(item, self.text)
            st_us, _ = self.clock.parse(interval['started_at'])
            en_us, _ = self.clock.parse(interval['ended_at'])
            if en_us < st_us:
                return _line(item, self.text)
            if not set(map(type, levels)) <= {int, float}:
                return _line(item, self.text)
            levels_arr = np.asarray(levels, dtype=np.float64)
            if not np.isfinite(levels_arr).all():
                return _line(item, self.text)
            settings_key = self.settings_cache.key(item.get('settings'))
            if grid != self._cached_grid:
                vertices = self.vertices
                if (any(type(hz) is not int or not 0 <= hz <= MAX_FREQUENCY_HZ for hz in grid)
                        or any(b < a for a, b in zip(grid, grid[1:]))
                        or grid[0] < vertices[0]['frequency_hz']
                        or grid[-1] > vertices[-1]['frequency_hz']):
                    return _line(item, self.text)
                threshold = []
                segment = 0
                last_seg = len(vertices) - 2
                for frequency in grid:
                    while segment < last_seg and frequency > vertices[segment + 1]['frequency_hz']:
                        segment += 1
                    threshold.append(_interpolate(frequency, vertices[segment], vertices[segment + 1]))
                threshold_arr = np.asarray(threshold, dtype=np.float64)
                if not np.isfinite(threshold_arr).all():
                    return _line(item, self.text)
                self._cached_grid = list(grid)
                self._threshold_arr = threshold_arr
                self._bounds = (_exact(float(threshold_arr.min())), _exact(float(threshold_arr.max())))
        except Exception:
            return _line(item, self.text)

        with np.errstate(over='ignore', invalid='ignore'):
            excess_arr = levels_arr - self._threshold_arr
        if not np.isfinite(excess_arr).all():
            return _line(item, self.text)
        if float(excess_arr.max()) <= 0.0:
            return {
                '_threshold_bounds': self._bounds, '_settings_key': settings_key,
                'excess_levels': (), 'regions': (), 'exceedance_points': 0, 'region_count': 0,
            }
        excess_list = excess_arr.tolist()
        regions = exceedance_regions(grid, excess_list)
        return {
            '_threshold_bounds': self._bounds, '_settings_key': settings_key,
            'excess_levels': excess_list, 'regions': regions,
            'exceedance_points': sum(r['points'] for r in regions), 'region_count': len(regions),
        }


def validate_mask_request(payload) -> tuple:
    """Validate a read-only mask-period HTTP request."""
    from .contracts import format_time

    if not isinstance(payload, dict):
        raise ValueError('Некорректный запрос маски за период')
    if 'mask' not in payload or not set(payload) <= {'stream_id', 'from', 'until', 'mask'}:
        raise ValueError('Запрос маски за период принимает mask и необязательные stream_id, from, until')
    mask = checked_mask(payload['mask'])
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
        mask,
    )


def build_mask(items, mask, *, start=None, until=None, boundary=None) -> dict:
    """Consume the sweeps of a period as ``archive_reader.period`` yields them; return what they show against ``mask``.

    ``mask`` is the mask by table as the core parses it; it is parsed again
    here, so a mask the core refuses is refused with the words of the core.
    Every sweep is given to the calculation of the core with the mask; a
    sweep outside the mask is refused by name. ``boundary`` is the last
    ordinal of arrival that was seen; it comes into the result as its
    source, with the hash of the canonical text of the mask. The mask itself
    is not repeated in the result. The result shares no mutable object with
    the sweeps or the mask.
    """
    checked = checked_mask(mask)
    text = mask_text(checked)
    period_bounds(start, until)
    if type(boundary) is not int or boundary < 0:
        raise ValueError('Граница поступления должна быть целым неотрицательным числом')
    builder = Builder(_FastMaskKernel(checked, text), MAX_KEPT_REGIONS)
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
            'mask_sha256': mask_digest(checked),
        },
        'conditions': conditions,
        'runs': runs,
        'registered': registered,
        'regions': found['regions'],
        'peak': found['peak'],
        'not_established': _limits(conditions, runs, registered),
    }


def _limits(conditions: dict, runs: list, registered: dict) -> list:
    """What no period against a mask establishes, whatever it registered."""
    # The regions span neighbouring bins inside one sweep: the limit of one frequency of the core is replaced by
    # what holds here — the line interpolated on the recorded frequencies, and no tracking from sweep to sweep.
    limits = [{'code': 'selection', 'text': SELECTION_TEXT},
              *(entry for entry in level_limits(REFERENCE) if entry['code'] != 'one_frequency'),
              {'code': 'operator_mask', 'text': OPERATOR_TEXT}, {'code': 'known_band', 'text': KNOWN_TEXT},
              {'code': 'calibration', 'text': CALIBRATION_TEXT}, {'code': 'grid', 'text': GRID_TEXT},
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


def _conditions_text(period: dict, mask: dict) -> str:
    conditions = period['conditions']
    return (
        f"Условия. Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. "
        f"{_period_text(conditions)} Свипы записаны с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{decimal_text(conditions['duration_seconds'])} с: {plural(conditions['sweeps'], *SWEEPS)} в "
        f"{plural(conditions['runs'], *IN_RUNS)} с постоянной сеткой частот; учтены свипы, поступившие в архив с "
        f"порядковым номером не больше {conditions['boundary']}. Порог каждого свипа — линия маски «{mask['name']}» из "
        f"{plural(len(mask['vertices']), *OF_VERTICES)}; между вершинами она идёт линейно в dBm; регистрируется "
        'уровень строго выше неё.'
    )


def render_mask(period: dict, mask: dict) -> str:
    """Return the period against the mask as Russian text for a report.

    Every number of the text is in the result. At most ``MAX_SHOWN_RUNS``
    runs are described and in each at most ``MAX_SHOWN_BINS`` bins; at most
    ``MAX_SHOWN_REGIONS`` regions are listed; the rest is counted, and what
    the period does not establish is the last part.
    """
    return render(
        period, VOICE, 'Маска по таблице за период по архиву сеанса',
        'Описывает, где за период уровень стоял выше линии маски — пределов, заданных по частотам. Это не заключение '
        'об отсутствии устройств.',
        _conditions_text(period, mask), (MAX_SHOWN_RUNS, MAX_SHOWN_BINS, MAX_SHOWN_REGIONS))
