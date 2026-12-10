"""The difference of a period of a session archive from a baseline of the same archive; never a name for a source.

An absolute threshold asks one level of every frequency. A baseline asks less
and finds more: the level each frequency usually has in this place, taken from
a period recorded before the observation, and the moments when a frequency
rose above it. The baseline of a grid is the median of every bin over the
sweeps of its period, so a transmitter that was on the air in less than half
of them leaves no trace in it — and one that was on the air in more than half
is part of it, which is the limit of every baseline. A bin differs when its
level is at least ``increase`` decibels above the baseline, as the core judges
a change against an averaged reference. What differs is counted, placed in
time and named by its sweeps; who is on the air is not among the things an
archive of levels says.
"""

from __future__ import annotations

from array import array
from datetime import timedelta
import hashlib
import math
import numpy as np

from .archive_reader import _UtcClock, _with_spaces
from .contracts import format_time, parse_time
from .observation_conclusion import level_limits
from .period_conclusion import EDGES_TEXT, SELECTION_TEXT, _conditions, _edges, period_bounds
from .report_text import BINS, SAMPLES, SWEEPS, decimal_text, frequency_text, is_one, plural, shown
from .sweep_settings import SettingsKeyCache
from .sweep_threshold import _median as _safe_float_median

METHOD = 'archive_baseline_difference'
MICROSECOND = timedelta(microseconds=1)
MAX_BASELINE_SWEEPS = 10_000
MAX_BASELINE_VALUES = 16_000_000
MAX_SHOWN_RUNS = 10
MAX_SHOWN_BINS = 10
# The largest increase the core accepts of a change against an averaged reference.
MAX_INCREASE_DB = 120.0
COMPARISON = 'at_least'
RUNS = ('участок', 'участка', 'участков')
# The same noun with «в» and with a number: only one takes the singular.
IN_RUNS = ('участке', 'участках', 'участках')
OF_RUNS = ('участка', 'участков', 'участков')
VARIANTS = ('различный набор', 'различных набора', 'различных наборов')
# «в 1 частотном отсчёте», «в 2 частотных отсчётах»: with «в» only one takes the singular.
IN_BINS = ('частотном отсчёте', 'частотных отсчётах', 'частотных отсчётах')
INCREASE_TEXT = 'Прирост должен быть конечным числом от 0 до 120 dB'
NO_INCREASE = 'Для отличий от эталона нужен прирост dB'
NO_OBSERVATION = 'Периоды не заданы: задайте конец эталона --baseline-until или начало наблюдения --from'
BASELINE_FIRST = 'Период эталона должен кончиться не позже, чем начинается период наблюдения'
BASELINE_START = 'время начала эталона'
BASELINE_END = 'время конца эталона'
BASELINE_ORDER = 'Конец эталона должен быть позже начала'
NO_BASELINE = 'За период эталона нет свипов: эталон не строится'
NO_SWEEPS = 'За период наблюдения нет свипов: отличия не строятся'
SWEEPS_CAP = ('За период эталона записано {count} свипов с одной сеткой, это больше {most}; сузьте период эталона '
              'ключами --baseline-from и --baseline-until')
VALUES_CAP = ('Эталон одной сетки — {count} значений, это больше {most}; сузьте период эталона ключами '
              '--baseline-from и --baseline-until')
BASELINE_EDGES_TEXT = ('Период эталона задан шире записи: {edges} свипов потока в архиве нет, эталон по ним '
                       'не строился.')
POLLUTED_TEXT = ('Эталон — медиана по свипам эталонного периода: передатчик, который работал больше чем в половине '
                 'этих свипов, в эталон вошёл и отличием не станет.')
STALE_TEXT = ('Эталон мог устареть: новое легальное оборудование, смена фона и условий измерения дают отличие, '
              'которое не является признаком закладки.')
OTHER_GRID_TEXT = ('В {runs} наблюдения другая сетка, которой в эталоне нет: {points} не сравнивались и в расчёт '
                   'не входят.')
SETTINGS_TEXT = ('Настройки свипа различаются внутри эталона и наблюдения {where}: уровни сравнивались при разных '
                 'условиях измерения.')
SOURCE_TEXT = ('Отличие от эталона — не опознание источника: сигнал выше эталона может быть и легальным, и сторонним; '
               'отождествление здесь не выполняется.')


