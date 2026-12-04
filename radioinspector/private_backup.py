"""Owner-operated encrypted backups to My Drive. No device or core commands."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import errno
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
import uuid
import zipfile

from . import private_bundle, private_oauth
from .private_backup_status import read_status
from .private_drive import Drive, DriveError
from .recovery_backup import _digest, _sync_directory

ERRORS = {'authorization','quota','network','source','encryption','integrity','storage','unavailable'}


class InvalidPackage(ValueError):
    """A downloaded ciphertext or its authenticated recovery package failed verification."""


def default_state():
    return Path(os.environ.get('ORI_PRIVATE_BACKUP_STATE', '~/.local/state/openradioinspector/private-backup')).expanduser()


def status(state=None):
    """Read the atomic public projection, without opening state, credentials or source databases."""
    return read_status(Path(state).expanduser() if state is not None else default_state())


def _settings(db, key, default=None):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _set(db, **values):
    db.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)',
                   ((key, json.dumps(value)) for key, value in values.items()))


def _publish(state, db):
    value = {'configured': bool(_settings(db,'config')),
             'pending': db.execute("SELECT count(*) FROM jobs WHERE uploaded IS NULL").fetchone()[0],
             'last_uploaded_utc': db.execute('SELECT max(uploaded) FROM jobs').fetchone()[0],
             'last_restored_utc': _settings(db,'restored'), 'last_error': _settings(db,'error')}
    private_oauth.replace_json(state/'public-status.json', value)


@contextmanager
def _exclusive(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.is_symlink() or (os.name == 'posix' and state.stat().st_mode & 0o077):
        raise PermissionError('Private state directory required')
    with (state/'worker.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _recover_files(state, db):
    queue = state/'queue'
    queue.mkdir(mode=0o700, exist_ok=True)
    scratch = state/'snapshot-stage'
    for row in db.execute('SELECT key FROM jobs WHERE preparing=1').fetchall():
        key = row[0]
        blob = queue/(key+'.age')
        staged = scratch/(key+'.age')
        if not blob.exists() and staged.exists():
            os.replace(staged, blob)
            _sync_directory(queue)
        with db:
            if blob.exists():
                db.execute('UPDATE jobs SET preparing=0 WHERE key=?', (key,))
            else:
                db.execute('DELETE FROM jobs WHERE key=?', (key,))
    # The process lock also owns this private staging directory. A crash
    # before queue registration leaves an unacknowledged snapshot to rebuild.
    if scratch.exists():
        shutil.rmtree(scratch)
    for path in queue.glob('*.age'):
        if db.execute('SELECT 1 FROM jobs WHERE key=? AND uploaded IS NOT NULL', (path.stem,)).fetchone():
            path.unlink()


@contextmanager
def _state(state):
    with _exclusive(state), closing(sqlite3.connect(state/'queue.sqlite')) as db:
        db.row_factory = sqlite3.Row
        (state/'queue.sqlite').chmod(0o600)
        db.executescript('''
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(
              key TEXT PRIMARY KEY, created TEXT NOT NULL, day TEXT, bytes INTEGER NOT NULL,
              sha256 TEXT NOT NULL, remote_id TEXT, session_url TEXT, uploaded TEXT,
              preparing INTEGER NOT NULL DEFAULT 1);
        ''')
        _recover_files(state, db)
        _publish(state, db)
        try:
            yield db
        finally:
            _publish(state, db)


def configure(state, source, recipient, pans, *, reserve_bytes=None):
    state = Path(state).expanduser()
    source = Path(source).expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError('Invalid source')
    if reserve_bytes is not None and reserve_bytes < 0:
        raise ValueError('Invalid free space reserve')
    inputs = []
    for pan in pans:
        path = Path(pan).expanduser()
        if path.is_symlink() or not path.is_file() or path.suffix.lower() != '.pan':
            raise ValueError('Invalid registered panorama')
        inputs.append(str(path.resolve()))
    if len(set(inputs)) != len(inputs) or len(inputs) > 9999:
        raise ValueError('Duplicate or excess workspaces')
    # Have age verify the recipient checksum before enabling a daily job.
    private_bundle.validate_recipient(recipient)
    result = subprocess.run([private_bundle.age_executable(),'--encrypt','--recipient',recipient], input=b'',
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise DriveError('encryption')
    with _state(state) as db, db:
        _set(db, config={'source':str(source),'recipient':recipient,'pans':inputs, 'reserve_bytes':reserve_bytes}, error=None)


def _check_space(state, config):
    from .monitoring.operations import DEFAULT_ARCHIVE
    reserve = config.get('reserve_bytes')
    if reserve is None:
        reserve = DEFAULT_ARCHIVE['minimum_free_bytes']
    size = 0
    for filename in (config['source'], *config['pans']):
        path = Path(filename)
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            size += db.execute('PRAGMA page_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0]
    for filename in config['pans']:
        signals = Path(filename).with_name('signals.json')
        if signals.is_file():
            size += signals.stat().st_size
    # Sealed files coexist with the ciphertext. Include the artifact index,
    # manifests and packaging overhead, and retain the monitoring disk reserve.
    if shutil.disk_usage(state).free < reserve + 2 * size + size // 8 + 1024**2:
        raise DriveError('storage')


def _capture(state, db, day):
    config = _settings(db, 'config')
    if not config:
        raise DriveError('source')
    key = uuid.uuid4().hex
    created = private_bundle.utc()
    scratch = state/'snapshot-stage'
    scratch.mkdir(mode=0o700)
    try:
        try:
            _check_space(state, config)
            private_bundle.build(config['source'], config['pans'], scratch/'bundle')
        except (KeyError, ValueError, sqlite3.DatabaseError, FileNotFoundError):
            raise DriveError('source') from None
        blob = scratch/(key+'.age')
        try:
            private_bundle.encrypt(scratch/'bundle', config['recipient'], blob)
        except (ValueError, FileNotFoundError, BrokenPipeError):
            raise DriveError('encryption') from None
        # A preparing row lets a restart finish publishing a fully fsynced
        # ciphertext if the process stops on either side of the rename.
        _sync_directory(scratch)
        with db:
            db.execute('INSERT INTO jobs(key,created,day,bytes,sha256) VALUES (?,?,?,?,?)',
                       (key,created,day,blob.stat().st_size,_digest(blob)))
        os.replace(blob, state/'queue'/blob.name)
        _sync_directory(state/'queue')
        with db:
            db.execute('UPDATE jobs SET preparing=0 WHERE key=?', (key,))
    finally:
        # Registered but unpublished encrypted data must survive a recoverable
        # rename/fsync error. The next lock owner completes it and cleans up.
        preparing = db.execute('SELECT 1 FROM jobs WHERE key=? AND preparing=1', (key,)).fetchone()
        if not preparing:
            shutil.rmtree(scratch)
    _publish(state, db)


def _flush(state, db, drive):
    for row in db.execute('SELECT * FROM jobs WHERE uploaded IS NULL AND preparing=0 ORDER BY created'):
        job = dict(row)
        path = state/'queue'/(job['key']+'.age')
        if not path.is_file() or path.stat().st_size != job['bytes'] or _digest(path) != job['sha256']:
            raise DriveError('integrity')

        def persist(values):
            with db:
                for key, value in values.items():
                    if key not in ('remote_id','session_url'):
                        raise ValueError('Unexpected job update')
                    db.execute(f'UPDATE jobs SET {key}=? WHERE key=?', (value, job['key']))

        drive.upload(path, job, persist)
        with db:
            db.execute('UPDATE jobs SET uploaded=?,session_url=NULL WHERE key=?',
                       (private_bundle.utc(), job['key']))
            _set(db, error=None, attempts=0, retry_at=0)
        path.unlink()
        _sync_directory(path.parent)
        _publish(state, db)


def _classify(exc):
    if isinstance(exc, InvalidPackage):
        return 'integrity'
    if isinstance(exc, DriveError) and str(exc) in ERRORS:
        return str(exc)
    if isinstance(exc, (TimeoutError, ConnectionError, http.client.HTTPException)):
        return 'network'
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno,'EDQUOT',-1), errno.EACCES, errno.EROFS):
        return 'storage'
    if isinstance(exc, sqlite3.OperationalError) and getattr(exc,'sqlite_errorname','') == 'SQLITE_FULL':
        return 'storage'
    return 'unavailable'


def operate(state, mode, *, drive=None, daily_at='00:00'):
    state = Path(state).expanduser()
    if mode not in ('enqueue','run','tick','retry'):
        raise ValueError('Unknown worker command')
    with _state(state) as db:
        try:
            now = private_bundle.utc()
            today = now[:10]
            daily_due = now[11:16] >= daily_at and not db.execute('SELECT 1 FROM jobs WHERE day=?', (today,)).fetchone()
            flush_due = mode != 'enqueue' and (mode != 'tick' or time.time() >= _settings(db,'retry_at',0))
            if mode in ('enqueue','run') or mode == 'tick' and daily_due:
                try:
                    _capture(state, db, today if mode == 'tick' else None)
                except Exception:
                    # Older verified captures can still leave a full spool disk or
                    # survive a now-unavailable source. Preserve the capture error.
                    if flush_due:
                        _flush(state, db, drive or Drive(private_oauth.AccessToken(state)))
                    raise
            if flush_due:
                _flush(state, db, drive or Drive(private_oauth.AccessToken(state)))
        except Exception as exc:
            code = _classify(exc)
            attempts = min(8, _settings(db, 'attempts', 0) + 1)
            delay = 6*3600 if code in ('authorization','quota') else min(3600, 30 * 2**attempts)
            with db:
                _set(db, error=code, attempts=attempts, retry_at=time.time()+delay)
            raise DriveError(code) from None


def enqueue(state):
    operate(state, 'enqueue')


def download(state, file_id, destination, receipts=None, *, drive=None):
    """Fetch the exact original ciphertext on the uploader or a fresh owner machine."""
    state = Path(state).expanduser()
    with _state(state) as db:
        if receipts is None:
            rows = db.execute('SELECT remote_id,bytes,sha256 FROM jobs WHERE remote_id=? AND uploaded IS NOT NULL',
                              (file_id,)).fetchall()
            matches = [dict(row) for row in rows]
        else:
            with Path(receipts).expanduser().open(encoding='utf-8-sig') as source:
                saved = json.load(source)
            if not isinstance(saved, list) or any(not isinstance(row, dict) for row in saved):
                raise DriveError('integrity')
            matches = [row for row in saved if row.get('remote_id') == file_id]
        if len(matches) != 1:
            raise DriveError('integrity')
        try:
            (drive or Drive(private_oauth.AccessToken(state))).download(matches[0], destination)
        except DriveError as exc:
            with db:
                _set(db, error=_classify(exc))
            raise


def restore(state, ciphertext, identity, destination):
    state = Path(state).expanduser()
    with _state(state) as db:
        try:
            manifest = private_bundle.decrypt(ciphertext, identity, destination)
        except (ValueError, KeyError, TypeError, zipfile.BadZipFile, sqlite3.DatabaseError) as exc:
            with db:
                _set(db, error='integrity')
            raise InvalidPackage('Recovery package verification failed') from exc
        with db:
            _set(db, restored=private_bundle.utc(), error=None)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=default_state())
    commands = parser.add_subparsers(dest='command', required=True)
    config = commands.add_parser('configure', help='Opt in, set canonical source and full list of registered .pan files')
    config.add_argument('--source', required=True)
    config.add_argument('--recipient', required=True)
    config.add_argument('--reserve-bytes', type=int, help='Free space to retain on spool volume (default 256 MiB)')
    config.add_argument('--pan', action='append', default=[])
    auth = commands.add_parser('authorize', help='Authorize the owner with a desktop OAuth client and system browser')
    auth.add_argument('--client', required=True)
    for name in ('status','enqueue','run','tick','retry','receipts'):
        commands.add_parser(name)
    fetch = commands.add_parser('download', help='Retrieve verified ciphertext using an owner upload receipt')
    fetch.add_argument('--file-id', required=True)
    fetch.add_argument('--receipts', help='Private JSON exported by receipts, for recovery on a fresh machine')
    fetch.add_argument('--output', required=True)
    recovery = commands.add_parser('restore', help='Manually verify and restore into a new private directory')
    recovery.add_argument('--input', required=True)
    recovery.add_argument('--identity', required=True)
    recovery.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    state = args.state.expanduser()
    try:
        if args.command == 'configure':
            configure(state, args.source, args.recipient, args.pan, reserve_bytes=args.reserve_bytes)
        elif args.command == 'authorize':
            with _state(state) as db, db:
                private_oauth.authorize(state, args.client)
                _set(db, error=None, retry_at=0, attempts=0)
        elif args.command == 'download':
            download(state, args.file_id, args.output, args.receipts)
        elif args.command == 'restore':
            restore(state, args.input, args.identity, args.output)
        elif args.command == 'receipts':
            with _state(state) as db:
                rows = db.execute('SELECT key,remote_id,sha256,bytes,created,uploaded FROM jobs '
                                  'WHERE uploaded IS NOT NULL ORDER BY uploaded DESC')
                print(json.dumps([dict(row) for row in rows]))
            return 0
        elif args.command != 'status':
            operate(state, args.command)
        print(json.dumps(status(state)))
        return 0
    except Exception as exc:
        # Paths, OAuth replies, signed session URIs and database contents stay private.
        print(json.dumps({'error':_classify(exc)}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
