"""Bounded, snapshot-stable summaries; frequency filters select whole sweeps."""
from __future__ import annotations

import base64
import hashlib
import heapq
import json
from datetime import datetime
from importlib.resources import files
import sqlite3

from .contracts import ensure_utc, format_time, parse_time, to_primitive
from .spectral_mask import strict_json_loads


def _time(value):
    parsed = ensure_utc(value) if isinstance(value, datetime) else parse_time(value)
    return parsed.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def query_parameters(session_id, *, stream_id=None, limit=100, after=None,
                     start=None, end=None, min_hz=None, max_hz=None, context=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Summary limit must be 1..100')
    filters = dict(session_id=session_id, stream_id=stream_id,
                   start=None if start is None else _time(start),
                   end=None if end is None else _time(end), min_hz=min_hz, max_hz=max_hz)
    if context is not None:
        filters['context'] = context  # Bind derived read-only views to their own selection.
    if start is not None and end is not None and filters['end'] <= filters['start']:
        raise ValueError('Summary end must follow start')
    for value in (min_hz, max_hz):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError('Summary frequencies must be nonnegative integer Hz')
    if min_hz is not None and max_hz is not None and max_hz < min_hz:
        raise ValueError('Summary frequency interval is reversed')
    digest = hashlib.sha256(json.dumps(filters, sort_keys=True, ensure_ascii=False,
                                      separators=(',', ':')).encode('utf-8')).hexdigest()
    cursor = None
    if after is not None:
        try:
            if not isinstance(after, str) or not 1 <= len(after) <= 16384:
                raise ValueError('Invalid summary cursor length')
            raw = base64.b64decode(after + '='*(-len(after) % 4), altchars=b'-_', validate=True)
            cursor = strict_json_loads(raw.decode('utf-8'))
            if (not isinstance(cursor, dict) or set(cursor) != {'v', 'filter', 'boundary', 'time', 'id'}
                    or type(cursor['v']) is not int or cursor['v'] != 1 or cursor['filter'] != digest
                    or type(cursor['boundary']) is not int or cursor['boundary'] < 0
                    or not isinstance(cursor['id'], str) or not cursor['id']
                    or _time(cursor['time']) != cursor['time']):
                raise ValueError('Invalid summary cursor')
            cursor['id'].encode('utf-8', errors='strict')
        except (ValueError, TypeError, KeyError, UnicodeError, OverflowError) as exc:
            raise ValueError('Invalid summary cursor or changed filters') from exc
    return filters, digest, cursor


def install_index(db):
    # executescript would commit the surrounding archive migration.
    schema = files(__package__).joinpath("sweep_summary_index.sql").read_text(encoding="utf-8")
    statement = ""
    for line in schema.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""


def peak_bin(levels):
    return max(range(len(levels)), key=levels.__getitem__)


def insert_index(db, sweep, sequence, *, peak=None, level_json=None):
    peak = peak_bin(sweep.levels) if peak is None else peak
    frequencies = sweep.frequencies_hz
    db.execute("""INSERT INTO ori_sweep_summaries_v1
        (sweep_id, ingestion_sequence, point_count, min_hz, max_hz, peak_hz, peak_level_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)""", (
        sweep.id, sequence, len(sweep.levels), frequencies[0], frequencies[-1], frequencies[peak],
        json.dumps(sweep.levels[peak], allow_nan=False) if level_json is None else level_json))


def backfill(store, limit=16):
    """Visit at most limit ingestion ordinals in a resumable writer transaction."""
    if type(limit) is not int or not 1 <= limit <= 128:
        raise ValueError("Backfill size must be 1..128")
    with store._measurement_transaction():
        db = store._connection
        rows = db.execute("""SELECT i.sequence, i.sweep_id, p.sweep_id IS NULL AS missing
            FROM sweep_ingestion i LEFT JOIN ori_sweep_summaries_v1 p ON p.sweep_id=i.sweep_id
            WHERE i.sequence > (SELECT last_sequence FROM ori_sweep_summary_progress_v1 WHERE singleton=1)
            ORDER BY i.sequence LIMIT ?""", (limit,)).fetchall()
        for row in rows:
            if row["missing"]:
                source = db.execute("SELECT * FROM sweeps WHERE id=?", (row["sweep_id"],)).fetchone()
                sweep = store._sweep_from_row(source)
                peak = peak_bin(sweep.levels)
                # Preserve the original numeric spelling for native clients, including signed zero
                # and integers beyond f64 precision. Cold Python reads normalize levels to float.
                tokens = json.loads(source["levels_json"], parse_int=lambda x: (x,), parse_float=lambda x: (x,))
                if not all(isinstance(token, tuple) for token in tokens):
                    raise ValueError("Archive sweep levels must be JSON numbers")
                insert_index(db, sweep, row["sequence"], peak=peak, level_json=tokens[peak][0])
        if rows:
            db.execute("UPDATE ori_sweep_summary_progress_v1 SET last_sequence=? WHERE singleton=1",
                       (rows[-1]["sequence"],))
        return len(rows)


def summary(sweep):
    peak = peak_bin(sweep.levels)
    return dict(id=sweep.id, session_id=sweep.session_id, stream_id=sweep.stream_id,
                interval=to_primitive(sweep.interval), level_unit=sweep.level_unit,
                point_count=len(sweep.levels), min_frequency_hz=min(sweep.frequencies_hz),
                max_frequency_hz=max(sweep.frequencies_hz),
                peak_frequency_hz=sweep.frequencies_hz[peak], peak_level=sweep.levels[peak])


def _indexed_summary(row):
    return dict(id=row["sweep_id"], session_id=row["session_id"], stream_id=row["stream_id"],
                interval=dict(started_at=format_time(parse_time(row["started_at"])),
                              ended_at=format_time(parse_time(row["ended_at"]))),
                level_unit=row["level_unit"], point_count=row["point_count"],
                min_frequency_hz=row["min_hz"], max_frequency_hz=row["max_hz"],
                peak_frequency_hz=row["peak_hz"], peak_level=float(json.loads(row["peak_level_json"])))


def _page(items, extra, boundary, digest):
    cursor = None
    if extra and items:
        last = items[-1]
        raw = json.dumps(dict(v=1, filter=digest, boundary=boundary,
                              time=_time(last['interval']['started_at']), id=last['id']),
                         ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        cursor = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
    return dict(items=items, next_cursor=cursor)


def memory_page(entries, filters, digest, cursor, limit):
    current = entries[-1][0] if entries else 0
    boundary = cursor['boundary'] if cursor else current
    if boundary > current:
        raise ValueError('Summary cursor belongs to a different archive state')
    def eligible():
        for sequence, sweep in entries:
            if sequence > boundary:
                continue
            started = _time(sweep.interval.started_at)
            key = (started, sweep.id.encode('utf-8'))
            if cursor and key >= (cursor['time'], cursor['id'].encode('utf-8')):
                continue
            if filters['stream_id'] is not None and sweep.stream_id != filters['stream_id']:
                continue
            if filters['start'] is not None and started < filters['start']:
                continue
            if filters['end'] is not None and started >= filters['end']:
                continue
            if filters['min_hz'] is not None and max(sweep.frequencies_hz) < filters['min_hz']:
                continue
            if filters['max_hz'] is not None and min(sweep.frequencies_hz) > filters['max_hz']:
                continue
            yield (key, sweep)
    selected = heapq.nlargest(limit+1, eligible(), key=lambda item: item[0])
    return _page([summary(item) for _, item in selected[:limit]], len(selected)>limit, boundary, digest)


def sqlite_page(store, filters, digest, cursor, limit):
    with store.read_snapshot() as db:
        current = db.execute('SELECT COALESCE(MAX(sequence),0) FROM sweep_ingestion WHERE session_id=?',
                             (filters['session_id'],)).fetchone()[0]
        boundary = cursor['boundary'] if cursor else current
        if boundary > current:
            raise ValueError('Summary cursor belongs to a different archive state')
        clauses = ['m.session_id=?', 'i.sequence<=?', 's.id=m.sweep_id', 'i.sweep_id=m.sweep_id']
        args = [filters['session_id'], boundary]
        if filters['stream_id'] is not None:
            clauses.append('s.stream_id=?'); args.append(filters['stream_id'])
        for name, sql in (('start','m.started_at>=?'), ('end','m.started_at<?'),
                          ('min_hz','m.max_hz>=?'), ('max_hz','m.min_hz<=?')):
            if filters[name] is not None:
                clauses.append(sql); args.append(filters[name])
        if cursor:
            clauses.append('(m.started_at<? OR (m.started_at=? AND context_utf8(m.sweep_id)<?))')
            args.extend((cursor['time'], cursor['time'], cursor['id'].encode('utf-8')))
        rows = db.execute('''SELECT m.sweep_id, s.session_id, s.stream_id, s.started_at, s.ended_at,
            s.level_unit, p.point_count, p.min_hz, p.max_hz, p.peak_hz, p.peak_level_json
            FROM monitoring_sweep_index m INDEXED BY monitoring_sweep_index_scope_time
            CROSS JOIN sweeps s CROSS JOIN sweep_ingestion i
            LEFT JOIN ori_sweep_summaries_v1 p ON p.sweep_id=m.sweep_id WHERE ''' + ' AND '.join(clauses) +
            ' ORDER BY m.started_at DESC,context_utf8(m.sweep_id) DESC LIMIT ?',
            (*args, limit+1)).fetchall()
        items = []
        for row in rows[:limit]:
            if row['point_count'] is not None:
                items.append(_indexed_summary(row))
            else:
                source = db.execute('SELECT * FROM sweeps WHERE id=?', (row['sweep_id'],)).fetchone()
                items.append(summary(store._sweep_from_row(source)))
        return _page(items, len(rows)>limit, boundary, digest)


def main():
    import argparse
    from contextlib import closing
    from .session_store import SQLiteSessionStore

    parser = argparse.ArgumentParser(description="Build optional history summaries in bounded transactions")
    parser.add_argument("archive")
    parser.add_argument("--batch-size", default=16, type=int, choices=range(1, 129), metavar="1..128")
    parser.add_argument("--batches", default=1, type=int, help="Maximum batches this invocation")
    args = parser.parse_args()
    if args.batches < 1:
        parser.error("--batches must be positive")
    visited = 0
    with closing(SQLiteSessionStore(args.archive, compact_sweep_events=None, require_existing=True)) as store:
        for _ in range(args.batches):
            count = backfill(store, args.batch_size)
            visited += count
            if count < args.batch_size:
                break
    print(f"Visited {visited} archive records")


if __name__ == "__main__":
    main()
