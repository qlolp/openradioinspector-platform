"""The dossier of one candidate frequency over a period of a session archive; never a name for its source.

Detected energy is a candidate for an investigation, not a label. For one
point of the frequency grid the dossier collects what a long record shows: in
how many sweeps the point was measured and in how many of them its level was
above the threshold, into which episodes those sweeps fall, how the episodes
repeat, what the level was and how wide the excess was. It names the sweeps,
so that the record can be opened again, and it states what it does not
establish: who is on the air is not among the things an archive of levels says.
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import timedelta
import hashlib
import heapq
from statistics import median

from .archive_reader import _UtcClock
from .contracts import format_time
from .observation_conclusion import IDENTIFICATION_TEXT, level_limits, threshold_value
from .period_conclusion import EDGES_TEXT, SELECTION_TEXT, _conditions, _edges, _period_text, period_bounds
from .report_text import (
    BINS, LACKING, SAMPLES, SWEEPS, decimal_text, frequency_text, percent_text, plural, shown,
)
from .session_journal import (
    BREAK_FACTOR, MAX_GAP_MICROSECONDS, OPTION_TEXT, RULE_TEXT, break_limit, gap_microseconds, record_cycles,
)
from .sweep_context import MAX_FREQUENCY_HZ
from .sweep_settings import SettingsKeyCache
from .sweep_threshold import _median as _safe_float_median

METHOD = 'archive_candidate_dossier'
MICROSECOND = timedelta(microseconds=1)
MAX_KEPT_EPISODES = 1000
MAX_SHOWN_EPISODES = 20
# An interval between the beginnings of two episodes differs from the rhythm when it leaves the median by more
# than this share of it, in percent.
TOLERANCE = 10
EPISODES = ('эпизод', 'эпизода', 'эпизодов')
INTERVALS = ('интервал', 'интервала', 'интервалов')
VARIANTS = ('различный набор', 'различных набора', 'различных наборов')
# «в 1 отсчёте», «в 2 отсчётах»: with «в» only one takes the singular.
IN_SAMPLES = ('отсчёте', 'отсчётах', 'отсчётах')
FREQUENCY_TEXT = ('Частота кандидата должна быть целым числом герц от 0 до '
                  + f'{MAX_FREQUENCY_HZ:,}'.replace(',', ' '))
NO_THRESHOLD = 'Для карточки кандидата нужен порог dBm'
UNCOVERED = ('Частота {frequency} Гц не является отсчётом сетки ни одного свипа периода: задайте частоту отсчёта — '
             'их перечисляют заключение за период и события по порогу')
EPISODE_DURATION_TEXT = ('Длительность эпизода — от начала первого свипа с превышением до конца последнего: передача могла '
                 'быть короче. Передачи короче промежутка между отсчётами этой частоты могли пройти незамеченными, '
                 'их число не оценивается.')
WIDTH_TEXT = ('Ширина посчитана по отсчётам сетки строго выше того же порога рядом с частотой: уже шага сетки не '
              'различается, слабые края и излучение за краями сетки не видны.')
BREAKS_TEXT = 'Разрывы записи длиннее {length} с разделяют эпизоды: по обе стороны разрыва могла быть одна передача.'
SETTINGS_TEXT = ('Настройки свипа в свипах с отсчётом этой частоты различаются ({variants}): уровни сравнивались с '
                 'одним порогом при разных условиях измерения.')


def frequency_value(value) -> int:
    """The candidate frequency as whole hertz: a whole number the core accepts a point of a grid to be; else refused."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_FREQUENCY_HZ:
        raise ValueError(FREQUENCY_TEXT)
    return value


