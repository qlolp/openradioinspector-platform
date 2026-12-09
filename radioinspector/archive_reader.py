"""Read-only access to the sweeps a stream of a session archive recorded in a period.

The archive is opened the way a reader may, ``mode=ro`` and ``query_only``, in
one read transaction: a running session keeps recording, and the schema of the
archive is not migrated here. A sweep belongs to the period by its start time
and takes its place by start time and ID, as the core orders a window; the
order of arrival is not the order of the record. Every selected row is checked
the way the core checks a source of a window before it is yielded, and nothing
of the archive is changed.

The journal of the session is read the same way: an event belongs to a period
by the moment it happened, every event type is counted, and the events of the
life of the session are read. The arrival of a sweep is counted and never read:
its payload is the sweep itself, and the sweeps are read by ``period``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from typing import Iterator, Optional

from .contracts import format_time, parse_time
from .period_conclusion import period_bounds
from .report_text import plural, shown
from .sweep_comparison import MAX_COMPARISON_POINTS
from .sweep_context import MAX_FREQUENCY_HZ

MAX_PERIOD_SWEEPS = 500_000
MAX_PERIOD_EVENTS = 1_000_000
MAX_JOURNAL_EVENTS = 20_000
CHUNK = 500
SWEEP_EVENT = 'sweep.received'
LIFECYCLE = ('session.created', 'session.started', 'session.stopped', 'device.state')
LIFECYCLE_SET = frozenset(LIFECYCLE)
ROW = ('id', 'session_id', 'stream_id', 'started_at', 'ended_at', 'frequencies_json', 'levels_json', 'level_unit',
       'settings_json')
CORE_TABLES = frozenset({'sessions', 'sweeps'})
NOT_ARCHIVE = 'Файл не является архивом сеансов OpenRadioInspector'
NO_ORDER = ('В архиве нет порядка поступления свипов: откройте архив программой текущей версии один раз, '
            'чтобы схема обновилась, и повторите')
NO_JOURNAL = ('В архиве нет журнала событий сеанса: откройте архив программой текущей версии один раз, '
              'чтобы схема обновилась, и повторите')
UNSCHEDULED = 'Архив не согласован: есть свипы сеанса без порядкового номера поступления; заключение не строится'
DAMAGED_SWEEP = 'Свип {sweep} в архиве некорректен: нужны время, частоты и конечные уровни dBm одной длины'
DAMAGED_EVENT = ('Событие №{sequence} в архиве некорректно: нужно время, а событию состояния прибора — '
                 'поток и состояние')
EVENTS_CAP = 'За период записано {count} событий, это больше {most}; сузьте период ключами --from и --until'
JOURNAL_CAP = ('За период записано {count} событий сеанса, это больше {most}; сузьте период ключами '
               '--from и --until')
SEVERAL_STREAMS = 'В сеансе за период {streams} записи; перечислите их ключом --list и укажите один ключом --stream'

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)


def _to_micros(moment: datetime) -> int:
    return (moment - _EPOCH) // _MICROSECOND


class _UtcClock:
    """Bit-exact fast path for canonical ISO-8601 UTC timestamps, falling back to parse_time/format_time."""

    __slots__ = ('_day_prefix', '_day_us')

    def __init__(self) -> None:
        self._day_prefix = ''
        self._day_us = 0

    def parse(self, text) -> tuple[int, str]:
        if type(text) is str:
            length = len(text)
            if (length == 20 or length == 27) and text[-1] == 'Z':
                prefix = text[:11]
                if prefix != self._day_prefix:
                    if (text[4] == '-' and text[7] == '-' and text[10] == 'T'
                            and text[:4].isascii() and text[:4].isdigit()
                            and text[5:7].isascii() and text[5:7].isdigit()
                            and text[8:10].isascii() and text[8:10].isdigit()):
                        year = int(text[:4])
                        if 1000 <= year <= 9999:
                            try:
                                day = datetime(year, int(text[5:7]), int(text[8:10]), tzinfo=timezone.utc)
                            except ValueError:
                                pass
                            else:
                                self._day_prefix = prefix
                                self._day_us = (day - _EPOCH) // _MICROSECOND
                if prefix == self._day_prefix and text[13] == ':' and text[16] == ':':
                    h_s, m_s, s_s = text[11:13], text[14:16], text[17:19]
                    if (h_s.isascii() and h_s.isdigit() and m_s.isascii() and m_s.isdigit()
                            and s_s.isascii() and s_s.isdigit()):
                        hh, mm, ss = int(h_s), int(m_s), int(s_s)
                        if hh < 24 and mm < 60 and ss < 60:
                            if length == 20:
                                return self._day_us + (hh * 3600 + mm * 60 + ss) * 1_000_000, text
                            if text[19] == '.':
                                u_s = text[20:26]
                                if u_s.isascii() and u_s.isdigit():
                                    us = int(u_s)
                                    canonical = text if us else text[:19] + 'Z'
                                    return self._day_us + (hh * 3600 + mm * 60 + ss) * 1_000_000 + us, canonical
        dt = parse_time(text)
        return (dt - _EPOCH) // _MICROSECOND, format_time(dt)


def _shown(value) -> str:
    return shown(value) if isinstance(value, str) else 'с идентификатором не строкой'


def _with_spaces(number: int) -> str:
    return f'{number:,}'.replace(',', ' ')


def _moment(text, sweep_id):
    try:
        return parse_time(text)
    except ValueError as exc:
        raise ValueError(DAMAGED_SWEEP.format(sweep=_shown(sweep_id))) from exc


def _encode_field(text: str) -> bytes:
    encoded = text.encode('utf-8')
    return f'{len(encoded)}:'.encode('ascii') + encoded


def _tuple_digest(values: tuple[str, ...]) -> bytes:
    return hashlib.sha256(b''.join(_encode_field(text) for text in values)).digest()


def row_digest(row) -> bytes:
    """SHA-256 of the nine fields of a sweep row: each as the length of its UTF-8 text, a colon and the text.

    The digest is over the stored text, so two archives that hold one record
    give one digest whatever the encoding of their database.
    """
    if type(row) is tuple:
        return _tuple_digest(row)
    return _tuple_digest(tuple(row[name] for name in ROW))


def _validate_grid(raw_grid: str) -> tuple[int, ...] | None:
    grid = json.loads(raw_grid)
    if (type(grid) is list and 0 < len(grid) <= MAX_COMPARISON_POINTS
            and all(type(hz) is int and 0 <= hz <= MAX_FREQUENCY_HZ for hz in grid)
            and all(earlier <= later for earlier, later in zip(grid, grid[1:]))):
        return tuple(grid)
    return None


_DBM_DIGEST_FIELD = b'3:dBm'


def _decode_tuple_row(
    fields: tuple,
    clock: _UtcClock,
    grid_cache: list,
    preparsed_start: tuple[int, str] | None = None,
) -> dict:
    # grid_cache = [freq_json, grid_tuple, freq_digest_bytes, session_id, session_bytes, stream_id, stream_bytes]
    (sweep_id, session_id, stream_id, started_raw, ended_raw,
     freq_json, levels_json, level_unit, settings_json) = fields
    try:
        if not (type(sweep_id) is str and sweep_id.strip()
                and type(session_id) is str and type(stream_id) is str
                and type(started_raw) is str and type(ended_raw) is str
                and type(freq_json) is str and type(levels_json) is str
                and level_unit == 'dBm' and type(settings_json) is str):
            raise ValueError
        started_us, started_str = preparsed_start if preparsed_start is not None else clock.parse(started_raw)
        ended_us, ended_str = clock.parse(ended_raw)
        if ended_us < started_us:
            raise ValueError
        if freq_json == grid_cache[0]:
            grid_tuple = grid_cache[1]
            freq_bytes = grid_cache[2]
        else:
            grid_tuple = _validate_grid(freq_json)
            if grid_tuple is None:
                raise ValueError
            freq_bytes = _encode_field(freq_json)
            grid_cache[0] = freq_json
            grid_cache[1] = grid_tuple
            grid_cache[2] = freq_bytes
        levels = json.loads(levels_json)
        if type(levels) is not list or len(levels) != len(grid_tuple):
            raise ValueError
        pure_numbers = ('"' not in levels_json and 't' not in levels_json and 'f' not in levels_json
                        and 'n' not in levels_json and '{' not in levels_json and '[' not in levels_json[1:])
        if not ((pure_numbers or set(map(type, levels)) <= {int, float}) and math.isfinite(math.fsum(levels))):
            raise ValueError
        settings = json.loads(settings_json)
        if type(settings) is not dict:
            raise ValueError
        if session_id == grid_cache[3]:
            sess_bytes = grid_cache[4]
        else:
            sess_bytes = _encode_field(session_id)
            grid_cache[3] = session_id
            grid_cache[4] = sess_bytes
        if stream_id == grid_cache[5]:
            strm_bytes = grid_cache[6]
        else:
            strm_bytes = _encode_field(stream_id)
            grid_cache[5] = stream_id
            grid_cache[6] = strm_bytes
        digest = hashlib.sha256(b''.join((
            _encode_field(sweep_id), sess_bytes, strm_bytes,
            _encode_field(started_raw), _encode_field(ended_raw),
            freq_bytes, _encode_field(levels_json), _DBM_DIGEST_FIELD, _encode_field(settings_json),
        ))).digest()
    except (TypeError, ValueError, OverflowError, UnicodeEncodeError):
        raise ValueError(DAMAGED_SWEEP.format(sweep=_shown(sweep_id))) from None
    return {
        'id': sweep_id, 'session_id': session_id, 'stream_id': stream_id,
        'interval': {'started_at': started_str, 'ended_at': ended_str},
        'frequencies_hz': list(grid_tuple), 'levels': levels, 'level_unit': 'dBm', 'settings': settings,
        'sha256': digest,
    }


def item(row) -> dict:
    """The stored row as the conclusion consumes it, or a refusal that names the sweep.

    Checked as the core checks a source of a window: an exact ID, a sound
    interval, a grid of safe whole hertz in order and finite levels of dBm, as
    many as there are frequencies. The times come back in UTC.
    """
    fields = row if type(row) is tuple else tuple(row[name] for name in ROW)
    return _decode_tuple_row(fields, _UtcClock(), [None, (), b'', None, b'', None, b''])


def _in_period(start, until) -> str:
    """``за период`` with the bounds that are given: both, the start alone or the end alone."""
    if start is not None and until is not None:
        return f' за период с {start} по {until}'
    return f' за период с {start}' if start is not None else f' за период до {until}' if until is not None else ''


def _journal_event(sequence, kind: str, happened_str: str, payload) -> dict:
    """An event of the life of the session as the journal keeps it, or a refusal that names the event."""
    try:
        if type(payload) is not str:
            raise ValueError
        body = json.loads(payload)
        if kind == 'device.state':
            valid = (type(body) is dict and isinstance(body.get('stream_id'), str) and body['stream_id'].strip()
                     and isinstance(body.get('state'), str) and body['state'].strip())
            if valid:
                body['stream_id'].encode('utf-8')
                body['state'].encode('utf-8')
        else:
            valid = type(body) is dict and type(body.get('session')) is dict
    except (TypeError, ValueError, UnicodeEncodeError):
        valid = False
    if not valid:
        raise ValueError(DAMAGED_EVENT.format(sequence=sequence))
    event = {'sequence': sequence, 'event_type': kind, 'occurred_at': happened_str}
    if kind == 'device.state':
        event.update(stream_id=body['stream_id'], state=body['state'])
    return event


class ArchiveReader:
    """One read-only connection to a session archive, open inside the ``with`` block."""

    def __init__(self, path) -> None:
        self.path = Path(path).expanduser()
        self._connection: Optional[sqlite3.Connection] = None
        self._tables = frozenset()
        self._borrowed = False

    @classmethod
    def borrow_connection(cls, connection: sqlite3.Connection) -> ArchiveReader:
        """Read through an already locked SQLite connection (such as `:memory:`) without closing it."""
        reader = cls.__new__(cls)
        reader.path = Path(':memory:')
        reader._borrowed = True
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не открывается для чтения: {exc}') from exc
        if not CORE_TABLES <= tables:
            raise ValueError(NOT_ARCHIVE)
        if 'sweep_ingestion' not in tables:
            raise ValueError(NO_ORDER)
        reader._tables = frozenset(tables)
        reader._connection = connection
        return reader

    def __enter__(self) -> ArchiveReader:
        if self._borrowed:
            return self
        connection = None
        try:
            connection = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5,
                                         isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA trusted_schema=OFF')
            connection.execute('PRAGMA query_only=ON')
            connection.execute('BEGIN')
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error as exc:
            if connection is not None:
                connection.close()
            raise ValueError(f'Архив не открывается для чтения: {exc}') from exc
        self._tables = tables
        if not CORE_TABLES <= tables:
            message = NOT_ARCHIVE
        elif 'sweep_ingestion' not in tables:
            message = NO_ORDER
        else:
            self._connection = connection
            return self
        connection.close()
        raise ValueError(message)

    def __exit__(self, *_exc) -> None:
        connection, self._connection = self._connection, None
        if self._borrowed:
            return
        if connection is not None:
            connection.rollback()
            connection.close()

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError('the archive is not open')
        return self._connection

    def _tuple_cursor(self) -> sqlite3.Cursor:
        cursor = self.connection.cursor()
        cursor.row_factory = None
        return cursor

    def boundary(self, session_id: str) -> int:
        """The last ordinal of arrival a sweep of the session has taken."""
        if not isinstance(session_id, str):
            return 0
        try:
            return self._tuple_cursor().execute(
                'SELECT COALESCE(MAX(sequence), 0) FROM sweep_ingestion WHERE session_id = ?', (session_id,),
            ).fetchone()[0]
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc

    def has_session(self, session_id: str) -> bool:
        if not isinstance(session_id, str):
            return False
        try:
            return self._tuple_cursor().execute(
                'SELECT 1 FROM sessions WHERE id = ?', (session_id,),
            ).fetchone() is not None
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc

    def listings(self) -> list[tuple[str, str, int]]:
        """(session, stream, sweeps) of every stream that recorded sweeps, in the order of the IDs.

        Code points order as the bytes of their UTF-8 do: the order the record is read in.
        """
        try:
            rows = self._tuple_cursor().execute(
                'SELECT s.session_id, s.stream_id, COUNT(*) FROM sweep_ingestion i JOIN sweeps s ON s.id = i.sweep_id '
                'GROUP BY s.session_id, s.stream_id').fetchall()
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc
        if any(type(row[0]) is not str or type(row[1]) is not str for row in rows):
            raise ValueError('Архив не читается: некорректные идентификаторы сеанса или потока')
        return sorted((row[0], row[1], row[2]) for row in rows)

    def _keys(
        self,
        cursor: sqlite3.Cursor,
        clock: _UtcClock,
        session_id: str,
        boundary: int,
        begin_us: Optional[int],
        end_us: Optional[int],
        stream_id: Optional[str],
    ) -> dict[str, list]:
        """Order keys of the sweeps of the session that start inside the period, by stream."""
        clause, parameters = 'i.session_id = ? AND i.sequence <= ?', [session_id, boundary]
        if stream_id is not None:
            clause += ' AND i.stream_id = ?'
            parameters.append(stream_id)
        groups: dict[str, list] = {}
        for rowid, sweep_id, owner, row_session, started in cursor.execute(
                'SELECT s.rowid, s.id, s.stream_id, s.session_id, s.started_at '
                f'FROM sweep_ingestion i JOIN sweeps s ON s.id = i.sweep_id WHERE {clause}', parameters):
            if not (type(sweep_id) is str and type(owner) is str and row_session == session_id):
                raise ValueError(DAMAGED_SWEEP.format(sweep=_shown(sweep_id)))
            try:
                moment_us, started_str = clock.parse(started)
            except ValueError as exc:
                raise ValueError(DAMAGED_SWEEP.format(sweep=_shown(sweep_id))) from exc
            if (begin_us is None or begin_us <= moment_us) and (end_us is None or moment_us < end_us):
                # Valid UTF-8 Python str code-point order matches UTF-8 byte order.
                groups.setdefault(owner, []).append((moment_us, sweep_id, rowid, started_str))
        total = sum(len(keys) for keys in groups.values())
        if total > MAX_PERIOD_SWEEPS:
            raise ValueError(f'За период записано {total} свипов, это больше {_with_spaces(MAX_PERIOD_SWEEPS)}; '
                             'разделите период ключами --from и --until или укажите один поток ключом --stream')
        for keys in groups.values():
            keys.sort()
        return groups

    def _stream(self, groups: dict, stream_id: Optional[str]):
        """The stream of the period: the one given, or the only one that recorded in the period."""
        if stream_id is not None:
            return stream_id
        streams = sorted(groups)
        if len(streams) > 1:
            raise ValueError(SEVERAL_STREAMS.format(streams=plural(len(streams), 'поток', 'потока', 'потоков')))
        return streams[0] if streams else None

    def period(self, session_id: str, *, boundary: int, stream_id: Optional[str] = None, start=None, until=None
               ) -> Iterator[dict]:
        """Yield the validated sweeps of the period in the order of the record.

        A sweep belongs to the period when it starts not earlier than ``start``
        and earlier than ``until``; an open end takes every sweep. Only sweeps
        that arrived up to ``boundary`` are seen, so a conclusion reads the same
        again in an archive that kept growing. Without ``stream_id`` the one
        stream that recorded in the period is taken; several are a refusal.
        """
        begin, end = period_bounds(start, until)
        if type(boundary) is not int or boundary < 0:
            raise ValueError('Граница поступления должна быть целым неотрицательным числом')
        if not self.has_session(session_id):
            raise ValueError(f'Сеанс {_shown(session_id)} не найден в архиве')
        if stream_id is not None and not isinstance(stream_id, str):
            raise ValueError(f'В потоке {_shown(stream_id)}{_in_period(start, until)} нет свипов')
        begin_us = None if begin is None else _to_micros(begin)
        end_us = None if end is None else _to_micros(end)
        clock = _UtcClock()
        grid_cache = [None, (), b'', None, b'', None, b'']
        columns = ', '.join(ROW)
        try:
            cursor = self._tuple_cursor()
            unscheduled = cursor.execute(
                'SELECT 1 FROM sweeps s WHERE s.session_id = ? AND NOT EXISTS '
                '(SELECT 1 FROM sweep_ingestion i WHERE i.sweep_id = s.id '
                'AND i.session_id = s.session_id AND i.stream_id = s.stream_id) LIMIT 1',
                (session_id,),
            ).fetchone()
            if unscheduled is not None:
                raise ValueError(UNSCHEDULED)
            groups = self._keys(cursor, clock, session_id, boundary, begin_us, end_us, stream_id)
            chosen = self._stream(groups, stream_id)
            keys = groups.get(chosen, [])
            if not keys:
                where = f'потоке {_shown(chosen)}' if chosen is not None else f'сеансе {_shown(session_id)}'
                raise ValueError(f'В {where}{_in_period(start, until)} нет свипов')
            full_marks = ','.join('?' * CHUNK)
            full_sql = f'SELECT rowid, {columns} FROM sweeps WHERE rowid IN ({full_marks})'
            for position in range(0, len(keys), CHUNK):
                chunk = keys[position:position + CHUNK]
                rowids = [entry[2] for entry in chunk]
                if len(rowids) == CHUNK:
                    fetched = cursor.execute(full_sql, rowids).fetchall()
                else:
                    marks = ','.join('?' * len(rowids))
                    fetched = cursor.execute(
                        f'SELECT rowid, {columns} FROM sweeps WHERE rowid IN ({marks})', rowids,
                    ).fetchall()
                found = {row[0]: row[1:] for row in fetched}
                for moment_us, _sweep_id, rowid, started_str in chunk:
                    yield _decode_tuple_row(found[rowid], clock, grid_cache, (moment_us, started_str))
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc

    def journal_boundary(self, session_id: str) -> int:
        """The last sequence an event of the session has taken."""
        self._require_journal()
        if not isinstance(session_id, str):
            return 0
        try:
            return self._tuple_cursor().execute(
                'SELECT COALESCE(MAX(sequence), 0) FROM events WHERE session_id = ?', (session_id,),
            ).fetchone()[0]
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc

    def _require_journal(self) -> None:
        if 'events' not in self._tables:
            raise ValueError(NO_JOURNAL)

    def events(self, session_id: str, *, boundary: int, start=None, until=None) -> dict:
        """Return the journal of the session for the period.

        An event belongs to the period by the moment it happened. Every event
        type of the period is counted, the events of the life of the session
        are read, and the arrival of a sweep is never read. Only events up to
        ``boundary`` are seen, as with the sweeps. ``sha256`` is the digest of
        the events of the period as they are stored, so that a journal names
        the journal it was built from.
        """
        begin, end = period_bounds(start, until)
        if type(boundary) is not int or boundary < 0:
            raise ValueError('Граница поступления должна быть целым неотрицательным числом')
        if not self.has_session(session_id):
            raise ValueError(f'Сеанс {_shown(session_id)} не найден в архиве')
        self._require_journal()
        begin_us = None if begin is None else _to_micros(begin)
        end_us = None if end is None else _to_micros(end)
        clock = _UtcClock()
        listed, counts, digest, total = [], {}, hashlib.sha256(), 0
        marks = ','.join('?' * len(LIFECYCLE))
        try:
            rows = self._tuple_cursor().execute(
                'SELECT sequence, event_type, occurred_at, CASE WHEN event_type IN (' + marks + ') '
                'THEN payload_json END FROM events WHERE session_id = ? AND sequence <= ? ORDER BY sequence',
                (*LIFECYCLE, session_id, boundary))
            for sequence, kind, moment, payload in rows:
                if not (type(sequence) is int and sequence >= 1 and type(kind) is str and kind.strip()
                        and type(moment) is str):
                    raise ValueError(DAMAGED_EVENT.format(sequence=sequence))
                try:
                    happened_us, happened_str = clock.parse(moment)
                except (TypeError, ValueError) as exc:
                    raise ValueError(DAMAGED_EVENT.format(sequence=sequence)) from exc
                if not ((begin_us is None or begin_us <= happened_us) and (end_us is None or happened_us < end_us)):
                    continue
                total += 1
                if total > MAX_PERIOD_EVENTS:
                    raise ValueError(EVENTS_CAP.format(count=total, most=_with_spaces(MAX_PERIOD_EVENTS)))
                counts[kind] = counts.get(kind, 0) + 1
                is_lifecycle = kind in LIFECYCLE_SET
                if is_lifecycle and payload is None:
                    raise ValueError(DAMAGED_EVENT.format(sequence=sequence))
                stored = f'{sequence}|{kind}|{moment}'.encode('utf-8')
                if payload is not None:
                    stored += b'|' + (payload if isinstance(payload, bytes) else str(payload).encode('utf-8'))
                digest.update(len(stored).to_bytes(8, 'big') + stored)
                if is_lifecycle:
                    if len(listed) >= MAX_JOURNAL_EVENTS:
                        raise ValueError(
                            JOURNAL_CAP.format(count=len(listed) + 1, most=_with_spaces(MAX_JOURNAL_EVENTS)))
                    listed.append(_journal_event(sequence, kind, happened_str, payload))
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc
        return {'events': listed, 'counts': dict(sorted(counts.items())), 'total': total, 'sha256': digest.hexdigest()}
