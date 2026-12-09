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

import hashlib
import heapq

from .archive_baseline import (
    IN_BINS, IN_RUNS, MAX_SHOWN_BINS, MAX_SHOWN_RUNS, OF_RUNS, RUNS, VARIANTS, _check_owner, _key, _settings,
)
from .contracts import Sweep, parse_time
from .observation_conclusion import IDENTIFICATION_TEXT, level_limits
from .period_conclusion import EDGES_TEXT, MICROSECOND, SELECTION_TEXT, _conditions, _edges, _period_text, period_bounds
from .report_text import BINS, SAMPLES, SWEEPS, decimal_text, frequency_text, is_one, plural, shown
from .sweep_threshold import ThresholdIncompatibleError, calculate_sweep_threshold, validate_threshold_parameters

METHOD = 'archive_relative_threshold_period'
MAX_KEPT_REGIONS = 1000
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
TRACK_TEXT = ('От свипа к свипу сигнал не прослеживается: время на частоте и скачки частоты не моделировались, '
              'область превышения собирается внутри одного свипа.')
SETTINGS_TEXT = 'Настройки свипа различаются внутри {where}: порог считался по уровням, записанным при разных условиях измерения.'
RUNS_TEXT = ('Сетка частот в периоде менялась: каждый участок считается со своим порогом, отсчёты одной частоты '
             'из разных участков не складываются.')
REGION = ('область', 'области', 'областей')


def _threshold(item: dict, window_points: int, margin_db: float) -> dict:
    """The calculation of the core over one sweep of the archive; a sweep it cannot take is named."""
    try:
        return calculate_sweep_threshold(item['session_id'], Sweep.from_dict(item), window_points=window_points,
                                         margin_db=margin_db)
    except ThresholdIncompatibleError as exc:
        raise ValueError(UNFIT.format(sweep=shown(item['id']), reason=exc)) from exc