def validate_dossier_request(payload) -> tuple[str | None, str | None, str | None, int, float, float | None]:
    """Validate a read-only candidate dossier HTTP/client request."""
    if not isinstance(payload, dict):
        raise ValueError('Некорректный запрос карточки кандидата')
    required = {'frequency_hz', 'threshold_dbm'}
    allowed = required | {'stream_id', 'from', 'until', 'max_gap_seconds'}
    if not required <= set(payload) <= allowed:
        raise ValueError(
            'Запрос карточки кандидата принимает frequency_hz, threshold_dbm и необязательные stream_id, from, until, max_gap_seconds'
        )
    frequency = frequency_value(payload.get('frequency_hz'))
    threshold = threshold_value(payload.get('threshold_dbm'))
    if threshold is None:
        raise ValueError(NO_THRESHOLD)
    stream_id = payload.get('stream_id')
    if stream_id is not None:
        if not isinstance(stream_id, str) or not stream_id.strip() or len(stream_id) > 128:
            raise ValueError('stream_id должен быть непустой строкой до 128 символов или null')
        try:
            stream_id.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise ValueError('stream_id содержит некорректные символы UTF-8') from exc
    raw_from = payload.get('from')
    if raw_from is not None and not isinstance(raw_from, str):
        raise ValueError('время начала периода должно быть ISO-строкой')
    raw_until = payload.get('until')
    if raw_until is not None and not isinstance(raw_until, str):
        raise ValueError('время конца периода должно быть ISO-строкой')
    begin, end = period_bounds(raw_from, raw_until)
    norm_from = None if begin is None else format_time(begin)
    norm_until = None if end is None else format_time(end)
    raw_gap = payload.get('max_gap_seconds')
    gap_us = gap_microseconds(raw_gap)
    if gap_us is not None and gap_us > MAX_GAP_MICROSECONDS:
        raise ValueError('Порог разрыва превышает допустимый предел')
    norm_gap = None if raw_gap is None else (0.0 if float(raw_gap) == 0.0 else float(raw_gap))
    return stream_id, norm_from, norm_until, frequency, threshold, norm_gap


def _width(grid: list, levels: list, offset: int, threshold: float) -> tuple:
    """The run of bins above the threshold around the candidate: its size, its two ends and whether it reaches an edge."""
    low, high = offset, offset
    while low > 0 and levels[low - 1] > threshold:
        low -= 1
    while high < len(levels) - 1 and levels[high + 1] > threshold:
        high += 1
    return high - low + 1, grid[low], grid[high], low == 0 or high == len(levels) - 1


class _Sweeps:
    """The sweeps of the period as far as the dossier needs them, in the order of the record."""

    def __init__(self, frequency_hz: int, threshold: float) -> None:
        self.frequency_hz, self.threshold = frequency_hz, threshold
        self.clock = _UtcClock()
        self.settings_cache = SettingsKeyCache()
        self.first = None
        self.last = None
        self.max_ended_us = 0
        self.max_ended_at = ''
        self.total = 0
        self.record = hashlib.sha256()
        self.covering = 0
        self.settings: set = set()
        self._last_grid = None
        self._last_offset = -1
        # (start_us, end_us, ID, level or None, width or None, start_str, end_str) per sweep.
        self.rows: list = []

    def add(self, item: dict) -> None:
        interval = item['interval']
        started_us, started_str = self.clock.parse(interval['started_at'])
        ended_us, ended_str = self.clock.parse(interval['ended_at'])
        identifier = item['id']
        if self.rows and (started_us, identifier.encode('utf-8')) <= (self.rows[-1][0], self.rows[-1][2].encode('utf-8')):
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
        self.last = item
        self.record.update(item['sha256'])
        self.total += 1
        try:
            settings_key = self.settings_cache.key(item['settings'])
        except ValueError as exc:
            raise ValueError(f'Настройки свипа {shown(identifier)} в архиве некорректны') from exc
        grid, levels = item['frequencies_hz'], item['levels']
        if grid == self._last_grid:
            offset = self._last_offset
        else:
            pos = bisect_left(grid, self.frequency_hz)
            offset = pos if (pos < len(grid) and grid[pos] == self.frequency_hz) else -1
            self._last_grid = list(grid)
            self._last_offset = offset
        level_val = None
        width_val = None
        if offset >= 0:
            # Per-sweep metadata is not a setting: it would make every sweep a variant of its own.
            self.settings.add(settings_key)
            self.covering += 1
            lv = levels[offset]
            if lv > self.threshold:
                level_val = lv
                width_val = _width(grid, levels, offset, self.threshold)
        self.rows.append((started_us, ended_us, identifier, level_val, width_val, started_str, ended_str))