def increase_value(value) -> float | None:
    """The least increase above the baseline as a float, ``None`` without one; whatever else is refused."""
    if value is None:
        return None
    try:
        valid = type(value) in (int, float) and 0 <= value <= MAX_INCREASE_DB and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(INCREASE_TEXT)
    return float(value)


def difference_bounds(baseline_start, baseline_until, start, until) -> tuple:
    """The baseline and the observation as UTC moments: the baseline ends before the observation begins.

    Without ``start`` the observation begins where the baseline ends; a
    baseline without an end of its own ends where the observation begins. The
    bounds of the baseline are refused in its own words; those of the
    observation as every period is.
    """
    begin = None if baseline_start is None else parse_time(baseline_start, BASELINE_START)
    end = None if baseline_until is None else parse_time(baseline_until, BASELINE_END)
    if start is None:
        if end is None:
            raise ValueError(NO_OBSERVATION)
        start = baseline_until
    observed_from, observed_until = period_bounds(start, until)
    if end is None:
        end = observed_from
    if begin is not None and end <= begin:
        raise ValueError(BASELINE_ORDER)
    if end > observed_from:
        raise ValueError(BASELINE_FIRST)
    return begin, end, observed_from, observed_until


def validate_baseline_request(
    payload,
) -> tuple[str | None, str | None, str, str, str | None, float]:
    """Validate a read-only archive baseline difference HTTP/client request."""
    if not isinstance(payload, dict):
        raise ValueError('Некорректный запрос отличий от эталона')
    required = {'increase_db'}
    allowed = required | {'stream_id', 'baseline_from', 'baseline_until', 'from', 'until'}
    if not required <= set(payload) <= allowed:
        raise ValueError(
            'Запрос отличий от эталона принимает increase_db и необязательные stream_id, baseline_from, baseline_until, from, until'
        )
    increase = increase_value(payload.get('increase_db'))
    if increase is None:
        raise ValueError(NO_INCREASE)
    norm_increase = 0.0 if increase == 0.0 else increase
    stream_id = payload.get('stream_id')
    if stream_id is not None:
        if not isinstance(stream_id, str) or not stream_id.strip() or len(stream_id) > 128:
            raise ValueError('stream_id должен быть непустой строкой до 128 символов или null')
        try:
            stream_id.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise ValueError('stream_id содержит некорректные символы UTF-8') from exc
    raw_base_from = payload.get('baseline_from')
    if raw_base_from is not None and not isinstance(raw_base_from, str):
        raise ValueError('время начала эталона должно быть ISO-строкой')
    raw_base_until = payload.get('baseline_until')
    if raw_base_until is not None and not isinstance(raw_base_until, str):
        raise ValueError('время конца эталона должно быть ISO-строкой')
    raw_from = payload.get('from')
    if raw_from is not None and not isinstance(raw_from, str):
        raise ValueError('время начала периода должно быть ISO-строкой')
    raw_until = payload.get('until')
    if raw_until is not None and not isinstance(raw_until, str):
        raise ValueError('время конца периода должно быть ISO-строкой')
    begin_dt, end_dt, obs_from_dt, obs_until_dt = difference_bounds(
        raw_base_from, raw_base_until, raw_from, raw_until,
    )
    norm_base_from = None if begin_dt is None else format_time(begin_dt)
    norm_base_until = format_time(end_dt)
    norm_from = format_time(obs_from_dt)
    norm_until = None if obs_until_dt is None else format_time(obs_until_dt)
    return stream_id, norm_base_from, norm_base_until, norm_from, norm_until, norm_increase


def _settings(item: dict, cache: SettingsKeyCache | None = None) -> str:
    """The settings of a sweep without its per-sweep metadata, as the key of a variant; damaged settings are named."""
    try:
        if cache is not None:
            return cache.key(item['settings'])
        return SettingsKeyCache().key(item['settings'])
    except ValueError as exc:
        raise ValueError(f"Настройки свипа {shown(item['id'])} в архиве некорректны") from exc


def _key(item: dict, clock: _UtcClock | None = None) -> tuple:
    """The place of a sweep in the record: by start time and ID, as the core orders a window."""
    started_us, _ = (clock or _UtcClock()).parse(item['interval']['started_at'])
    return started_us, item['id'].encode('utf-8')


def _owner(item: dict) -> tuple:
    return item['session_id'], item['stream_id']


