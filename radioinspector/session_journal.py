"""The journal of a session and the continuity of the record of one stream; never a verdict on the ether.

A conclusion says what was registered. The journal says what the session did
and where the record of its stream has breaks. The events of the session —
created, started, stopped, the state of a device — are listed with their
time, and every other event type is counted. A break is an interval between
two sweeps longer than a rule on the record itself, three median cycles, or
longer than a value a person gives; the events inside every break are named,
so that a deliberate stop reads apart from a gap the journal says nothing
about. What was on the air during a break is not for the journal to say.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import timedelta
from decimal import Decimal
import hashlib
import math
from statistics import median

from .archive_reader import LIFECYCLE, SWEEP_EVENT, _UtcClock
from .contracts import format_time, parse_time
from .period_conclusion import _conditions, _period_text, period_bounds
from .report_text import EVENTS, SWEEPS, decimal_text, percent_text, plain_text, plural, shown

METHOD = 'archive_session_journal'
MICROSECOND = timedelta(microseconds=1)
BREAK_FACTOR = 3
MAX_LARGEST_BREAKS = 5
MAX_SHOWN_EVENTS = 200
MAX_SHOWN_IN_BREAK = 5
MAX_GAP_MICROSECONDS = 3_153_600_000_000_000
BREAKS = ('разрыв', 'разрыва', 'разрывов')
STATES = {'disconnected': 'отключён', 'connecting': 'подключается', 'ready': 'готов', 'running': 'работает',
          'degraded': 'работает с ухудшением', 'error': 'ошибка'}
NAMES = {'session.created': 'сеанс создан', 'session.started': 'сеанс запущен',
         'session.stopped': 'сеанс остановлен'}
SELECTION_TEXT = 'Журнал относится к событиям и свипам, записанным в архив к моменту чтения.'
ETHER_TEXT = ('Журнал описывает запись, а не эфир: что происходило в эфире во время разрыва, по нему '
              'не определяется.')
CAUSE_TEXT = ('Разрыв — не обязательно потеря данных: поток могли остановить или перестроить; журнал '
              'показывает только то, что служба сеанса записала в архив.')
RULE_TEXT = ('Порог разрыва посчитан по медианному циклу записи, а не по модели прибора: пропуски не длиннее '
             'порога разрывом не считаются.')
OPTION_TEXT = 'Порог разрыва задан ключом --max-gap: пропуски не длиннее порога разрывом не считаются.'
COUNTS_TEXT = ('События отобраны по времени события, свипы — по времени начала, поэтому число событий '
               'sweep.received с числом свипов периода может не совпадать.')


def gap_microseconds(max_gap_seconds) -> int:
    """The length a break must exceed, in whole microseconds; ``None`` where the record sets the rule."""
    if max_gap_seconds is None:
        return None
    if isinstance(max_gap_seconds, bool) or not isinstance(max_gap_seconds, (int, float)):
        raise ValueError('Порог разрыва задаётся одним числом в секундах')
    try:
        valid = math.isfinite(max_gap_seconds) and max_gap_seconds > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError('Порог разрыва должен быть числом больше нуля')
    # The decimal the person gave, not the binary expansion: 2.675 s is 2 675 000 microseconds.
    value = int(Decimal(str(max_gap_seconds)) * 1_000_000)
    if value < 1:
        raise ValueError('Порог разрыва должен быть не меньше одной микросекунды')
    return value


def validate_journal_request(payload) -> tuple[str | None, str | None, str | None, float | None]:
    """Validate a read-only session journal HTTP/RPC request."""
    if not isinstance(payload, dict):
        raise ValueError('Некорректный запрос журнала сеанса')
    allowed = {'stream_id', 'from', 'until', 'max_gap_seconds'}
    if not set(payload) <= allowed:
        raise ValueError('Запрос журнала сеанса принимает необязательные stream_id, from, until и max_gap_seconds')
    stream_id = payload.get('stream_id')
    if stream_id is not None and (not isinstance(stream_id, str) or not stream_id.strip() or len(stream_id) > 128):
        raise ValueError('stream_id должен быть непустой строкой не длиннее 128 символов или null')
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
    return stream_id, norm_from, norm_until, norm_gap


class _Record:
    """The sweeps of the period as far as the continuity needs them, in the order of the record."""

    def __init__(self) -> None:
        self.clock = _UtcClock()
        self.first = None
        self.last = None
        self.max_ended_us = 0
        self.max_ended_at = ''
        self.total = 0
        self.record = hashlib.sha256()
        self.moments: list = []

    def add(self, item: dict) -> None:
        interval = item['interval']
        started_us, started_str = self.clock.parse(interval['started_at'])
        ended_us, ended_str = self.clock.parse(interval['ended_at'])
        identifier = item['id']
        key = (started_us, identifier.encode('utf-8'))
        if self.moments:
            previous = self.moments[-1]
            if key <= (previous[0], previous[2].encode('utf-8')):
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
        self.moments.append((started_us, ended_us, identifier, started_str, ended_str))
        self.record.update(item['sha256'])
        self.last = item
        self.total += 1


def event_text(event: dict) -> str:
    """An event of the session as one phrase: what happened, with the stream it belongs to."""
    if event['event_type'] == 'device.state':
        state = STATES.get(event['state']) or shown(event['state'])
        return f"поток {shown(event['stream_id'])}: состояние прибора — {state}"
    return NAMES.get(event['event_type'], plain_text(event['event_type']))


def _with_events(largest: list, events: list) -> list:
    """The kept breaks in the order of the list, each with the events that happened inside it."""
    clock = _UtcClock()
    placed = sorted(((clock.parse(event['occurred_at'])[0], event['sequence'], event) for event in events),
                    key=lambda row: row[:2])
    moments = [row[0] for row in placed]
    result = []
    for entry in largest:
        _, _, _, earlier, later = entry
        # Both ends of the break count as inside it: an event at the very end of the sweep before speaks of it.
        low, high = bisect_left(moments, earlier[1]), bisect_right(moments, later[0])
        result.append({
            'after_sweep_id': earlier[2], 'before_sweep_id': later[2], 'from': earlier[4],
            'until': later[3], 'seconds': entry[0] / 1_000_000,
            'events': [row[2] for row in placed[low:high]],
        })
    return result


def record_cycles(moments: list) -> list:
    """Cycles of the record in whole microseconds: from the start of one sweep to the start of the next.

    Every element of ``moments`` starts with the start of its sweep, as the
    rows of the journal and of the dossier of a candidate do.
    """
    if not moments:
        return []
    if type(moments[0][0]) is int:
        return [later[0] - earlier[0] for earlier, later in zip(moments, moments[1:])]
    return [(later[0] - earlier[0]) // MICROSECOND for earlier, later in zip(moments, moments[1:])]


def break_limit(cycles: list, option) -> tuple:
    """The median cycle and the length a break must exceed, in whole microseconds.

    ``option`` is the length a person gave by the key; without it three median
    cycles of the record are the rule. A record of one sweep has no cycle and
    no rule. The dossier of a candidate divides episodes by the same rule.
    """
    middle = median(cycles) if cycles else None
    return middle, option if option is not None else None if middle is None else BREAK_FACTOR * middle


def _continuity(record: _Record, events: list, threshold) -> tuple:
    """The breaks of the record with the median cycle and the rule that found them.

    The count and the time are over every break; the longest five are kept
    with the events inside them.
    """
    count, total, largest = 0, 0, []
    middle, threshold = break_limit(record_cycles(record.moments), threshold)
    for position, (earlier, later) in enumerate(zip(record.moments, record.moments[1:])):
        idle = later[0] - earlier[1]
        if threshold is None or idle <= threshold:
            continue
        count += 1
        total += idle
        key = (idle, -position)
        # The longest first; among equals the earlier one. The last of the five is the first to go.
        if len(largest) < MAX_LARGEST_BREAKS or key > largest[-1][:2]:
            largest.append((idle, -position, position, earlier, later))
            largest.sort(key=lambda row: (row[0], row[1]), reverse=True)
            del largest[MAX_LARGEST_BREAKS:]
    return {'count': count, 'total_seconds': total / 1_000_000, 'largest': _with_events(largest, events)}, middle, threshold


def build_journal(items, journal: dict, *, max_gap_seconds=None, start=None, until=None, boundary=None,
                  sweeps_boundary=None) -> dict:
    """Consume the sweeps and the events of one period; return the journal over them.

    ``items`` are the sweeps of a stream as ``archive_reader.period`` yields
    them, ``journal`` what ``archive_reader.events`` returned for the same
    period. ``max_gap_seconds`` is the length an interval between two sweeps
    has to exceed to be a break; without it three median cycles of the record
    are the rule. ``boundary`` and ``sweeps_boundary`` are the last sequence of
    an event and the last ordinal of arrival of a sweep that were seen: they
    come into the result as the source of the journal. The result shares no
    mutable object with the sweeps.
    """
    threshold = gap_microseconds(max_gap_seconds)
    record = _Record()
    for item in items:
        record.add(item)
    if record.first is None:
        raise ValueError('За период нет свипов: журнал не строится')
    if type(boundary) is not int or boundary < 0 or type(sweeps_boundary) is not int or sweeps_boundary < 0:
        raise ValueError('Граница поступления должна быть целым неотрицательным числом')
    conditions = dict(_conditions(record.first, record.last, record.total, [], start, until, boundary,
                                  ended_at=record.max_ended_at),
                      sweeps_boundary=sweeps_boundary)
    del conditions['runs']
    breaks, middle, limit = _continuity(record, journal['events'], threshold)
    conditions.update(
        median_cycle_seconds=None if middle is None else middle / 1_000_000,
        break_threshold_seconds=None if limit is None else limit / 1_000_000,
        threshold_from='none' if limit is None else 'option' if max_gap_seconds is not None else 'median_cycle',
        events=journal['total'], listed_events=len(journal['events']),
    )
    duration = conditions['duration_seconds']
    # The part of the record the breaks take: a share of the time the stream has recorded.
    breaks['share'] = breaks['total_seconds'] / duration if duration else 0.0
    return {
        'method': METHOD,
        'source': {
            'session_id': conditions['session_id'], 'stream_id': conditions['stream_id'],
            'from': conditions['from'], 'until': conditions['until'], 'boundary': boundary,
            'sweeps_boundary': sweeps_boundary, 'sweeps': record.total, 'events': journal['total'],
            'record_sha256': record.record.hexdigest(), 'journal_sha256': journal['sha256'],
        },
        'conditions': conditions,
        'events': journal['events'],
        'counts': journal['counts'],
        'breaks': breaks,
        'not_established': _limits(record, conditions, breaks, journal['counts']),
    }


def _limits(record: _Record, conditions: dict, breaks: dict, counts: dict) -> list:
    """What no journal establishes, whatever it lists."""
    limits = [{'code': 'selection', 'text': SELECTION_TEXT}, {'code': 'ether', 'text': ETHER_TEXT}]
    if breaks['count']:
        limits.append({'code': 'cause', 'text': CAUSE_TEXT})
    if len(record.moments) > 1:
        limits.append({'code': 'rule', 'text': OPTION_TEXT if conditions['threshold_from'] == 'option' else RULE_TEXT})
    if counts.get(SWEEP_EVENT, 0) != record.total:
        limits.append({'code': 'counts', 'text': COUNTS_TEXT})
    return limits


def _rule_text(conditions: dict) -> str:
    threshold = conditions['break_threshold_seconds']
    if threshold is None or conditions['sweeps'] < 2:
        return 'В периоде один свип: промежутков между свипами нет, разрывы не оцениваются.'
    length = decimal_text(threshold)
    if conditions['threshold_from'] == 'option':
        return f'Разрыв — промежуток между свипами длиннее {length} с (ключ --max-gap).'
    return (f"Медианный цикл записи {decimal_text(conditions['median_cycle_seconds'])} с; разрыв — промежуток "
            f'между свипами длиннее {length} с ({BREAK_FACTOR} медианных цикла).')


def _conditions_text(conditions: dict) -> str:
    return (
        f"Условия. Сеанс {shown(conditions['session_id'])}, поток {shown(conditions['stream_id'])}. "
        f"{_period_text(conditions)} Запись потока: с {conditions['started_at']} по {conditions['ended_at']}, "
        f"{decimal_text(conditions['duration_seconds'])} с: {plural(conditions['sweeps'], *SWEEPS)}. "
        f"{_rule_text(conditions)} Учитываются события сеанса с порядковым номером не больше "
        f"{conditions['boundary']} и свипы, поступившие в архив с порядковым номером не больше "
        f"{conditions['sweeps_boundary']}."
    )


def _events_text(journal: dict) -> list:
    events = journal['events']
    lines = [f'События сеанса за период ({plural(len(events), *EVENTS)}):' if events else
             'Событий сеанса за период нет.',
             *(f"- {event['occurred_at']} (№{event['sequence']}): {event_text(event)}."
               for event in events[:MAX_SHOWN_EVENTS])]
    hidden = len(events) - MAX_SHOWN_EVENTS
    if hidden > 0:
        lines.append(f"Ещё {plural(hidden, *EVENTS)} не показаны; их данные — в артефакте журнала (--json).")
    others = ', '.join(f"{plain_text(kind)} — {count}" for kind, count in journal['counts'].items()
                       if kind not in LIFECYCLE)
    if others:
        lines.append(f'События других типов за период: {others}. Они не перечисляются: событие {SWEEP_EVENT} — '
                     'это сам свип, остальные типы журнал только считает.')
    return lines


def _break_text(break_: dict) -> str:
    events = break_['events']
    inside = ('событий сеанса за это время в журнале нет' if not events else 'события сеанса за это время: '
              + '; '.join(f"№{event['sequence']} — {event_text(event)}" for event in events[:MAX_SHOWN_IN_BREAK])
              + (f"; и ещё {plural(len(events) - MAX_SHOWN_IN_BREAK, *EVENTS)}" if len(events) > MAX_SHOWN_IN_BREAK
                 else ''))
    return (f"с {break_['from']} по {break_['until']} ({decimal_text(break_['seconds'])} с) между свипами "
            f"{shown(break_['after_sweep_id'])} и {shown(break_['before_sweep_id'])}; {inside}.")


def _continuity_text(journal: dict) -> list:
    breaks, threshold = journal['breaks'], journal['conditions']['break_threshold_seconds']
    if threshold is None or journal['conditions']['sweeps'] < 2:
        return ['Непрерывность записи. В периоде один свип: промежутков между свипами нет.']
    length = decimal_text(threshold)
    count = breaks['count']
    if not count:
        return [f'Непрерывность записи. Разрывов нет: каждый следующий свип начался не позднее чем через {length} с '
                'после конца предыдущего.']
    one = count == 1
    head = (f"Непрерывность записи. {'Разрыв' if one else 'Разрывов'} длиннее {length} с: {count}; "
            f"на {'него' if one else 'них'} приходится {decimal_text(breaks['total_seconds'])} с из "
            f"{decimal_text(journal['conditions']['duration_seconds'])} с записи ({percent_text(breaks['share'])}).")
    if count > len(breaks['largest']):
        head += f" Наибольшие ({len(breaks['largest'])}):"
    return [head, *('- ' + _break_text(entry) for entry in breaks['largest'])]


def render_journal(journal: dict) -> str:
    """Return the journal as Russian text for a report.

    Every number of the text is in the journal. At most ``MAX_SHOWN_EVENTS``
    events and the longest ``MAX_LARGEST_BREAKS`` breaks are described; the
    rest is counted, and what the journal does not establish is the last part.
    """
    return '\n'.join([
        'Журнал сеанса по архиву',
        '',
        'Описывает события сеанса и непрерывность записи потока по архиву сеанса. Это не заключение о том, '
        'что было в эфире.',
        '',
        _conditions_text(journal['conditions']),
        '',
        *_events_text(journal),
        '',
        *_continuity_text(journal),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in journal['not_established']),
        '',
    ])