class _Episodes:
    """The episodes of the candidate: counted as they close, the longest kept, the levels kept in full.

    An episode is closed by a sweep without an excess at the candidate or by a
    break of the record between two sweeps with one.
    """

    def __init__(self, limit) -> None:
        self.limit = limit
        self.count = 0
        self.total = 0
        self.single = 0
        self.breaks = 0
        self.levels: list = []
        self.starts: list = []
        self.peak = None
        # A heap of (microseconds, minus the position, entry): the shortest of the kept goes first.
        self.kept: list = []

    def feed(self, rows: list) -> None:
        run = []
        run_end_us = 0
        for row in rows:
            if row[3] is None:
                self.close(run)
                run = []
                continue
            if run:
                idle = row[0] - run_end_us
                if self.limit is not None and idle > self.limit:
                    self.close(run)
                    self.breaks += 1
                    run = []
            if not run or row[1] >= run_end_us:
                run_end_us = row[1]
            run.append(row)
        self.close(run)

    def close(self, run: list) -> None:
        if not run:
            return
        first, last = run[0], run[-1]
        end_row = max(run, key=lambda row: row[1])
        micros = end_row[1] - first[0]
        # The first sweep of the record among equals, for the level and for the width alike.
        peak, widest = max(run, key=lambda row: row[3]), max(run, key=lambda row: row[4][0])
        bins, low, high, edge = widest[4]
        position = self.count
        self.count += 1
        self.total += micros
        self.single += len(run) == 1
        self.levels.extend(row[3] for row in run)
        self.starts.append(first[0])
        if self.peak is None or peak[3] > self.peak[0]:
            self.peak = (peak[3], peak[2])
        heapq.heappush(self.kept, (micros, -position, {
            'from': first[5], 'until': end_row[6], 'seconds': micros / 1_000_000,
            'sweeps': len(run), 'first_sweep_id': first[2], 'last_sweep_id': last[2],
            'min_level': min(row[3] for row in run), 'max_level': peak[3], 'peak_sweep_id': peak[2],
            'width': {'bins': bins, 'min_hz': low, 'max_hz': high, 'sweep_id': widest[2], 'reaches_edge': edge},
        }))
        if len(self.kept) > MAX_KEPT_EPISODES:
            heapq.heappop(self.kept)

    def result(self) -> dict:
        # The longest first; among equals the earlier one.
        return {
            'count': self.count, 'total_seconds': self.total / 1_000_000, 'single_sweep': self.single,
            'kept': len(self.kept), 'list': [pair[2] for pair in sorted(self.kept, key=lambda pair: pair[:2], reverse=True)],
        }


def _schedule(starts: list) -> dict | None:
    """Intervals between the beginnings of the episodes: least, median and greatest, and how many leave the rhythm."""
    if len(starts) < 2:
        return None
    intervals = [later - earlier for earlier, later in zip(starts, starts[1:])]
    middle = median(intervals)
    # Whole numbers where the median is one: a tenth of the median compared without rounding.
    irregular = sum(100 * abs(value - middle) > TOLERANCE * middle for value in intervals)
    return {
        'intervals': len(intervals), 'min_seconds': min(intervals) / 1_000_000,
        'median_seconds': middle / 1_000_000, 'max_seconds': max(intervals) / 1_000_000,
        'irregular': irregular, 'tolerance_percent': TOLERANCE,
    }


def build_dossier(items, frequency_hz, threshold_dbm, *, max_gap_seconds=None, start=None, until=None,
                  boundary=None) -> dict:
    """Consume the sweeps of one period; return the dossier of one candidate over them.

    ``items`` are the sweeps of a stream as ``archive_reader.period`` yields
    them. ``frequency_hz`` is the candidate, a point of the grid of at least
    one sweep of the period, and ``threshold_dbm`` the level a sample has to
    exceed strictly. ``max_gap_seconds`` is the length an interval between two
    sweeps has to exceed to end an episode; without it three median cycles of
    the record are the rule, as in the journal of the session. ``boundary`` is
    the last ordinal of arrival that was seen; it comes into the result as the
    source of the dossier. The result shares no mutable object with the sweeps.
    """
    frequency, threshold = frequency_value(frequency_hz), threshold_value(threshold_dbm)
    if threshold is None:
        raise ValueError(NO_THRESHOLD)
    rule = gap_microseconds(max_gap_seconds)
    sweeps = _Sweeps(frequency, threshold)
    for item in items:
        sweeps.add(item)
    if sweeps.first is None:
        raise ValueError('За период нет свипов: карточка не строится')
    if type(boundary) is not int or boundary < 0:
        raise ValueError('Граница поступления должна быть целым неотрицательным числом')
    if not sweeps.covering:
        raise ValueError(UNCOVERED.format(frequency=frequency))
    conditions = dict(_conditions(sweeps.first, sweeps.last, sweeps.total, [], start, until, boundary,
                                  ended_at=sweeps.max_ended_at))
    del conditions['runs']
    middle, limit = break_limit(record_cycles(sweeps.rows), rule)
    episodes = _Episodes(limit)
    episodes.feed(sweeps.rows)
    conditions.update(
        frequency_hz=frequency, threshold_dbm=threshold, comparison='strictly_greater',
        median_cycle_seconds=None if middle is None else middle / 1_000_000,
        break_threshold_seconds=None if limit is None else limit / 1_000_000,
        threshold_from='none' if limit is None else 'option' if max_gap_seconds is not None else 'median_cycle',
        covering_sweeps=sweeps.covering, settings_variants=len(sweeps.settings), breaks=episodes.breaks,
    )
    # The part of the record the episodes take: a share of the time the stream has recorded.
    duration = conditions['duration_seconds']
    result = dict(episodes.result(), share=episodes.total / 1_000_000 / duration if duration else 0.0)
    levels = None
    if episodes.levels:
        levels = {'exceeding_sweeps': len(episodes.levels), 'min': min(episodes.levels),
                  'median': _safe_float_median(tuple(episodes.levels)), 'max': episodes.peak[0],
                  'max_sweep_id': episodes.peak[1]}
    return {
        'method': METHOD,
        'source': {
            'session_id': conditions['session_id'], 'stream_id': conditions['stream_id'],
            'from': conditions['from'], 'until': conditions['until'], 'boundary': boundary,
            'sweeps': sweeps.total, 'frequency_hz': frequency, 'record_sha256': sweeps.record.hexdigest(),
        },
        'conditions': conditions,
        'levels': levels,
        'episodes': result,
        'schedule': _schedule(episodes.starts),
        'not_established': _limits(conditions, levels),
    }