def _check_owner(item: dict, first: dict) -> None:
    if _owner(item) != _owner(first):
        raise ValueError('Свипы периода принадлежат разным сеансам или потокам')


class _GridReference:
    """Every level of every baseline sweep of one grid, column by column; the median of a column is its baseline."""

    def __init__(self, item: dict) -> None:
        self.grid = list(item['frequencies_hz'])
        self.rows: list[list[float]] = []
        self.sweeps = 0
        self.settings: set = set()
        self.levels: list = []
        self.levels_arr: np.ndarray | None = None

    def add(self, item: dict) -> None:
        if self.sweeps >= MAX_BASELINE_SWEEPS:
            raise ValueError(SWEEPS_CAP.format(count=self.sweeps + 1, most=_with_spaces(MAX_BASELINE_SWEEPS)))
        if (self.sweeps + 1) * len(self.grid) > MAX_BASELINE_VALUES:
            raise ValueError(VALUES_CAP.format(count=_with_spaces((self.sweeps + 1) * len(self.grid)),
                                               most=_with_spaces(MAX_BASELINE_VALUES)))
        self.rows.append(item['levels'])
        self.sweeps += 1

    def finish(self) -> None:
        """The baseline of every bin — the median of its column; the columns themselves are let go."""
        matrix = np.asarray(self.rows, dtype=np.float64)
        self.rows = []
        matrix.sort(axis=0)
        n = self.sweeps
        mid = n // 2
        if n % 2 == 1:
            self.levels = matrix[mid].tolist()
        else:
            low_row = matrix[mid - 1].tolist()
            high_row = matrix[mid].tolist()
            self.levels = [
                (low / 2 + high / 2) if max(abs(low), abs(high)) > 8.988465674311579e+307 else (low + high) / 2
                for low, high in zip(low_row, high_row)
            ]
        self.levels_arr = np.asarray(self.levels, dtype=np.float64)


class _Baseline:
    """The baseline period sweep by sweep, grid by grid, in the order of the record."""

    def __init__(self) -> None:
        self.clock = _UtcClock()
        self.settings_cache = SettingsKeyCache()
        self.first = None
        self.last = None
        self.max_ended_us = 0
        self.max_ended_at = ''
        self.total = 0
        self.record = hashlib.sha256()
        self.grids: dict = {}
        self._order = None
        self._last_grid_list = None
        self._last_reference: _GridReference | None = None

    def add(self, item: dict) -> None:
        interval = item['interval']
        started_us, _ = self.clock.parse(interval['started_at'])
        ended_us, _ = self.clock.parse(interval['ended_at'])
        order = (started_us, item['id'].encode('utf-8'))
        if self._order is not None and order <= self._order:
            raise ValueError('Свипы периода должны идти в порядке времени начала')
        if self.first is None:
            self.first = item
            self.max_ended_us = ended_us
            self.max_ended_at = interval['ended_at']
        else:
            _check_owner(item, self.first)
            if ended_us >= self.max_ended_us:
                self.max_ended_us = ended_us
                self.max_ended_at = interval['ended_at']
        settings = _settings(item, self.settings_cache)
        freq = item['frequencies_hz']
        if freq == self._last_grid_list and self._last_reference is not None:
            reference = self._last_reference
        else:
            key = tuple(freq)
            reference = self.grids.get(key)
            if reference is None:
                reference = self.grids[key] = _GridReference(item)
            self._last_grid_list = list(freq)
            self._last_reference = reference
        reference.add(item)
        reference.settings.add(settings)
        self._order, self.last = order, item
        self.record.update(item['sha256'])
        self.total += 1


