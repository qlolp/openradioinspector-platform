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


def _shown(value) -> str:
    return shown(value) if isinstance(value, str) else 'с идентификатором не строкой'


def _with_spaces(number: int) -> str:
    return f'{number:,}'.replace(',', ' ')


def _moment(text, sweep_id):
    try:
        return parse_time(text)
    except ValueError as exc:
        raise ValueError(DAMAGED_SWEEP.format(sweep=_shown(sweep_id))) from exc


def row_digest(row) -> bytes:
    """SHA-256 of the nine fields of a sweep row: each as the length of its UTF-8 text, a colon and the text.

    The digest is over the stored text, so two archives that hold one record
    give one digest whatever the encoding of their database.
    """
    digest = hashlib.sha256()
    for name in ROW:
        value = row[name].encode('utf-8')
        digest.update(f'{len(value)}:'.encode('ascii') + value)
    return digest.digest()


def item(row) -> dict:
    """The stored row as the conclusion consumes it, or a refusal that names the sweep.

    Checked as the core checks a source of a window: an exact ID, a sound
    interval, a grid of safe whole hertz in order and finite levels of dBm, as
    many as there are frequencies. The times come back in UTC.
    """
    sweep_id = row['id']
    try:
        started, ended = _moment(row['started_at'], sweep_id), _moment(row['ended_at'], sweep_id)
        grid, levels, settings = (json.loads(row[name])
                                  for name in ('frequencies_json', 'levels_json', 'settings_json'))
        valid = (
            all(type(row[name]) is str for name in ROW) and isinstance(sweep_id, str) and sweep_id.strip()
            and row['level_unit'] == 'dBm' and ended >= started
            and type(grid) is list and 0 < len(grid) <= MAX_COMPARISON_POINTS
            and all(type(hz) is int and 0 <= hz <= MAX_FREQUENCY_HZ for hz in grid)
            and all(earlier <= later for earlier, later in zip(grid, grid[1:]))
            and type(levels) is list and len(levels) == len(grid)
            and set(map(type, levels)) <= {int, float} and math.isfinite(math.fsum(levels))
            and type(settings) is dict
        )
    except (TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        raise ValueError(DAMAGED_SWEEP.format(sweep=_shown(sweep_id)))
    return {
        'id': sweep_id, 'session_id': row['session_id'], 'stream_id': row['stream_id'],
        'interval': {'started_at': format_time(started), 'ended_at': format_time(ended)},
        'frequencies_hz': grid, 'levels': levels, 'level_unit': 'dBm', 'settings': settings,
        'sha256': row_digest(row),
    }


def _in_period(start, until) -> str:
    """``за период`` with the bounds that are given: both, the start alone or the end alone."""
    if start is not None and until is not None:
        return f' за период с {start} по {until}'
    return f' за период с {start}' if start is not None else f' за период до {until}' if until is not None else ''


def _journal_event(sequence, kind: str, happened, payload) -> dict:
    """An event of the life of the session as the journal keeps it, or a refusal that names the event."""
    try:
        body = json.loads(payload)
        if kind == 'device.state':
            valid = (type(body) is dict and isinstance(body.get('stream_id'), str) and body['stream_id'].strip()
                     and isinstance(body.get('state'), str) and body['state'].strip())
        else:
            valid = type(body) is dict and type(body.get('session')) is dict
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError(DAMAGED_EVENT.format(sequence=sequence))
    event = {'sequence': sequence, 'event_type': kind, 'occurred_at': format_time(happened)}
    if kind == 'device.state':
        event.update(stream_id=body['stream_id'], state=body['state'])
    return event


class ArchiveReader:
    """One read-only connection to a session archive, open inside the ``with`` block."""

    def __init__(self, path) -> None:
        self.path = Path(path).expanduser()
        self._connection: Optional[sqlite3.Connection] = None
        self._tables = frozenset()

    def __enter__(self) -> ArchiveReader:
        connection = None
        try:
            connection = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5,
                                         isolation_level=None)
            connection.row_factory = sqlite3.Row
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
        if connection is not None:
            connection.rollback()
            connection.close()

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError('the archive is not open')
        return self._connection

    def boundary(self, session_id: str) -> int:
        """The last ordinal of arrival a sweep of the session has taken."""
        return self.connection.execute(
            'SELECT COALESCE(MAX(sequence), 0) FROM sweep_ingestion WHERE session_id = ?', (session_id,),
        ).fetchone()[0]

    def has_session(self, session_id: str) -> bool:
        return self.connection.execute('SELECT 1 FROM sessions WHERE id = ?', (session_id,)).fetchone() is not None

    def listings(self) -> list[tuple[str, str, int]]:
        """(session, stream, sweeps) of every stream that recorded sweeps, in the order of the IDs.

        Code points order as the bytes of their UTF-8 do: the order the record is read in.
        """
        rows = self.connection.execute(
            'SELECT s.session_id, s.stream_id, COUNT(*) FROM sweep_ingestion i JOIN sweeps s ON s.id = i.sweep_id '
            'GROUP BY s.session_id, s.stream_id').fetchall()
        return sorted((row[0], row[1], row[2]) for row in rows)

    def _keys(self, session_id: str, boundary: int, begin, end, stream_id: Optional[str]) -> dict[str, list]:
        """Order keys of the sweeps of the session that start inside the period, by stream."""
        clause, parameters = 'i.session_id = ? AND i.sequence <= ?', [session_id, boundary]
        if stream_id is not None:
            clause += ' AND i.stream_id = ?'
            parameters.append(stream_id)
        groups: dict[str, list] = {}
        for sweep_id, owner, started in self.connection.execute(
                'SELECT s.id, s.stream_id, s.started_at FROM sweep_ingestion i JOIN sweeps s ON s.id = i.sweep_id '
                f'WHERE {clause}', parameters):
            moment = _moment(started, sweep_id)
            if (begin is None or begin <= moment) and (end is None or moment < end):
                groups.setdefault(owner, []).append((moment, sweep_id.encode('utf-8')))
        total = sum(len(keys) for keys in groups.values())
        if total > MAX_PERIOD_SWEEPS:
            raise ValueError(f'За период записано {total} свипов, это больше {_with_spaces(MAX_PERIOD_SWEEPS)}; '
                             'разделите период ключами --from и --until или укажите один поток ключом --stream')
        for keys in groups.values():
            keys.sort()
        return groups

    def _rows(self, identifiers: list) -> list:
        marks = ','.join('?' * len(identifiers))
        return self.connection.execute(
            f"SELECT {', '.join(ROW)} FROM sweeps WHERE id IN ({marks})", identifiers).fetchall()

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
        unscheduled = self.connection.execute(
            'SELECT COUNT(*) FROM sweeps s WHERE s.session_id = ? AND NOT EXISTS '
            '(SELECT 1 FROM sweep_ingestion i WHERE i.sweep_id = s.id)', (session_id,),
        ).fetchone()[0]
        if unscheduled:
            raise ValueError(UNSCHEDULED)
        groups = self._keys(session_id, boundary, begin, end, stream_id)
        chosen = self._stream(groups, stream_id)
        keys = groups.get(chosen, [])
        if not keys:
            where = f'потоке {_shown(chosen)}' if chosen is not None else f'сеансе {_shown(session_id)}'
            raise ValueError(f'В {where}{_in_period(start, until)} нет свипов')
        try:
            for position in range(0, len(keys), CHUNK):
                chunk = keys[position:position + CHUNK]
                names = [key[1].decode('utf-8') for key in chunk]
                found = {row['id']: row for row in self._rows(names)}
                yield from (item(found[name]) for name in names)
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc

    def journal_boundary(self, session_id: str) -> int:
        """The last sequence an event of the session has taken."""
        self._require_journal()
        return self.connection.execute(
            'SELECT COALESCE(MAX(sequence), 0) FROM events WHERE session_id = ?', (session_id,)).fetchone()[0]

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
        listed, counts, digest, total = [], {}, hashlib.sha256(), 0
        marks = ','.join('?' * len(LIFECYCLE))
        try:
            rows = self.connection.execute(
                'SELECT sequence, event_type, occurred_at, CASE WHEN event_type IN (' + marks + ') '
                'THEN payload_json END FROM events WHERE session_id = ? AND sequence <= ? ORDER BY sequence',
                (*LIFECYCLE, session_id, boundary))
            for sequence, kind, moment, payload in rows:
                try:
                    happened = parse_time(moment)
                except (TypeError, ValueError) as exc:
                    raise ValueError(DAMAGED_EVENT.format(sequence=sequence)) from exc
                if not ((begin is None or begin <= happened) and (end is None or happened < end)):
                    continue
                total += 1
                if total > MAX_PERIOD_EVENTS:
                    raise ValueError(EVENTS_CAP.format(count=total, most=_with_spaces(MAX_PERIOD_EVENTS)))
                counts[kind] = counts.get(kind, 0) + 1
                stored = f'{sequence}|{kind}|{moment}'.encode('utf-8')
                if payload is not None:
                    stored += b'|' + (payload if isinstance(payload, bytes) else payload.encode('utf-8'))
                digest.update(len(stored).to_bytes(8, 'big') + stored)
                if payload is not None:
                    if len(listed) >= MAX_JOURNAL_EVENTS:
                        raise ValueError(
                            JOURNAL_CAP.format(count=len(listed) + 1, most=_with_spaces(MAX_JOURNAL_EVENTS)))
                    listed.append(_journal_event(sequence, kind, happened, payload))
        except sqlite3.Error as exc:
            raise ValueError(f'Архив не читается: {exc}') from exc
        return {'events': listed, 'counts': dict(sorted(counts.items())), 'total': total, 'sha256': digest.hexdigest()}