def _limits(conditions: dict, levels) -> list:
    """What no dossier of a candidate establishes, whatever it lists."""
    limits = [{'code': 'selection', 'text': SELECTION_TEXT},
              *level_limits('с одним порогом')]
    if levels:
        limits.extend(({'code': 'identification', 'text': IDENTIFICATION_TEXT},
                       {'code': 'duration', 'text': EPISODE_DURATION_TEXT}, {'code': 'width', 'text': WIDTH_TEXT}))
    if conditions['breaks']:
        limits.append({'code': 'breaks', 'text': BREAKS_TEXT.format(
            length=decimal_text(conditions['break_threshold_seconds']))})
    if conditions['sweeps'] > 1:
        limits.append({'code': 'rule', 'text': OPTION_TEXT if conditions['threshold_from'] == 'option' else RULE_TEXT})
    before, after = conditions['before_seconds'], conditions['after_seconds']
    if (before is not None and before > 0) or (after is not None and after > 0):
        limits.append({'code': 'period_edges', 'text': EDGES_TEXT.format(edges=_edges(before, after))})
    if conditions['settings_variants'] > 1:
        limits.append({'code': 'different_settings',
                       'text': SETTINGS_TEXT.format(variants=plural(conditions['settings_variants'], *VARIANTS))})
    return limits


def _conditions_text(conditions: dict) -> str:
    return (
        f"Условия. Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. "
        f"{_period_text(conditions)} Свипы записаны с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{decimal_text(conditions['duration_seconds'])} с: {plural(conditions['sweeps'], *SWEEPS)}; учтены свипы, "
        f"поступившие в архив с порядковым номером не больше {conditions['boundary']}. Кандидат — частота "
        f"{frequency_text(conditions['frequency_hz'])}; порог {decimal_text(conditions['threshold_dbm'])} dBm, "
        'регистрируется уровень строго выше него.'
    )


def _coverage_text(conditions: dict) -> str:
    total, covering = conditions['sweeps'], conditions['covering_sweeps']
    rest = total - covering
    head = (f"Наблюдение частоты. Отсчёт {frequency_text(conditions['frequency_hz'])} есть в сетке {covering} из "
            f"{plural(total, *LACKING)} периода")
    tail = '' if not rest else f"; в остальных {rest} частота не измерялась: их сетка не содержит этого отсчёта"
    cycle = conditions['median_cycle_seconds']
    return head + tail + ('.' if cycle is None else f". Медианный цикл записи {decimal_text(cycle)} с.")


def _rule_text(conditions: dict) -> str:
    length = conditions['break_threshold_seconds']
    if length is None or conditions['sweeps'] < 2:
        return 'В периоде один свип: промежутков между свипами нет, разрывы записи не оцениваются.'
    if conditions['threshold_from'] == 'option':
        return f"Разрыв записи — промежуток между свипами длиннее {decimal_text(length)} с (ключ --max-gap)."
    return (f"Разрыв записи — промежуток между свипами длиннее {decimal_text(length)} с ({BREAK_FACTOR} медианных "
            'цикла записи).')


