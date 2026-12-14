"""Read one stopped session from a verified recovery bundle without opening the live node."""
from __future__ import annotations

from contextlib import closing, contextmanager
import sqlite3

from . import field_archive as field, recovery_backup as recovery
from .archive_snapshot import SQLiteArchiveSnapshot, _observation, _sweep
from .contracts import to_primitive
from .field_projection import MAX_FIELD_BYTES, _measurement, _settings, line, write_projection


@contextmanager
def _snapshot(bundle, expected=None):
    bundle = bundle.expanduser().absolute()
    digest = recovery.verify_backup(bundle)['archive']['sha256']
    if expected is not None and digest != expected:
        raise ValueError('Unexpected snapshot')
    path = bundle/'archive.sqlite'
    before = path.stat()
    with closing(recovery._readonly(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        yield db, digest
    after = path.stat()
    if (before.st_dev != after.st_dev or before.st_ino != after.st_ino
            or before.st_mtime_ns != after.st_mtime_ns or recovery._digest(path) != digest):
        raise ValueError('Snapshot changed during selection')


def sessions(bundle):
    with _snapshot(bundle) as (db, digest):
        rows = db.execute("""SELECT id, started_at, ended_at FROM sessions
                             WHERE state='stopped' AND ended_at IS NOT NULL
                             ORDER BY ended_at DESC, id""")
        return {'snapshot_sha256': digest, 'sessions': [dict(row) for row in rows]}


def project_session(bundle, work, session_id, *, expected=None):
    with _snapshot(bundle, expected) as (db, _):
        if not db.execute("""SELECT 1 FROM sessions WHERE id=? AND state='stopped'
                             AND ended_at IS NOT NULL""", (session_id,)).fetchone():
            raise ValueError('Unknown or unfinished session')
        streams = [
            dict(id=row['id'], device=row['device'], profile=row['role'],
                 settings=_settings(field.parse(row['settings_json'].encode()), False))
            for row in db.execute("""SELECT id, device, role, settings_json FROM streams
                                     WHERE session_id=? ORDER BY id""", (session_id,))
        ]
        snapshot = SQLiteArchiveSnapshot(db, session_id, None)
        result = {'format': 'openradioinspector-field', 'format_version': 1,
                  'session_id': session_id, 'streams': streams, 'stream_ids': [s['id'] for s in streams],
                  'sweep_count': snapshot.sweep_count, 'observation_count': snapshot.observation_count}
        records = snapshot.sweep_count + snapshot.observation_count
        field.require(records > 0, 'empty session')
        with (work/field.MEASUREMENTS).open('xb') as dest:
            dest.write(line({'format': 'openradioinspector-archive-ndjson', 'format_version': 1,
                             'session_id': session_id}))
            for table, kind, decode in [('sweeps', 'sweep', _sweep),
                                        ('observations', 'observation', _observation)]:
                for batch in snapshot._rows(table, 16):
                    for row in batch:
                        measurement = to_primitive(decode(row))
                        # Preserve the source timestamps even if a datetime adapter
                        # would normalise a UTC suffix or truncate fractional digits.
                        measurement['interval'] = {key: row[key] for key in ('started_at', 'ended_at')}
                        item = _measurement({'kind': kind, 'measurement': measurement}, False)
                        encoded = line(item)
                        field.require(len(encoded) <= field.MAX_LINE, 'oversized measurement')
                        field.require(dest.tell()+len(encoded) <= MAX_FIELD_BYTES, 'oversized session')
                        dest.write(encoded)
    # A node event journal is not a Field event stream. Never manufacture
    # operator notes or import opaque events, paths, audio or coordinates.
    (work/field.EVENTS).write_bytes(b'')
    (work/field.TRACK).write_bytes(field.TRACK_START+b']}\n')
    return write_projection(work, result,
                            {field.MEASUREMENTS: records, field.EVENTS: 0, field.TRACK: 0})