class _Run:
    """One run of a constant grid of the observation, compared with the baseline of that grid or found without one."""

    def __init__(self, item: dict, started_us: int, reference) -> None:
        self.grid = list(item['frequencies_hz'])
        self.started_at = item['interval']['started_at']
        self.started_us = started_us
        self.first_id = item['id']
        self.sweeps = 0
        self.ended_at = ''
        self.ended_us = 0
        self.last_id = ''
        self.reference = reference
        self.settings: set = set()
        points = len(self.grid)
        self.counts = [0] * points
        self.rises: list = [None] * points
        self.levels: list = [None] * points
        self.sweep_ids = [''] * points
        self.first_at: list = [None] * points
        self.last_at: list = [None] * points

    def add(self, item: dict, ended_us: int, settings_key: str, increase: float) -> None:
        identifier = item['id']
        if self.reference is not None:
            started = item['interval']['started_at']
            levels_list = item['levels']
            with np.errstate(over='ignore', invalid='ignore'):
                rises_arr = np.asarray(levels_list, dtype=np.float64) - self.reference.levels_arr
            if not np.isfinite(rises_arr).all():
                raise ValueError(f'Разность уровней свипа {shown(identifier)} с эталоном выходит за конечный числовой диапазон')
            exceeding_idx = np.flatnonzero(rises_arr >= increase)
            if exceeding_idx.size:
                counts = self.counts
                rises = self.rises
                levels = self.levels
                sweep_ids = self.sweep_ids
                first_at = self.first_at
                last_at = self.last_at
                for offset in exceeding_idx.tolist():
                    rise = float(rises_arr[offset])
                    counts[offset] += 1
                    # The first sweep of the record among equals keeps the greatest rise.
                    if rises[offset] is None or rise > rises[offset]:
                        rises[offset] = rise
                        levels[offset] = levels_list[offset]
                        sweep_ids[offset] = identifier
                    if first_at[offset] is None:
                        first_at[offset] = started
                    last_at[offset] = started
        self.settings.add(settings_key)
        self.sweeps += 1
        if self.sweeps == 1 or ended_us >= self.ended_us:
            self.ended_us = ended_us
            self.ended_at = item['interval']['ended_at']
        self.last_id = identifier

    def result(self, increase: float) -> dict:
        reference = self.reference
        result = {
            'started_at': self.started_at, 'ended_at': self.ended_at,
            'duration_seconds': (self.ended_us - self.started_us) / 1_000_000,
            'first_sweep_id': self.first_id, 'last_sweep_id': self.last_id,
            'min_hz': self.grid[0], 'max_hz': self.grid[-1], 'points': len(self.grid), 'sweeps': self.sweeps,
            'compared': reference is not None,
            'baseline_sweeps': None if reference is None else reference.sweeps,
            'settings_variants': None if reference is None else len(self.settings | reference.settings),
            'registered': None, 'baseline_levels': None, 'bins': None,
        }
        if reference is None:
            return result
        # The most exceeded bins first; among equals the lower frequency.
        ranked = sorted((offset for offset in range(len(self.grid)) if self.counts[offset]),
                        key=lambda offset: (-self.counts[offset], offset))
        result.update(
            registered={
                'increase_db': increase, 'comparison': COMPARISON, 'exceeding_samples': sum(self.counts),
                'samples': self.sweeps * len(self.grid), 'bins_with_exceedance': len(ranked),
            },
            baseline_levels=list(reference.levels),
            bins=[{
                'offset': offset, 'frequency_hz': self.grid[offset], 'baseline_dbm': reference.levels[offset],
                'exceeding': self.counts[offset], 'samples': self.sweeps, 'increase_db': self.rises[offset],
                'level_dbm': self.levels[offset], 'sweep_id': self.sweep_ids[offset],
                'first_at': self.first_at[offset], 'last_at': self.last_at[offset],
            } for offset in ranked],
        )
        return result