def _registered_text(dossier: dict) -> str:
    conditions, levels, episodes = dossier['conditions'], dossier['levels'], dossier['episodes']
    covering = conditions['covering_sweeps']
    head = 'По порогу. '
    if levels is None:
        return head + (f"Уровень на частоте строго выше порога не зарегистрирован: все {plural(covering, *SAMPLES)} "
                       'не выше порога. Это не означает отсутствия устройств.')
    return (
        head + f"Уровень на частоте строго выше порога в {plural(levels['exceeding_sweeps'], *IN_SAMPLES)} из "
        f"{plural(covering, *LACKING)}: {plural(episodes['count'], *EPISODES)}, вместе "
        f"{decimal_text(episodes['total_seconds'])} с из {decimal_text(conditions['duration_seconds'])} с записи "
        f"({percent_text(episodes['share'])}). Уровень в этих свипах: наименьший {decimal_text(levels['min'])} dBm, "
        f"медианный {decimal_text(levels['median'])} dBm, наибольший {decimal_text(levels['max'])} dBm "
        f"(свип {shown(levels['max_sweep_id'])})."
    )


def _episode_text(entry: dict) -> str:
    sweeps = entry['sweeps']
    which = (f"{plural(sweeps, *SWEEPS)}, от свипа {shown(entry['first_sweep_id'])} до {shown(entry['last_sweep_id'])}"
             if sweeps > 1 else f"1 свип {shown(entry['first_sweep_id'])}")
    low, high = entry['min_level'], entry['max_level']
    level = (f"уровень {decimal_text(low)} dBm" if low == high else
             f"уровень от {decimal_text(low)} до {decimal_text(high)} dBm, наибольший в свипе "
             f"{shown(entry['peak_sweep_id'])}")
    width = entry['width']
    span = frequency_text(width['min_hz']) if width['bins'] == 1 else (
        f"от {frequency_text(width['min_hz'])} до {frequency_text(width['max_hz'])}")
    wide = (f"ширина {plural(width['bins'], *BINS)} подряд ({span}), свип {shown(width['sweep_id'])}"
            + (', у края сетки' if width['reaches_edge'] else ''))
    return (f"с {entry['from']} по {entry['until']} ({decimal_text(entry['seconds'])} с): {which}; {level}; {wide}.")


def _episodes_text(dossier: dict) -> list:
    episodes = dossier['episodes']
    count = episodes['count']
    if not count:
        return ['Эпизодов нет: свипов с превышением порога в периоде не записано.']
    listed = episodes['list']
    head = (f"Эпизоды ({plural(count, *EPISODES)}), длиннее первыми."
            if count == len(listed) else f"Эпизоды ({count}; показаны {len(listed)} длиннейших, остальные учтены числами).")
    if episodes['single_sweep']:
        head += f" {plural(episodes['single_sweep'], *EPISODES)} — из одного свипа."
    hidden = len(listed) - MAX_SHOWN_EPISODES
    return [head, *('- ' + _episode_text(entry) for entry in listed[:MAX_SHOWN_EPISODES]),
            *((f"Ещё {plural(hidden, *EPISODES)} не показаны; их данные — в артефакте карточки (--json).",)
              if hidden > 0 else ())]


def _schedule_text(dossier: dict) -> str:
    schedule = dossier['schedule']
    if schedule is None:
        return 'Повторение. Эпизод один: интервалов между началами эпизодов нет.'
    return (
        f"Повторение. Интервалы между началами эпизодов ({plural(schedule['intervals'], *INTERVALS)}): наименьший "
        f"{decimal_text(schedule['min_seconds'])} с, медианный {decimal_text(schedule['median_seconds'])} с, "
        f"наибольший {decimal_text(schedule['max_seconds'])} с; отличаются от медианы больше чем на "
        f"{schedule['tolerance_percent']} % — {schedule['irregular']} из {schedule['intervals']}."
    )


def render_dossier(dossier: dict) -> str:
    """Return the dossier as Russian text for a report.

    Every number of the text is in the dossier. The longest ``MAX_KEPT_EPISODES``
    episodes are in the dossier and ``MAX_SHOWN_EPISODES`` of them are
    described; the rest is counted, and what the dossier does not establish is
    the last part.
    """
    conditions = dossier['conditions']
    return '\n'.join([
        'Карточка кандидата по архиву сеанса',
        '',
        'Описывает одну частоту сетки за период: в скольких свипах её уровень был выше порога, как эти свипы '
        'складываются в эпизоды и как эпизоды повторяются. Это не опознание источника.',
        '',
        _conditions_text(conditions),
        '',
        _coverage_text(conditions),
        _rule_text(conditions),
        '',
        _registered_text(dossier),
        *_episodes_text(dossier),
        '',
        _schedule_text(dossier),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in dossier['not_established']),
        '',
    ])
