"""A conclusion for a period of one stream read from the session archive; never a claim that no device is present.

A person names the period; the sweeps are all the ones the stream recorded in
it, in the order of the record. The conclusion says of the period what the
conclusion of a window says of it — the conditions, what was registered
against one threshold and what the timing allows to conclude — and adds what
only a long record shows. A change of the frequency grid splits the period
into runs, each judged by its own sweeps. The longest intervals between two
sweeps are listed with their time, and the ends of the period that the record
does not reach are named as not observed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib

from .contracts import format_time, parse_time
from .observation_conclusion import (
    IDENTIFICATION_TEXT, level_limits, registered_summary, threshold_value, timing_block, timing_text,
)
from .report_text import (
    BINS, SAMPLES, SWEEPS, decimal_text, frequency_text, is_one, percent_text, plural, shown,
)
from .sweep_intercept import summarize_intercept_micros, validate_intercept_request
from .sweep_settings import SettingsKeyCache

METHOD = 'archive_period_observation_conclusion'
MICROSECOND = timedelta(microseconds=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MAX_LARGEST = 5
MAX_SHOWN_RUNS = 10
RUNS = ('участок', 'участка', 'участков')
# The same noun with «в» and «внутри»: only one takes the singular.
IN_RUNS = ('участке', 'участках', 'участках')
OF_RUNS = ('участка', 'участков', 'участков')
TRANSITIONS = ('переход', 'перехода', 'переходов')
VARIANTS = ('различный набор', 'различных набора', 'различных наборов')
SELECTION_TEXT = ('Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие '
                  'позднее, в него не входили.')
EDGES_TEXT = ('Период задан шире записи: {edges} свипов потока в архиве нет, наблюдение в это время '
              'не оценивалось.')
VARIED_TEXT = ('Настройки свипа различаются внутри {runs}: уровни сравнивались с одним порогом при разных условиях '
               'измерения.')
RUNS_TEXT = ('Границы по времени посчитаны отдельно для каждого участка и только по его свипам: в остальное время '
             'периода частота участка могла наблюдаться лишь другими участками, если их сетка её покрывает, и это в '
             'расчёт не входит.')
DURATIONS_TEXT = 'Из длительностей не вышел список для расчёта: задайте длительности ключом --durations'


def period_bounds(start, until) -> tuple:
    """The period as UTC moments, ``None`` where it is open; the end must follow the start."""
    begin = None if start is None else parse_time(start, 'время начала периода')
    end = None if until is None else parse_time(until, 'время конца периода')
    if begin is not None and end is not None and end <= begin:
        raise ValueError('Конец периода должен быть позже начала')
    return begin, end


def _durations(durations_seconds) -> list:
    try:
        _, durations = validate_intercept_request(
            {'sweep_id': 'durations', 'before': 0, 'after': 0, 'durations_seconds': durations_seconds}
        )
    except (ValueError, TypeError) as exc:
        raise ValueError(DURATIONS_TEXT) from exc
    return durations


def validate_period_request(payload) -> tuple[str | None, str | None, str | None, float, list[float]]:
    """Validate a read-only period observation conclusion HTTP/client request."""
    if not isinstance(payload, dict):
        raise ValueError('Некорректный запрос заключения за период')
    required = {'threshold_dbm', 'durations_seconds'}
    allowed = required | {'stream_id', 'from', 'until'}
    if not required <= set(payload) <= allowed:
        raise ValueError(
            'Запрос заключения за период принимает threshold_dbm, durations_seconds и необязательные stream_id, from, until'
        )
    threshold = threshold_value(payload.get('threshold_dbm'))
    if threshold is None:
        raise ValueError('Для заключения за период нужен порог dBm')
    durations = _durations(payload.get('durations_seconds'))
    stream_id = payload.get('stream_id')
    if stream_id is not None:
        if not isinstance(stream_id, str) or not stream_id.strip() or len(stream_id) > 128:
            raise ValueError('stream_id должен быть непустой строкой до 128 символов или null')
        try:
            stream_id.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise ValueError('stream_id содержит некорректные символы UTF-8') from exc
    raw_from, raw_until = payload.get('from'), payload.get('until')
    begin, end = period_bounds(raw_from, raw_until)
    norm_from = None if begin is None else format_time(begin)
    norm_until = None if end is None else format_time(end)
    return stream_id, norm_from, norm_until, threshold, durations


@dataclass
class _Run:
    """What is kept of one run of a constant grid while the period streams through."""
    grid: list
    started_at: str
    started_us: int
    first_id: str
    counts: list
    sweeps: int = 0
    ended_at: str = ''
    ended_us: int = 0
    last_id: str = ''
    starts_us: list = field(default_factory=list)
    ends_us: list = field(default_factory=list)
    settings: set = field(default_factory=set)
    peak: tuple = ()

    def add(self, item: dict, started_us: int, ended_us: int, settings_key: str, threshold: float) -> None:
        levels, identifier = item['levels'], item['id']
        self.starts_us.append(started_us - self.started_us)
        self.ends_us.append(ended_us - self.started_us)
        self.sweeps += 1
        # Per-sweep metadata is not a setting: it would make every sweep a variant of its own.
        self.settings.add(settings_key)
        top = max(levels)
        if not self.peak or top > self.peak[0]:
            # The first sweep of the record among equals, and the first bin of that sweep.
            self.peak = (top, levels.index(top), identifier)
        if top > threshold:
            counts = self.counts
            for index, level in enumerate(levels):
                if level > threshold:
                    counts[index] += 1
        if self.sweeps == 1 or ended_us >= self.ended_us:
            self.ended_us = ended_us
            self.ended_at = item['interval']['ended_at']
        self.last_id = identifier

    def result(self, threshold: float, durations: list) -> dict:
        grid = self.grid
        points = len(grid)
        # The timing reads the intervals of the run only.
        summary = summarize_intercept_micros(self.starts_us, self.ends_us, durations)
        level, offset, sweep_id = self.peak
        return {
            'started_at': self.started_at,
            'ended_at': self.ended_at,
            'duration_seconds': (self.ended_us - self.started_us) / 1_000_000,
            'first_sweep_id': self.first_id,
            'last_sweep_id': self.last_id,
            'min_hz': grid[0],
            'max_hz': grid[-1],
            'points': points,
            'sweeps': self.sweeps,
            'settings_variants': len(self.settings),
            'registered': registered_summary(threshold, 'strictly_greater', self.counts, grid, self.sweeps),
            'peak': {'level': level, 'frequency_hz': grid[offset], 'offset': offset, 'sweep_id': sweep_id},
            'timing': timing_block(summary),
        }


class _Gaps:
    """The intervals between two consecutive sweeps of the period; the longest are kept."""

    def __init__(self) -> None:
        self.count = 0
        self.total = 0
        # (microseconds, minus the position, entry), the longest first: the last is the first to go.
        self.largest: list = []

    def add(self, prev_ended_us: int, prev_ended_str: str, prev_id: str, started_us: int, item: dict) -> None:
        idle = started_us - prev_ended_us
        position = self.count
        self.count += 1
        if idle <= 0:
            return
        self.total += idle
        key = (idle, -position)
        if len(self.largest) < MAX_LARGEST or key > self.largest[-1][:2]:
            self.largest.append((idle, -position, {
                'after_sweep_id': prev_id, 'before_sweep_id': item['id'], 'from': prev_ended_str,
                'until': item['interval']['started_at'], 'seconds': idle / 1_000_000,
            }))
            # Longest first; among equals the earlier one.
            self.largest.sort(key=lambda row: (row[0], row[1]), reverse=True)
            del self.largest[MAX_LARGEST:]

    def result(self) -> dict:
        return {'count': self.count, 'total_seconds': self.total / 1_000_000,
                'largest': [row[2] for row in self.largest]}


class _Builder:
    """Consumes the period sweep by sweep and keeps only what the conclusion needs."""

    def __init__(self, threshold: float, durations: list) -> None:
        from .archive_reader import _UtcClock
        self.threshold, self.durations = threshold, durations
        self.clock = _UtcClock()
        self.settings_cache = SettingsKeyCache()
        self.record = hashlib.sha256()
        self.gaps = _Gaps()
        self.runs: list = []
        self.run = None
        self.prev_order = None
        self.prev_ended_us = 0
        self.prev_ended_str = ''
        self.prev_id = ''
        self.first = None
        self.last = None
        self.max_ended_us = 0
        self.max_ended_at = ''
        self.total = 0

    def close(self) -> None:
        if self.run is not None:
            self.runs.append(self.run.result(self.threshold, self.durations))
            self.run = None

    def add(self, item: dict) -> None:
        interval = item['interval']
        started_us, _ = self.clock.parse(interval['started_at'])
        ended_us, _ = self.clock.parse(interval['ended_at'])
        identifier = item['id']
        order = (started_us, identifier.encode('utf-8'))
        if self.prev_order is not None and order <= self.prev_order:
            raise ValueError('Свипы периода должны идти в порядке времени начала')
        if self.first is None:
            self.first = item
            self.max_ended_us = ended_us
            self.max_ended_at = interval['ended_at']
        elif (item['session_id'], item['stream_id']) != (self.first['session_id'], self.first['stream_id']):
            raise ValueError('Свипы периода принадлежат разным сеансам или потокам')
        elif ended_us >= self.max_ended_us:
            self.max_ended_us = ended_us
            self.max_ended_at = interval['ended_at']
        if self.prev_order is not None:
            self.gaps.add(self.prev_ended_us, self.prev_ended_str, self.prev_id, started_us, item)
        self.prev_order = order
        self.prev_ended_us = ended_us
        self.prev_ended_str = interval['ended_at']
        self.prev_id = identifier
        self.last = item
        self.record.update(item['sha256'])
        self.total += 1
        try:
            settings_key = self.settings_cache.key(item['settings'])
        except ValueError as exc:
            raise ValueError(f'Настройки свипа {shown(identifier)} в архиве некорректны') from exc
        # A run lasts as long as the grid stays the same.
        if self.run is None or item['frequencies_hz'] != self.run.grid:
            self.close()
            grid = list(item['frequencies_hz'])
            self.run = _Run(grid, interval['started_at'], started_us, identifier, counts=[0] * len(grid))
        self.run.add(item, started_us, ended_us, settings_key, self.threshold)

    def result(self, start, until, boundary) -> dict:
        self.close()
        if self.first is None:
            raise ValueError('За период нет свипов: заключение не строится')
        if type(boundary) is not int or boundary < 0:
            raise ValueError('Граница поступления должна быть целым неотрицательным числом')
        conditions = _conditions(self.first, self.last, self.total, self.runs, start, until, boundary,
                                 ended_at=self.max_ended_at)
        # The part of the period a run covers: its timing is judged inside its own time.
        duration = conditions['duration_seconds']
        runs = [dict(run, period_share=run['duration_seconds'] / duration if duration else 1.0) for run in self.runs]
        return {
            'method': METHOD,
            'source': {
                'session_id': conditions['session_id'], 'stream_id': conditions['stream_id'],
                'from': conditions['from'], 'until': conditions['until'], 'boundary': boundary,
                'sweeps': self.total, 'record_sha256': self.record.hexdigest(),
            },
            'conditions': conditions,
            'runs': runs,
            'registered': _total(runs, self.threshold),
            'peak': _period_peak(runs),
            'between_sweeps': self.gaps.result(),
            'durations_seconds': self.durations,
            'detection_probability': None,
            'not_established': _limits(runs, conditions['before_seconds'], conditions['after_seconds']),
        }


def build_period(items, threshold_dbm, durations_seconds, *, start=None, until=None, boundary=None) -> dict:
    """Consume validated sweeps of one period; return the conclusion over them.

    ``items`` are sweeps as ``archive_reader.period`` yields them: checked, in
    the order of the record, each with the digest of its row. ``start`` and
    ``until`` are the bounds of the period the reader selected by, ``boundary``
    the last ordinal of arrival it saw; they come into the result as the source
    of the conclusion. The result is a detached snapshot: it shares no mutable
    object with the sweeps.
    """
    threshold = threshold_value(threshold_dbm)
    if threshold is None:
        raise ValueError('Для заключения за период нужен порог dBm')
    builder = _Builder(threshold, _durations(durations_seconds))
    for item in items:
        builder.add(item)
    return builder.result(start, until, boundary)


def _conditions(first: dict, last: dict, total: int, runs: list, start, until, boundary: int, *,
                ended_at: str | None = None) -> dict:
    begin, end = period_bounds(start, until)
    final_ended_at = last['interval']['ended_at'] if ended_at is None else ended_at
    started, ended = parse_time(first['interval']['started_at']), parse_time(final_ended_at)
    return {
        'session_id': first['session_id'],
        'stream_id': first['stream_id'],
        'from': None if begin is None else format_time(begin),
        'until': None if end is None else format_time(end),
        'started_at': first['interval']['started_at'],
        'ended_at': final_ended_at,
        # Whole microseconds, as the estimates are: the period has the resolution of the record.
        'duration_seconds': ((ended - started) // MICROSECOND) / 1_000_000,
        'before_seconds': None if begin is None else max(0, (started - begin) // MICROSECOND) / 1_000_000,
        'after_seconds': None if end is None else max(0, (end - ended) // MICROSECOND) / 1_000_000,
        'sweeps': total,
        'runs': len(runs),
        'boundary': boundary,
    }


def _total(runs: list, threshold: float) -> dict:
    """What the period registered, summed over its runs; the frequencies stay in the runs."""
    return {
        'threshold_dbm': threshold,
        'comparison': 'strictly_greater',
        'exceeding_samples': sum(run['registered']['exceeding_samples'] for run in runs),
        'samples': sum(run['registered']['sample_count'] * run['registered']['bins'] for run in runs),
        'runs_with_exceedance': sum(1 for run in runs if run['registered']['exceeding_samples']),
    }


def _period_peak(runs: list) -> dict:
    """The highest level of the period: in the first run among equals."""
    best = max(range(len(runs)), key=lambda index: (runs[index]['peak']['level'], -index))
    return dict(runs[best]['peak'], run=best + 1)


def _edges(before, after) -> str:
    """The ends of the period without a sweep: one of them or both."""
    ends = []
    if before is not None and before > 0:
        ends.append(f'до первого свипа {decimal_text(before)} с')
    if after is not None and after > 0:
        ends.append(f'после последнего {decimal_text(after)} с')
    return ' и '.join(ends)


def _varied_places(varied: list) -> str:
    """Where the settings vary: up to three runs with their number of variants, or a count of runs."""
    if len(varied) > 3:
        return plural(len(varied), *OF_RUNS)
    return ' и '.join(f"участка {number} ({plural(count, *VARIANTS)})" for number, count in varied)


def _limits(runs: list, before, after) -> list:
    """What no conclusion of a period establishes, whatever it registered."""
    exceeding = sum(run['registered']['exceeding_samples'] for run in runs)
    limits = [{'code': 'selection', 'text': SELECTION_TEXT},
              *level_limits('с одним порогом')]
    if exceeding:
        limits.append({'code': 'identification', 'text': IDENTIFICATION_TEXT})
    if (before is not None and before > 0) or (after is not None and after > 0):
        limits.append({'code': 'period_edges', 'text': EDGES_TEXT.format(edges=_edges(before, after))})
    if len(runs) > 1:
        limits.append({'code': 'several_runs', 'text': RUNS_TEXT})
    varied = [(number, run['settings_variants']) for number, run in enumerate(runs, start=1)
              if run['settings_variants'] > 1]
    if varied:
        limits.append({'code': 'different_settings', 'text': VARIED_TEXT.format(runs=_varied_places(varied))})
    return limits


def _period_text(conditions: dict) -> str:
    start, until = conditions['from'], conditions['until']
    if start is not None and until is not None:
        return f'Период задан с {start} по {until}.'
    if start is not None:
        return f'Период задан с {start}, конец не ограничен.'
    if until is not None:
        return f'Период задан до {until}, начало не ограничено.'
    return 'Период не ограничен: входят все свипы потока, записанные в архив.'


def _conditions_text(conditions: dict) -> str:
    return (
        f"Условия. Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. "
        f"{_period_text(conditions)} Свипы записаны с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{decimal_text(conditions['duration_seconds'])} с: {plural(conditions['sweeps'], *SWEEPS)} в "
        f"{plural(conditions['runs'], *IN_RUNS)} с постоянной сеткой частот; учтены свипы, поступившие в архив с "
        f"порядковым номером не больше {conditions['boundary']}. Уровни в dBm. Каждая частота сетки измерена по "
        f"одному разу за свип."
    )


def _run_found_text(run: dict) -> str:
    registered = run['registered']
    head = f"По порогу {decimal_text(registered['threshold_dbm'])} dBm (строго выше) "
    total = registered['sample_count'] * registered['bins']
    scale = f"{plural(registered['sample_count'], *SWEEPS)} × {plural(registered['bins'], *BINS)}"
    exceeding = registered['exceeding_samples']
    if not exceeding:
        return (head + f'превышений не зарегистрировано: все {plural(total, *SAMPLES)} ({scale}) не выше порога. '
                'Это не означает отсутствия устройств.')
    listed = ', '.join(f"{frequency_text(entry['frequency_hz'])} — {entry['exceeding']} из {entry['samples']}"
                       for entry in registered['top_bins'])
    places = registered['bins_with_exceedance']
    where = 'частотном отсчёте' if is_one(places) else f'{places} частотных отсчётах'
    more = ('; полный список — в артефакте заключения (--json)'
            if places > len(registered['top_bins']) else '')
    return (f"{head}{'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} {plural(exceeding, *SAMPLES)} "
            f"из {total} ({scale}) — в {where} из {registered['bins']}: {listed}{more}.")


def _run_text(number: int, run: dict, several: bool) -> list:
    variants = run['settings_variants']
    settings = ('одинаковы во всех свипах' if variants == 1 else f'различаются: {plural(variants, *VARIANTS)}')
    peak = run['peak']
    share = f" ({percent_text(run['period_share'])} времени периода)" if several else ''
    return [
        f"Участок {number}: с {run['started_at']} по {run['ended_at']}, "
        f"{decimal_text(run['duration_seconds'])} с{share}; диапазон {frequency_text(run['min_hz'])}–"
        f"{frequency_text(run['max_hz'])}, {plural(run['points'], *BINS)}, {plural(run['sweeps'], *SWEEPS)}; "
        f"настройки свипа {settings}.",
        f"{_run_found_text(run)} Наибольший уровень на участке: {decimal_text(peak['level'])} dBm на частоте "
        f"{frequency_text(peak['frequency_hz'])}, свип {shown(peak['sweep_id'])}.",
        timing_text(run['timing'], scope=('участке', 'участка'), explain=number == 1),
    ]


def _total_text(conclusion: dict) -> str:
    registered, runs = conclusion['registered'], conclusion['runs']
    head = f"Зарегистрированное за период. По порогу {decimal_text(registered['threshold_dbm'])} dBm (строго выше) "
    exceeding = registered['exceeding_samples']
    if not exceeding:
        return (head + f"превышений не зарегистрировано: все {plural(registered['samples'], *SAMPLES)} не выше "
                'порога. Это не означает отсутствия устройств.')
    places = registered['runs_with_exceedance']
    return (head + f"{'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} "
            f"{plural(exceeding, *SAMPLES)} из {registered['samples']} — в {plural(places, *IN_RUNS)} из {len(runs)}; "
            'частоты и числа — в участках выше.')


def _between_text(between: dict) -> str:
    count, total = between['count'], between['total_seconds']
    if not count:
        return 'Промежутки между свипами. В периоде один свип: промежутков между свипами нет.'
    head = (f"Промежутки между свипами. Всего {decimal_text(total)} с за {plural(count, *TRANSITIONS)} между "
            'свипами')
    if not between['largest']:
        return head + ': каждый следующий свип начался не позднее конца предыдущего.'
    listed = '; '.join(
        f"с {entry['from']} по {entry['until']} ({decimal_text(entry['seconds'])} с) между свипами "
        f"{shown(entry['after_sweep_id'])} и {shown(entry['before_sweep_id'])}" for entry in between['largest'])
    return head + f". Наибольшие ({len(between['largest'])}): {listed}."


def render_period(conclusion: dict) -> str:
    """Return the conclusion over the period as Russian text for a report.

    Every number of the text is in the conclusion, and no sentence of it claims
    more: what the period does not establish is the last section. At most
    ``MAX_SHOWN_RUNS`` runs are described; the rest are counted.
    """
    runs = conclusion['runs']
    peak = conclusion['peak']
    hidden = len(runs) - MAX_SHOWN_RUNS
    several = len(runs) > 1
    return '\n'.join([
        'Заключение за период по архиву сеанса',
        '',
        'Описывает условия наблюдения за период и то, что в нём зарегистрировано, по свипам, которые поток '
        'записал в архив. Это не заключение об отсутствии устройств.',
        '',
        _conditions_text(conclusion['conditions']),
        '',
        *(line for number, run in enumerate(runs[:MAX_SHOWN_RUNS], start=1)
          for line in (*_run_text(number, run, several), '')),
        *((f"Ещё {plural(hidden, *RUNS)} не показаны; их данные — в артефакте заключения (--json).", '')
          if hidden > 0 else ()),
        _total_text(conclusion) + f" Наибольший уровень за период: {decimal_text(peak['level'])} dBm на частоте "
        f"{frequency_text(peak['frequency_hz'])}, свип {shown(peak['sweep_id'])}, участок {peak['run']}.",
        '',
        _between_text(conclusion['between_sweeps']),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in conclusion['not_established']),
        '',
    ])