class _Builder:
    """Consumes the observation sweep by sweep and keeps of every run what the difference needs."""

    def __init__(self, increase: float, baseline: _Baseline) -> None:
        self.increase, self.baseline = increase, baseline
        self.clock = _UtcClock()
        self.settings_cache = SettingsKeyCache()
        self.first = None
        self.first_started_us = 0
        self.last = None
        self.max_ended_us = 0
        self.max_ended_at = ''
        self.total = 0
        self.record = hashlib.sha256()
        self.runs: list = []
        self.run = None
        self._order = None

    def close(self) -> None:
        if self.run is not None:
            self.runs.append(self.run)
            self.run = None

    def add(self, item: dict) -> None:
        interval = item['interval']
        started_us, _ = self.clock.parse(interval['started_at'])
        ended_us, _ = self.clock.parse(interval['ended_at'])
        order = (started_us, item['id'].encode('utf-8'))
        if self._order is not None and order <= self._order:
            raise ValueError('Свипы периода должны идти в порядке времени начала')
        if self.first is None:
            self.first = item
            self.first_started_us = started_us
            self.max_ended_us = ended_us
            self.max_ended_at = interval['ended_at']
            if _owner(item) != _owner(self.baseline.first):
                raise ValueError('Свипы эталона и наблюдения принадлежат разным сеансам или потокам')
        else:
            _check_owner(item, self.first)
            if ended_us >= self.max_ended_us:
                self.max_ended_us = ended_us
                self.max_ended_at = interval['ended_at']
        settings_key = _settings(item, self.settings_cache)
        # A run lasts as long as the grid stays the same.
        if self.run is None or item['frequencies_hz'] != self.run.grid:
            self.close()
            self.run = _Run(item, started_us, self.baseline.grids.get(tuple(item['frequencies_hz'])))
        self.run.add(item, ended_us, settings_key, self.increase)
        self._order, self.last = order, item
        self.record.update(item['sha256'])
        self.total += 1

    def result(self, baseline_start, baseline_until, start, until, boundary) -> dict:
        self.close()
        if self.first is None:
            raise ValueError(NO_SWEEPS)
        conditions = dict(_conditions(self.first, self.last, self.total, self.runs, start, until, boundary,
                                      ended_at=self.max_ended_at))
        del conditions['runs']
        recorded = _conditions(self.baseline.first, self.baseline.last, self.baseline.total, [], baseline_start,
                               baseline_until, boundary, ended_at=self.baseline.max_ended_at)
        conditions.update(
            increase_db=self.increase, comparison=COMPARISON,
            baseline={name: recorded[name] for name in (
                'from', 'until', 'started_at', 'ended_at', 'duration_seconds', 'before_seconds', 'after_seconds',
                'sweeps')},
            # From the end of the last sweep of the baseline to the start of the first one of the observation.
            between_seconds=(self.first_started_us - self.baseline.max_ended_us) / 1_000_000,
        )
        runs = [run.result(self.increase) for run in self.runs]
        registered, peak = _total(runs, self.increase)
        return {
            'method': METHOD,
            'source': {
                'session_id': conditions['session_id'], 'stream_id': conditions['stream_id'],
                'from': conditions['from'], 'until': conditions['until'],
                'baseline_from': recorded['from'], 'baseline_until': recorded['until'],
                'boundary': boundary, 'sweeps': self.total, 'baseline_sweeps': self.baseline.total,
                'record_sha256': self.record.hexdigest(),
                'baseline_sha256': self.baseline.record.hexdigest(),
            },
            'conditions': conditions,
            'runs': runs,
            'registered': registered,
            'peak': peak,
            'not_established': _limits(conditions, runs, registered),
        }


def build_difference(baseline_items, observed_items, increase_db, *, baseline_start=None, baseline_until=None,
                     start=None, until=None, boundary=None) -> dict:
    """Consume the sweeps of a baseline period and of an observation period; return the difference.

    ``baseline_items`` and ``observed_items`` are sweeps as
    ``archive_reader.period`` yields them for the two periods of one stream:
    the baseline has to end before the observation begins — by its own bound
    or where the observation begins — and without ``start`` the observation
    begins where the baseline ends. ``observed_items``
    may be a callable that returns its sweeps: a reader names the stream of
    the baseline only as it yields, and the observation is opened after it.
    ``increase_db`` is the least rise above the baseline a sample has to show.
    ``boundary`` is the last ordinal of arrival that was seen; it comes into
    the result as the source of the difference. The result shares no mutable
    object with the sweeps.
    """
    increase = increase_value(increase_db)
    if increase is None:
        raise ValueError(NO_INCREASE)
    # The observation begins where the baseline ends unless it is given a start of its own.
    start = baseline_until if start is None else start
    # A baseline without an end of its own ends where the observation begins: that is its bound in the result.
    end = format_time(difference_bounds(baseline_start, baseline_until, start, until)[1])
    if type(boundary) is not int or boundary < 0:
        raise ValueError('Граница поступления должна быть целым неотрицательным числом')
    baseline = _Baseline()
    for item in baseline_items:
        baseline.add(item)
    if baseline.first is None:
        raise ValueError(NO_BASELINE)
    for reference in baseline.grids.values():
        reference.finish()
    builder = _Builder(increase, baseline)
    for item in (observed_items() if callable(observed_items) else observed_items):
        builder.add(item)
    return builder.result(baseline_start, end, start, until, boundary)


