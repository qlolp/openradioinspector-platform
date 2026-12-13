"""Owner CLI for an encrypted, selective My Drive library of field measurements."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import zipfile
import zlib

from . import field_archive as field, private_backup as queue, private_bundle, private_oauth
from .field_projection import MAX_FIELD_BYTES, line, project
from .library_drive import LibraryDrive, MAX_INDEX, receipt
from .private_drive import DriveError
from .recovery_backup import _digest, _sync_directory

FORMAT = 'ori-field-library-v1'
MAX_DATA = MAX_FIELD_BYTES + 16 * 1024**2
CHUNK = 1024**2


@contextmanager
def _store(state):
    # Share only OAuth with recovery. A recovery retry must never publish library items.
    spool = state/'library-v1'
    with queue._exclusive(state), queue._state(spool) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS views_v1 (
            fingerprint TEXT PRIMARY KEY, data_key TEXT UNIQUE NOT NULL,
            index_key TEXT UNIQUE NOT NULL, recipient TEXT NOT NULL, summary TEXT NOT NULL
        )""")
        # No registered ciphertext survived a crash during initial publication.
        with db:
            db.execute('DELETE FROM views_v1 WHERE data_key NOT IN (SELECT key FROM jobs)')
        yield spool, db


def _encrypt(source, recipient, dest):
    private_bundle.validate_recipient(recipient)
    with source.open('rb') as src, dest.open('xb') as out:
        result = subprocess.run([private_bundle.age_executable(), '--encrypt', '--recipient', recipient],
                                stdin=src, stdout=out, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise DriveError('encryption')
        out.flush()
        os.fsync(out.fileno())


def _decrypt(source, identity, dest):
    with source.open('rb') as src, dest.open('xb') as out:
        result = subprocess.run([private_bundle.age_executable(), '--decrypt', '--identity',
                                 str(identity.expanduser().absolute())], stdin=src, stdout=out,
                                stderr=subprocess.DEVNULL)
        if result.returncode:
            raise DriveError('integrity')


def _register(spool, db, key, recipient, source, maximum, *, view=None):
    # Use the same crash recovery protocol as private_backup._recover_files.
    scratch = spool/'snapshot-stage'
    blob = scratch/(key+'.age')
    _encrypt(source, recipient, blob)
    size = blob.stat().st_size
    if not 0 < size <= maximum:
        raise DriveError('storage')
    _sync_directory(scratch)
    with db:
        if view is not None:
            db.execute('INSERT INTO views_v1 VALUES (?,?,?,?,?)', view)
        db.execute('INSERT INTO jobs(key,created,bytes,sha256) VALUES (?,?,?,?)',
                   (key, private_bundle.utc(), size, _digest(blob)))
    queue._recover_files(spool, db)


def _counts(db):
    total, done = db.execute("""SELECT count(*), count(j.uploaded) FROM views_v1 v
                                LEFT JOIN jobs j ON j.key=v.index_key""").fetchone()
    return {'pending': total - done, 'uploaded': done}


def status(state):
    with _store(state) as (_, db):
        return _counts(db)


def enqueue(state, source, recipient, *, gps=False, notes=False):
    return _enqueue(state, recipient, lambda work: project(source, work, gps=gps, notes=notes),
                    gps=gps, notes=notes)


def enqueue_session(state, backup, session_id, recipient, *, expected=None):
    from .library_snapshot import project_session
    return _enqueue(state, recipient, lambda work: project_session(backup, work, session_id, expected=expected),
                    gps=False, notes=False)


def _enqueue(state, recipient, build, *, gps, notes):
    private_bundle.validate_recipient(recipient)
    with _store(state) as (spool, db):
        work = spool/'snapshot-stage'
        work.mkdir(mode=0o700)
        try:
            package, manifest = build(work)
            summary = {'format': FORMAT, 'session_id': manifest['session_id'],
                       'sweeps': manifest['sweep_count'], 'observations': manifest['observation_count'],
                       'gps': gps, 'notes': notes, 'audio': False,
                       'bytes': package.stat().st_size, 'sha256': _digest(package)}
            encoded = line(summary)
            if len(encoded) > MAX_INDEX // 2:
                raise DriveError('source')
            fingerprint = hashlib.sha256(recipient.encode()+encoded).hexdigest()
            if db.execute('SELECT 1 FROM views_v1 WHERE fingerprint=?', (fingerprint,)).fetchone():
                return dict(_counts(db), duplicate=True)
            data_key = 'd-'+uuid.uuid4().hex
            index_key = 'i-'+uuid.uuid4().hex
            compressed = work/'payload.gz'
            with package.open('rb') as src, gzip.GzipFile(compressed, 'xb', mtime=0) as zipped:
                shutil.copyfileobj(src, zipped, CHUNK)
            view = (fingerprint, data_key, index_key, recipient, encoded.decode())
            _register(spool, db, data_key, recipient, compressed, MAX_DATA, view=view)
            return dict(_counts(db), duplicate=False)
        finally:
            queue._recover_files(spool, db)


class _GuardedUpload:
    def __init__(self, db, drive):
        self.db = db
        self.drive = drive

    def upload(self, path, job, persist):
        if job['key'].startswith('i-'):
            row = self.db.execute("""SELECT j.* FROM views_v1 v JOIN jobs j ON v.data_key=j.key
                                     WHERE v.index_key=? AND j.uploaded IS NOT NULL""",
                                  (job['key'],)).fetchone()
            if row is None or not self.drive.payload_present(dict(row)):
                raise DriveError('integrity')
        self.drive.upload(path, job, persist)


def retry(state, *, drive=None):
    drive = drive or LibraryDrive(private_oauth.AccessToken(state))
    with _store(state) as (spool, db):
        if not _counts(db)['pending']:
            return _counts(db)
        account = hashlib.sha256(drive.account().encode()).hexdigest()
        if queue._settings(db, 'library_owner', account) != account:
            raise DriveError('authorization')
        with db:
            queue._set(db, library_owner=account)
        guarded = _GuardedUpload(db, drive)
        queue._flush(spool, db, guarded)
        # A new index is not eligible until Drive has verified its payload. A crash
        # between phases leaves the original receipt ready to resume here.
        for row in db.execute("""SELECT v.*,j.remote_id,j.bytes,j.sha256 FROM views_v1 v
                JOIN jobs j ON v.data_key=j.key LEFT JOIN jobs i ON v.index_key=i.key
                WHERE j.uploaded IS NOT NULL AND i.key IS NULL""").fetchall():
            summary = json.loads(row['summary'])
            summary['data'] = receipt(row['remote_id'], row['bytes'], row['sha256'], MAX_DATA)
            work = spool/'snapshot-stage'
            work.mkdir(mode=0o700)
            try:
                index = work/'index.json'
                index.write_bytes(line(summary))
                _register(spool, db, row['index_key'], row['recipient'], index, MAX_INDEX)
            finally:
                queue._recover_files(spool, db)
        queue._flush(spool, db, guarded)
        return _counts(db)


def _index(drive, item, identity, root):
    encrypted = root/'index.age'
    drive.download(item, encrypted)
    plain = root/'index.json'
    _decrypt(encrypted, identity, plain)
    if plain.stat().st_size > MAX_INDEX:
        raise DriveError('integrity')
    view = field.parse(plain.read_bytes())
    if (set(view) != {'format', 'session_id', 'sweeps', 'observations', 'gps', 'notes', 'audio',
                      'bytes', 'sha256', 'data'} or view['format'] != FORMAT
            or view['audio'] is not False or type(view['gps']) is not bool or type(view['notes']) is not bool):
        raise DriveError('integrity')
    field.string(view['session_id'], 'session_id')
    for key in ('sweeps', 'observations'):
        field.count(view[key], key)
    receipt(item['remote_id'], view['bytes'], view['sha256'], MAX_FIELD_BYTES)
    data = field.obj(view['data'], 'data')
    view['data'] = receipt(data.get('remote_id'), data.get('bytes'), data.get('sha256'), MAX_DATA)
    return view


class OfflineLibrary:
    """Verified ciphertext and opaque receipts for explicitly saved sessions."""

    def __init__(self, state):
        self.root = state/'library-cache-v1'

    def indexes(self):
        for path in sorted(self.root.glob('*.json')):
            if path.is_symlink() or path.stat().st_size > 2048:
                raise DriveError('integrity')
            row = field.parse(path.read_bytes())
            yield receipt(row.get('remote_id'), row.get('bytes'), row.get('sha256'), MAX_INDEX)

    def download(self, item, dest):
        path = self.root/(item['sha256']+'.age')
        if (path.is_symlink() or not path.is_file() or path.stat().st_size != item['bytes']
                or _digest(path) != item['sha256']):
            raise DriveError('integrity')
        with path.open('rb') as src, dest.open('xb') as out:
            shutil.copyfileobj(src, out, CHUNK)
        if _digest(dest) != item['sha256']:
            raise DriveError('integrity')

    def keep(self, index, payload, root):
        self.root.mkdir(mode=0o700, exist_ok=True)
        if self.root.is_symlink() or (os.name == 'posix' and self.root.stat().st_mode & 0o077):
            raise PermissionError('Private cache directory required')
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            for item, name in ((payload, 'data.age'), (index, 'index.age')):
                staged = Path(tmp)/name
                with (root/name).open('rb') as src, staged.open('xb') as dest:
                    shutil.copyfileobj(src, dest, CHUNK)
                    dest.flush()
                    os.fsync(dest.fileno())
                if _digest(staged) != item['sha256']:
                    raise DriveError('integrity')
                staged.chmod(0o600)
                os.replace(staged, self.root/(item['sha256']+'.age'))
            _sync_directory(self.root)
            private_oauth.replace_json(self.root/(index['sha256']+'.json'), index)


def catalog(state, identity, *, drive=None):
    drive = drive or LibraryDrive(private_oauth.AccessToken(state))
    entries = []
    unreadable = 0
    with queue._exclusive(state):
        for item in drive.indexes():
            if item is None:
                unreadable += 1
                continue
            try:
                with tempfile.TemporaryDirectory(dir=state) as tmp:
                    view = _index(drive, item, identity, Path(tmp))
            except DriveError as error:
                if str(error) != 'integrity':
                    raise
                unreadable += 1
                continue
            except (ValueError, TypeError, OverflowError, RecursionError):
                unreadable += 1
                continue
            del view['data']
            entries.append(dict(view, file_id=item['remote_id'], index_sha256=item['sha256']))
    return {'entries': entries, 'unreadable': unreadable}


def download(state, file_id, identity, output, *, drive=None, keep_offline=False,
             expected_index_sha256=None):
    drive = drive or LibraryDrive(private_oauth.AccessToken(state))
    output = output.expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with queue._exclusive(state), tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        root = Path(tmp)
        item = next((r for r in drive.indexes() if r and r['remote_id'] == file_id), None)
        if item is None:
            raise DriveError('unavailable')
        if expected_index_sha256 is not None and item['sha256'] != expected_index_sha256:
            raise DriveError('integrity')
        view = _index(drive, item, identity, root)
        encrypted = root/'data.age'
        payload = view.pop('data')
        drive.download(payload, encrypted)
        packed = root/'data.gz'
        _decrypt(encrypted, identity, packed)
        package = root/'verified.orifield'
        remaining = view['bytes']
        with gzip.open(packed, 'rb') as src, package.open('xb') as dest:
            while block := src.read(min(CHUNK, remaining + 1)):
                remaining -= len(block)
                if remaining < 0:
                    raise DriveError('integrity')
                dest.write(block)
            dest.flush()
            os.fsync(dest.fileno())
        if remaining or _digest(package) != view['sha256']:
            raise DriveError('integrity')
        # Rebuilding from a verified archive catches unexpected metadata, ZIP
        # extras and sensitive fields that contradict the encrypted index.
        audit = root/'audit'
        audit.mkdir(mode=0o700)
        rebuilt, manifest = project(package, audit, gps=view['gps'], notes=view['notes'])
        if _digest(rebuilt) != view['sha256']:
            raise DriveError('integrity')
        if (manifest['session_id'] != view['session_id'] or manifest['sweep_count'] != view['sweeps']
                or manifest['observation_count'] != view['observations']):
            raise DriveError('integrity')
        if keep_offline:
            OfflineLibrary(state).keep(item, payload, root)
        package.chmod(0o600)
        os.link(package, output)
        _sync_directory(output.parent)
        return view


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=queue.default_state())
    commands = parser.add_subparsers(dest='command', required=True)
    add = commands.add_parser('enqueue', help='Validate, filter and encrypt offline')
    add.add_argument('--input', type=Path, required=True)
    add.add_argument('--recipient', required=True, help='Public age X25519 recipient')
    add.add_argument('--gps', action='store_true', help='Include position fixes and track')
    add.add_argument('--notes', action='store_true', help='Include free-text notes')
    inspect = commands.add_parser('sessions', help='List stopped sessions in a sealed recovery bundle')
    inspect.add_argument('--backup', type=Path, required=True)
    session = commands.add_parser('enqueue-session', help='Encrypt one stopped node session offline')
    session.add_argument('--backup', type=Path, required=True)
    session.add_argument('--session-id', required=True)
    session.add_argument('--recipient', required=True)
    session.add_argument('--expected-snapshot-sha256')
    commands.add_parser('status', help='Local counts only')
    commands.add_parser('retry', help='Upload pending objects after drive authorize')
    for name in ('list', 'download'):
        sub = commands.add_parser(name)
        sub.add_argument('--identity', type=Path, required=True)
        mode = sub.add_mutually_exclusive_group()
        mode.add_argument('--offline', action='store_true', help='Use saved ciphertext without network')
        if name == 'download':
            mode.add_argument('--keep-offline', action='store_true', help='Also cache both encrypted objects')
            sub.add_argument('--file-id', required=True, help='Encrypted index ID from list')
            sub.add_argument('--expected-index-sha256', help='Pin an independently verified index digest')
            sub.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    state = args.state.expanduser().absolute()
    drive = OfflineLibrary(state) if getattr(args, 'offline', False) else None
    try:
        if args.command == 'enqueue':
            result = enqueue(state, args.input, args.recipient, gps=args.gps, notes=args.notes)
        elif args.command == 'sessions':
            from .library_snapshot import sessions
            result = sessions(args.backup)
        elif args.command == 'enqueue-session':
            result = enqueue_session(state, args.backup, args.session_id, args.recipient,
                                     expected=args.expected_snapshot_sha256)
        elif args.command == 'retry':
            result = retry(state)
        elif args.command == 'status':
            result = status(state)
        elif args.command == 'list':
            result = catalog(state, args.identity, drive=drive)
        else:
            result = download(state, args.file_id, args.identity, args.output, drive=drive,
                              keep_offline=args.keep_offline, expected_index_sha256=args.expected_index_sha256)
    except (DriveError, ValueError, TypeError, sqlite3.Error, OSError, OverflowError,
            RecursionError, EOFError, http.client.HTTPException, subprocess.SubprocessError,
            zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error) as exc:
        print(json.dumps({'error': queue._classify(exc)}))
        return 1
    print(json.dumps(result))
    return 0
