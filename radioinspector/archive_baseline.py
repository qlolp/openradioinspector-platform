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
import json
import math
from statistics import median

from .archive_reader import _with_spaces
from .contracts import format_time, parse_time
from .observation_conclusion import LIMITS
from .period_conclusion import EDGES_TEXT, SELECTION_TEXT, _conditions, _edges, period_bounds
from .report_text import BINS, SAMPLES, SWEEPS, decimal_text, frequency_text, is_one, plural, shown
from .sweep_settings import acquisition_settings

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
# The conclusions of the core over intervals say they use no level: this one compares levels, so it says so itself.
PROBABILITY_TEXT = ('Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с эталоном той же '
                    'записи и не моделирует приёмник, отношение сигнал/шум и детектор.')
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


def _settings(item: dict) -> str:
    """The settings of a sweep without its per-sweep metadata, as the key of a variant; damaged settings are named."""
    try:
        settings = acquisition_settings(item['settings'])
    except ValueError as exc:
        raise ValueError(f"Настройки свипа {shown(item['id'])} в архиве некорректны") from exc
    # Per-sweep metadata is not a setting: it would make every sweep a variant of its own.
    return json.dumps(settings, sort_keys=True, ensure_ascii=False)


def _key(item: dict) -> tuple:
    """The place of a sweep in the record: by start time and ID, as the core orders a window."""
    return parse_time(item['interval']['started_at']), item['id'].encode('utf-8')


def _owner(item: dict) -> tuple:
    return item['session_id'], item['stream_id']


def _check_owner(item: dict, first: dict) -> None:
    if _owner(item) != _owner(first):
        raise ValueError('Свипы периода принадлежат разным сеансам или потокам')


class _GridReference:
    """Every level of every baseline sweep of one grid, column by column; the median of a column is its baseline."""

    def __init__(self, item: dict) -> None:
        self.grid = list(item['frequencies_hz'])
        self.columns = [array('d') for _ in self.grid]
        self.sweeps = 0
        self.settings: set = set()
        self.levels: list = []

    def add(self, item: dict) -> None:
        if self.sweeps >= MAX_BASELINE_SWEEPS:
            raise ValueError(SWEEPS_CAP.format(count=self.sweeps + 1, most=_with_spaces(MAX_BASELINE_SWEEPS)))
        if (self.sweeps + 1) * len(self.grid) > MAX_BASELINE_VALUES:
            raise ValueError(VALUES_CAP.format(count=_with_spaces((self.sweeps + 1) * len(self.grid)),
                                                  most=_with_spaces(MAX_BASELINE_VALUES)))
        for column, level in zip(self.columns, item['levels']):
            column.append(level)
        self.sweeps += 1

    def finish(self) -> None:
        """The baseline of every bin — the median of its column; the columns themselves are let go."""
        self.levels = [median(column) for column in self.columns]
        self.columns = []


class _Baseline:
    """The baseline period sweep by sweep, grid by grid, in the order of the record."""

    def __init__(self) -> None:
        self.first = None
        self.last = None
        self.total = 0
        self.record = hashlib.sha256()
        self.grids: dict = {}
        self._order = None

    def add(self, item: dict) -> None:
        order = _key(item)
        if self._order is not None and order <= self._order:
            raise ValueError('Свипы периода должны идти в порядке времени начала')
        if self.first is None:
            self.first = item
        else:
            _check_owner(item, self.first)
        settings = _settings(item)
        reference = self.grids.get(tuple(item['frequencies_hz']))
        if reference is None:
            reference = self.grids[tuple(item['frequencies_hz'])] = _GridReference(item)
        reference.add(item)
        reference.settings.add(settings)
        self._order, self.last = order, item
        self.record.update(item['sha256'])
        self.total += 1