class _Run:
    """One run of a constant grid: every bin against the threshold of its own sweep."""

    def __init__(self, item: dict) -> None:
        self.grid = list(item['frequencies_hz'])
        self.started_at = item['interval']['started_at']
        self.first_id = item['id']
        self.sweeps = 0
        self.ended_at = ''
        self.last_id = ''
        self.settings: set = set()
        # The least and the greatest threshold level of the run: the threshold is a line, not a number.
        self.low: float | None = None
        self.high: float | None = None
        points = len(self.grid)
        self.counts = [0] * points
        self.excess: list = [None] * points
        self.sweep_ids = [''] * points
        self.first_at: list = [None] * points
        self.last_at: list = [None] * points
        self.exceeding = 0
        self.regions = 0

    def add(self, item: dict, result: dict) -> None:
        """Count one sweep against the threshold of its own sweep."""
        started, identifier = item['interval']['started_at'], item['id']
        low, high = min(result['threshold_levels']), max(result['threshold_levels'])
        self.low = low if self.low is None else min(self.low, low)
        self.high = high if self.high is None else max(self.high, high)
        for offset, excess in enumerate(result['excess_levels']):
            if excess <= 0:
                continue
            self.counts[offset] += 1
            # The first sweep of the record among equals keeps the greatest excess.
            if self.excess[offset] is None or excess > self.excess[offset]:
                self.excess[offset], self.sweep_ids[offset] = excess, identifier
            if self.first_at[offset] is None:
                self.first_at[offset] = started
            self.last_at[offset] = started
        self.exceeding += result['exceedance_points']
        self.regions += result['region_count']
        self.settings.add(_settings(item))
        self.sweeps += 1
        self.ended_at, self.last_id = item['interval']['ended_at'], item['id']

    def result(self) -> dict:
        ranked = sorted((offset for offset in range(len(self.grid)) if self.counts[offset]),
                        key=lambda offset: (-self.counts[offset], offset))
        return {
            'started_at': self.started_at, 'ended_at': self.ended_at,
            'duration_seconds': ((parse_time(self.ended_at) - parse_time(self.started_at)) // MICROSECOND) / 1_000_000,
            'first_sweep_id': self.first_id, 'last_sweep_id': self.last_id,
            'min_hz': self.grid[0], 'max_hz': self.grid[-1], 'points': len(self.grid), 'sweeps': self.sweeps,
            'settings_variants': len(self.settings),
            'threshold': {'min_dbm': self.low, 'max_dbm': self.high},
            'registered': {'exceeding_samples': self.exceeding, 'samples': self.sweeps * len(self.grid),
                           'bins_with_exceedance': len(ranked), 'regions': self.regions},
            'bins': [{
                'offset': offset, 'frequency_hz': self.grid[offset], 'exceeding': self.counts[offset],
                'samples': self.sweeps, 'max_excess_db': self.excess[offset], 'sweep_id': self.sweep_ids[offset],
                'first_at': self.first_at[offset], 'last_at': self.last_at[offset],
            } for offset in ranked],
        }


class _Builder:
    """Consumes the period sweep by sweep and keeps of every run and of the widest regions what the result needs."""

    def __init__(self, window_points: int, margin_db: float) -> None:
        self.window_points, self.margin_db = window_points, margin_db
        self.first = None
        self.last = None
        self.total = 0
        self.record = hashlib.sha256()
        self.runs: list = []
        self.run = None
        # The widest MAX_KEPT_REGIONS regions of the period as a heap of (points, minus the ordinal, region, ordinal).
        self.kept: list = []
        self.count = 0
        self.points = 0
        self.peak = None
        self._order = None

    def close(self) -> None:
        if self.run is not None:
            self.runs.append(self.run)
            self.run = None

    def keep(self, result: dict, item: dict, run: int) -> None:
        """Keep the regions of one sweep: the widest of the period, and the first of the record with the greatest excess."""
        for region in result['regions']:
            entry = {'sweep_id': item['id'], 'started_at': item['interval']['started_at'],
                     'from_hz': region['start_frequency_hz'], 'to_hz': region['end_frequency_hz'],
                     'offset_from': region['start_index'], 'offset_to': region['end_index'],
                     'points': region['points'], 'peak_hz': region['peak_frequency_hz'],
                     'peak_excess_db': region['peak_excess_db'], 'run': run}
            self.count += 1
            self.points += entry['points']
            if self.peak is None or entry['peak_excess_db'] > self.peak['peak_excess_db']:
                self.peak = entry
            # The heap gives up the narrowest first and, among equally narrow, the later by the record.
            heapq.heappush(self.kept, (entry['points'], -self.count, entry))
            if len(self.kept) > MAX_KEPT_REGIONS:
                heapq.heappop(self.kept)

    def add(self, item: dict) -> None:
        order = _key(item)
        if self._order is not None and order <= self._order:
            raise ValueError('Свипы периода должны идти в порядке времени начала')
        if self.first is None:
            self.first = item
        else:
            _check_owner(item, self.first)
        # A run lasts as long as the grid stays the same.
        if self.run is None or item['frequencies_hz'] != self.run.grid:
            self.close()
            self.run = _Run(item)
        result = _threshold(item, self.window_points, self.margin_db)
        self.run.add(item, result)
        self.keep(result, item, len(self.runs) + 1)
        self._order, self.last = order, item
        self.record.update(item['sha256'])
        self.total += 1

    def result(self, start, until, boundary) -> dict:
        self.close()
        if self.first is None:
            raise ValueError(NO_SWEEPS)
        conditions = _conditions(self.first, self.last, self.total, self.runs, start, until, boundary)
        runs = [run.result() for run in self.runs]
        registered = {
            'exceeding_samples': sum(run['registered']['exceeding_samples'] for run in runs),
            'samples': sum(run['registered']['samples'] for run in runs),
            'bins_with_exceedance': sum(run['registered']['bins_with_exceedance'] for run in runs),
            'regions': self.count, 'region_points': self.points,
        }
        # The widest first; among equals the earlier by the record.
        kept = sorted(self.kept, key=lambda kept: (-kept[0], -kept[1]))
        return {
            'method': METHOD,
            'source': {
                'session_id': conditions['session_id'], 'stream_id': conditions['stream_id'],
                'from': conditions['from'], 'until': conditions['until'], 'boundary': boundary, 'sweeps': self.total,
                'record_sha256': self.record.hexdigest(),
            },
            'parameters': {
                'method': 'rolling_median', 'window_points': self.window_points, 'margin_db': self.margin_db,
                'edge_policy': 'clip', 'comparison': 'strictly_greater',
            },
            'conditions': conditions,
            'runs': runs,
            'registered': registered,
            'regions': {'count': self.count, 'kept': len(kept), 'list': [entry for _, _, entry in kept]},
            'peak': None if self.peak is None else dict(self.peak),
            'not_established': _limits(conditions, runs, registered),
        }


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
    builder = _Builder(window_points, margin_db)
    for item in items:
        builder.add(item)
    return builder.result(start, until, boundary)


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
    if conditions['before_seconds'] or conditions['after_seconds']:
        limits.append({'code': 'period_edges', 'text': EDGES_TEXT.format(edges=_edges(
            conditions['before_seconds'], conditions['after_seconds']))})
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


def _bin_text(entry: dict) -> str:
    return (f"{frequency_text(entry['frequency_hz'])} — {entry['exceeding']} из {entry['samples']} (наибольший запас "
            f"{decimal_text(entry['max_excess_db'])} dB)")


def _run_text(number: int, run: dict) -> list:
    variants = run['settings_variants']
    settings = 'одинаковы в участке' if variants == 1 else f'различаются: {plural(variants, *VARIANTS)}'
    low, high = run['threshold']['min_dbm'], run['threshold']['max_dbm']
    # The threshold of a run is a line; where it never moved, it is one number.
    threshold = (f'{decimal_text(low)} dBm' if low == high
                 else f'от {decimal_text(low)} до {decimal_text(high)} dBm')
    head = (f"Участок {number}: с {run['started_at']} по {run['ended_at']}, "
            f"{decimal_text(run['duration_seconds'])} с; диапазон {frequency_text(run['min_hz'])}–"
            f"{frequency_text(run['max_hz'])}, {plural(run['points'], *BINS)}, {plural(run['sweeps'], *SWEEPS)}; "
            f"настройки свипа {settings}. Порог по свипам участка — {threshold}.")
    registered = run['registered']
    exceeding, total = registered['exceeding_samples'], registered['samples']
    scale = f"{plural(run['sweeps'], *SWEEPS)} × {plural(run['points'], *BINS)}"
    if not exceeding:
        return [head, f"По относительному порогу превышений не зарегистрировано: все {plural(total, *SAMPLES)} ({scale}) "
                      'не выше порога своего свипа. Это не означает отсутствия устройств.']
    listed = '; '.join(_bin_text(entry) for entry in run['bins'][:MAX_SHOWN_BINS])
    more = '; полный список — в артефакте (--json)' if registered['bins_with_exceedance'] > MAX_SHOWN_BINS else ''
    return [head, f"По относительному порогу {'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} "
                  f"{plural(exceeding, *SAMPLES)} из {total} ({scale}) — в "
                  f"{plural(registered['bins_with_exceedance'], *IN_BINS)} из {run['points']}, "
                  f"{plural(registered['regions'], *REGION)}: {listed}{more}."]


def _span(entry: dict) -> str:
    """A region by frequency: its band, or its one frequency."""
    return (f"с {frequency_text(entry['from_hz'])} по {frequency_text(entry['to_hz'])}" if entry['points'] > 1
            else frequency_text(entry['from_hz']))


def _region_text(entry: dict) -> str:
    if entry['points'] == 1:
        return (f"- свип {shown(entry['sweep_id'])}, участок {entry['run']}: {_span(entry)}, 1 частотный отсчёт, "
                f"запас {decimal_text(entry['peak_excess_db'])} dB.")
    return (f"- свип {shown(entry['sweep_id'])}, участок {entry['run']}: {_span(entry)}, "
            f"{plural(entry['points'], *BINS)}, наибольший запас {decimal_text(entry['peak_excess_db'])} dB на "
            f"частоте {frequency_text(entry['peak_hz'])}.")


def _regions_text(relative: dict) -> list:
    regions = relative['regions']
    if not regions['count']:
        return []
    listed = regions['list'][:MAX_SHOWN_REGIONS]
    lines = [f"Области превышения ({plural(regions['count'], *REGION)}, "
             f"{plural(relative['registered']['region_points'], *SAMPLES)}), широкими первыми.",
             *(_region_text(entry) for entry in listed)]
    if regions['count'] > len(listed):
        lines.append(f"Ещё {plural(regions['count'] - len(listed), *REGION)} не показаны; в артефакте (--json) — "
                     f"{plural(regions['kept'], *REGION)} широких.")
    return [*lines, '']


def _total_text(relative: dict) -> str:
    registered = relative['registered']
    exceeding, total = registered['exceeding_samples'], registered['samples']
    places = sum(run['points'] for run in relative['runs'])
    if not exceeding:
        return (f"Зарегистрированное за период. По относительному порогу превышений не зарегистрировано: все "
                f"{plural(total, *SAMPLES)} не выше порога своего свипа. Это не означает отсутствия устройств: сигнал "
                'шириной в окно или больше порога не превышает.')
    peak = relative['peak']
    band = f" ({_span(peak)})" if peak['points'] > 1 else ''
    return (f"Зарегистрированное за период. По относительному порогу "
            f"{'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} {plural(exceeding, *SAMPLES)} из "
            f"{total} — в {plural(registered['bins_with_exceedance'], *IN_BINS)} из {places}, "
            f"{plural(registered['regions'], *REGION)}. Наибольший запас за период: "
            f"{decimal_text(peak['peak_excess_db'])} dB в свипе {shown(peak['sweep_id'])} на частоте "
            f"{frequency_text(peak['peak_hz'])}{band}, участок {peak['run']}.")


def render_relative(relative: dict) -> str:
    """Return the period against the local threshold as Russian text for a report.

    Every number of the text is in the result. At most ``MAX_SHOWN_RUNS``
    runs are described and in each at most ``MAX_SHOWN_BINS`` bins; at most
    ``MAX_SHOWN_REGIONS`` regions are listed; the rest is counted, and what
    the period does not establish is the last part.
    """
    runs = relative['runs']
    hidden = len(runs) - MAX_SHOWN_RUNS
    return '\n'.join([
        'Относительный порог за период по архиву сеанса',
        '',
        'Описывает, где за период уровень стоял выше порога своего свипа — локальной медианы соседних отсчётов с '
        'запасом. Это не заключение об отсутствии устройств.',
        '',
        _conditions_text(relative),
        '',
        *(line for number, run in enumerate(runs[:MAX_SHOWN_RUNS], start=1) for line in (*_run_text(number, run), '')),
        *((f"Ещё {plural(hidden, *RUNS)} не показаны; их данные — в артефакте (--json).", '') if hidden > 0 else ()),
        *_regions_text(relative),
        _total_text(relative),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in relative['not_established']),
        '',
    ])