def _limits(conditions: dict, runs: list, registered: dict) -> list:
    """What no difference from a baseline establishes, whatever it registered."""
    limits = [{'code': 'selection', 'text': SELECTION_TEXT},
              *(entry for entry in level_limits('с эталоном той же записи') if entry['code'] != 'one_frequency'),
              {'code': 'polluted', 'text': POLLUTED_TEXT}, {'code': 'stale', 'text': STALE_TEXT}]
    if registered['exceeding_samples']:
        limits.append({'code': 'identification', 'text': SOURCE_TEXT})
    if registered['runs_without_baseline']:
        limits.append({'code': 'other_grid', 'text': OTHER_GRID_TEXT.format(
            runs=plural(registered['runs_without_baseline'], *IN_RUNS),
            points=plural(sum(run['sweeps'] * run['points'] for run in runs if not run['compared']), *SAMPLES))})
    varied = [number for number, run in enumerate(runs, start=1)
              if run['compared'] and run['settings_variants'] > 1]
    if varied:
        where = (' и '.join(f"участка {number}" for number in varied) if len(varied) <= 3
                 else plural(len(varied), *OF_RUNS))
        limits.append({'code': 'different_settings', 'text': SETTINGS_TEXT.format(where=where)})
    obs_before, obs_after = conditions['before_seconds'], conditions['after_seconds']
    if (obs_before is not None and obs_before > 0) or (obs_after is not None and obs_after > 0):
        limits.append({'code': 'period_edges', 'text': EDGES_TEXT.format(edges=_edges(obs_before, obs_after))})
    recorded = conditions['baseline']
    base_before, base_after = recorded['before_seconds'], recorded['after_seconds']
    if (base_before is not None and base_before > 0) or (base_after is not None and base_after > 0):
        limits.append({'code': 'baseline_edges', 'text': BASELINE_EDGES_TEXT.format(edges=_edges(
            base_before, base_after))})
    return limits


def _total(runs: list, increase: float) -> tuple:
    """What the period registered, summed over its compared runs, and the greatest rise of the period."""
    compared = [run for run in runs if run['compared']]
    total = {
        'increase_db': increase, 'comparison': COMPARISON,
        'exceeding_samples': sum(run['registered']['exceeding_samples'] for run in compared),
        'samples': sum(run['registered']['samples'] for run in compared),
        'runs_compared': len(compared), 'runs_without_baseline': len(runs) - len(compared),
    }
    peak = None
    for number, run in enumerate(runs, start=1):
        for entry in run['bins'] or ():
            # The first of the record among equals: the earlier run, there the lower frequency.
            if peak is None or entry['increase_db'] > peak['increase_db']:
                peak = dict(entry, run=number)
    return total, peak


def _period_of(recorded: dict) -> str:
    """The bounds of a period as given: both, the start alone, the end alone or none."""
    start, until = recorded['from'], recorded['until']
    if start is not None and until is not None:
        return f'с {start} по {until}'
    return (f'с {start}, конец не ограничен' if start is not None else
            f'до {until}, начало не ограничено' if until is not None else 'не ограничен')


def _record_text(recorded: dict) -> str:
    """A period of sweeps as one phrase: its time, its length and its number of sweeps."""
    return (f"свипы записаны с {recorded['started_at']} по {recorded['ended_at']}, "
            f"{decimal_text(recorded['duration_seconds'])} с: {plural(recorded['sweeps'], *SWEEPS)}")


def _conditions_text(conditions: dict) -> str:
    between = conditions['between_seconds']
    gap_phrase = (f"через {decimal_text(between)} с после конца эталона" if between >= 0
                  else f"за {decimal_text(-between)} с до конца последнего свипа эталона")
    return (
        f"Условия. Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. "
        f"Эталон: период {_period_of(conditions['baseline'])}; {_record_text(conditions['baseline'])}. "
        f"Наблюдение: период {_period_of(conditions)}; {_record_text(conditions)}, {gap_phrase}; учтены свипы, "
        f"поступившие в архив с порядковым номером не больше {conditions['boundary']}. Отличие — уровень частоты не "
        f"менее чем на {decimal_text(conditions['increase_db'])} dB выше эталона."
    )


def _bin_text(entry: dict) -> str:
    return (f"{frequency_text(entry['frequency_hz'])} — {entry['exceeding']} из {entry['samples']}"
            f" (эталон {decimal_text(entry['baseline_dbm'])} dBm, наибольший прирост "
            f"{decimal_text(entry['increase_db'])} dB, уровень {decimal_text(entry['level_dbm'])} dBm, свип "
            f"{shown(entry['sweep_id'])}, с {entry['first_at']} по {entry['last_at']})")