class _Run:
    """One run of a constant grid of the observation, compared with the baseline of that grid or found without one."""

    def __init__(self, item: dict, reference) -> None:
        self.grid = list(item['frequencies_hz'])
        self.started_at = item['interval']['started_at']
        self.first_id = item['id']
        self.sweeps = 0
        self.ended_at = ''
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

    def add(self, item: dict, increase: float) -> None:
        if self.reference is not None:
            baseline, started, identifier = self.reference.levels, item['interval']['started_at'], item['id']
            for offset, level in enumerate(item['levels']):
                rise = level - baseline[offset]
                if rise < increase:
                    continue
                self.counts[offset] += 1
                # The first sweep of the record among equals keeps the greatest rise.
                if self.rises[offset] is None or rise > self.rises[offset]:
                    self.rises[offset], self.levels[offset], self.sweep_ids[offset] = rise, level, identifier
                if self.first_at[offset] is None:
                    self.first_at[offset] = started
                self.last_at[offset] = started
        self.settings.add(_settings(item))
        self.sweeps += 1
        self.ended_at, self.last_id = item['interval']['ended_at'], item['id']

    def result(self, increase: float) -> dict:
        reference = self.reference
        result = {
            'started_at': self.started_at, 'ended_at': self.ended_at,
            'duration_seconds': ((parse_time(self.ended_at) - parse_time(self.started_at)) // MICROSECOND) / 1_000_000,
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
        self.first = None
        self.last = None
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
        order = _key(item)
        if self._order is not None and order <= self._order:
            raise ValueError('Свипы периода должны идти в порядке времени начала')
        if self.first is None:
            self.first = item
            if _owner(item) != _owner(self.baseline.first):
                raise ValueError('Свипы эталона и наблюдения принадлежат разным сеансам или потокам')
        else:
            _check_owner(item, self.first)
        # A run lasts as long as the grid stays the same.
        if self.run is None or item['frequencies_hz'] != self.run.grid:
            self.close()
            self.run = _Run(item, self.baseline.grids.get(tuple(item['frequencies_hz'])))
        self.run.add(item, self.increase)
        self._order, self.last = order, item
        self.record.update(item['sha256'])
        self.total += 1

    def result(self, baseline_start, baseline_until, start, until, boundary) -> dict:
        self.close()
        if self.first is None:
            raise ValueError(NO_SWEEPS)
        conditions = dict(_conditions(self.first, self.last, self.total, self.runs, start, until, boundary))
        del conditions['runs']
        recorded = _conditions(self.baseline.first, self.baseline.last, self.baseline.total, [], baseline_start,
                               baseline_until, boundary)
        conditions.update(
            increase_db=self.increase, comparison=COMPARISON,
            baseline={name: recorded[name] for name in (
                'from', 'until', 'started_at', 'ended_at', 'duration_seconds', 'before_seconds', 'after_seconds',
                'sweeps')},
            # From the end of the last sweep of the baseline to the start of the first one of the observation.
            between_seconds=((parse_time(self.first['interval']['started_at'])
                              - parse_time(self.baseline.last['interval']['ended_at'])) // MICROSECOND) / 1_000_000,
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
              *({'code': 'probability', 'text': PROBABILITY_TEXT} if code == 'probability'
                else {'code': code, 'text': text} for code, text in LIMITS if code != 'one_frequency'),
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
    observed = conditions['before_seconds'] or conditions['after_seconds']
    if observed:
        limits.append({'code': 'period_edges', 'text': EDGES_TEXT.format(edges=_edges(
            conditions['before_seconds'], conditions['after_seconds']))})
    recorded = conditions['baseline']
    if recorded['before_seconds'] or recorded['after_seconds']:
        limits.append({'code': 'baseline_edges', 'text': BASELINE_EDGES_TEXT.format(edges=_edges(
            recorded['before_seconds'], recorded['after_seconds']))})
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
    return (
        f"Условия. Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. "
        f"Эталон: период {_period_of(conditions['baseline'])}; {_record_text(conditions['baseline'])}. "
        f"Наблюдение: период {_period_of(conditions)}; {_record_text(conditions)}, через "
        f"{decimal_text(conditions['between_seconds'])} с после конца эталона; учтены свипы, поступившие в архив с "
        f"порядковым номером не больше {conditions['boundary']}. Отличие — уровень частоты не менее чем на "
        f"{decimal_text(conditions['increase_db'])} dB выше эталона."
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