def _run_found_text(run: dict) -> str:
    registered = run['registered']
    increase = decimal_text(registered['increase_db'])
    exceeding, total = registered['exceeding_samples'], registered['samples']
    scale = f"{plural(run['sweeps'], *SWEEPS)} × {plural(run['points'], *BINS)}"
    if not exceeding:
        return (f"По приросту {increase} dB отличий не зарегистрировано: все {plural(total, *SAMPLES)} ({scale}) не "
                'выше эталона на этот прирост. Это не означает отсутствия устройств.')
    places = registered['bins_with_exceedance']
    listed = '; '.join(_bin_text(entry) for entry in run['bins'][:MAX_SHOWN_BINS])
    more = '; полный список — в артефакте отличий (--json)' if places > MAX_SHOWN_BINS else ''
    return (f"По приросту {increase} dB {'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} "
            f"{plural(exceeding, *SAMPLES)} из {total} ({scale}) — в {plural(places, *IN_BINS)} из "
            f"{run['points']}: {listed}{more}.")


def _run_text(number: int, run: dict) -> list:
    head = (f"Участок {number}: с {run['started_at']} по {run['ended_at']}, "
            f"{decimal_text(run['duration_seconds'])} с; диапазон {frequency_text(run['min_hz'])}–"
            f"{frequency_text(run['max_hz'])}, {plural(run['points'], *BINS)}, {plural(run['sweeps'], *SWEEPS)}")
    if not run['compared']:
        return [head + '; сетки в эталоне нет, участок не сравнивался.']
    variants = run['settings_variants']
    settings = 'одинаковы в эталоне и наблюдении' if variants == 1 else f'различаются: {plural(variants, *VARIANTS)}'
    return [head + f"; эталон — {plural(run['baseline_sweeps'], *SWEEPS)} той же сетки; настройки свипа {settings}.",
            _run_found_text(run)]


def _total_text(difference: dict) -> str:
    registered = difference['registered']
    increase = decimal_text(registered['increase_db'])
    exceeding = registered['exceeding_samples']
    if not registered['runs_compared']:
        return ('Зарегистрированное за период. Ни один участок наблюдения не сравнивался с эталоном: их сетки в '
                'эталоне нет.')
    if not exceeding:
        return (f"Зарегистрированное за период. По приросту {increase} dB отличий не зарегистрировано: все "
                f"{plural(registered['samples'], *SAMPLES)} не выше эталона на этот прирост. Это не означает "
                'отсутствия устройств.')
    places = sum(run['registered']['bins_with_exceedance'] for run in difference['runs'] if run['compared'])
    peak = difference['peak']
    return (f"Зарегистрированное за период. По приросту {increase} dB "
            f"{'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} {plural(exceeding, *SAMPLES)} из "
            f"{registered['samples']} — в {plural(places, *IN_BINS)} сетки. Наибольший прирост за период: "
            f"{decimal_text(peak['increase_db'])} dB на частоте {frequency_text(peak['frequency_hz'])} — уровень "
            f"{decimal_text(peak['level_dbm'])} dBm против эталона {decimal_text(peak['baseline_dbm'])} dBm, свип "
            f"{shown(peak['sweep_id'])}, участок {peak['run']}.")


def render_difference(difference: dict) -> str:
    """Return the difference from the baseline as Russian text for a report.

    Every number of the text is in the difference. At most ``MAX_SHOWN_RUNS``
    runs are described and in each at most ``MAX_SHOWN_BINS`` bins; the rest is
    counted, and what the difference does not establish is the last part.
    """
    runs = difference['runs']
    hidden = len(runs) - MAX_SHOWN_RUNS
    return '\n'.join([
        'Отличия от эталона по архиву сеанса',
        '',
        'Описывает, где наблюдение за период отличается от эталона — уровня каждой частоты сетки в эталонном периоде '
        'той же записи. Это не заключение об отсутствии устройств.',
        '',
        _conditions_text(difference['conditions']),
        '',
        *(line for number, run in enumerate(runs[:MAX_SHOWN_RUNS], start=1) for line in (*_run_text(number, run), '')),
        *((f"Ещё {plural(hidden, *RUNS)} не показаны; их данные — в артефакте отличий (--json).", '')
          if hidden > 0 else ()),
        _total_text(difference),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in difference['not_established']),
        '',
    ])
