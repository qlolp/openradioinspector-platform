"""Full owner recovery package, including individually consistent registered workspaces."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import zipfile

from . import recovery_backup as recovery

MAX_MANIFEST_BYTES = 32 * 1024**2


def age_executable():
    path = os.environ.get('ORI_PRIVATE_BACKUP_AGE')
    if path is None:
        return 'age'
    if not Path(path).is_absolute():
        raise ValueError('Expected absolute age executable')
    return path


def utc():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _legacy_info(path):
    with closing(recovery._readonly(path)) as db:
        if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            raise ValueError('Damaged panorama')
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Invalid panorama references')
        count, watermark = db.execute('SELECT COUNT(*), MAX(id) FROM panorama').fetchone()
        return {'rows': count, 'last_id': watermark}


def _snapshot_pan(source, output):
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original, \
            closing(sqlite3.connect(output)) as copied:
        original.execute('BEGIN')
        original.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
        original.backup(copied, pages=128)
        copied.execute('PRAGMA journal_mode=DELETE')
    return _legacy_info(output)


def _copy_signals(source, output):
    # The legacy writer can rewrite in place. Discard a moving or partial file.
    with source.open('rb') as handle, output.open('xb') as dest:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('Invalid signals file')
        shutil.copyfileobj(handle, dest, recovery.CHUNK_BYTES)
        after = source.lstat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('Signals changed during snapshot')
    with output.open(encoding='utf-8') as handle:
        if not isinstance(json.load(handle), dict):
            raise ValueError('Invalid signals file')


def build(source, pans, root):
    root.mkdir(mode=0o700)
    start = utc()
    canonical = recovery.create_backup(source, root/'recovery')
    manifest = {'version': 1, 'created_utc': start,
                'canonical': {'started_utc': start, 'finished_utc': utc(),
                              'schema': canonical['archive_schema'], 'counts': canonical['counts'],
                              'event_watermark': canonical['event_watermark']},
                'workspaces': [], 'files': []}
    for index, registered in enumerate(pans, 1):
        path = Path(registered)
        if path.is_symlink() or not path.is_file() or path.suffix.lower() != '.pan':
            raise ValueError('Invalid registered panorama')
        path = path.resolve(strict=True)
        directory = f'workspaces/{index:04d}'
        output = root/directory
        output.mkdir(parents=True, mode=0o700)
        workspace = {'directory': directory, 'original_name': path.name, 'started_utc': utc()}
        workspace.update(_snapshot_pan(path, output/'workspace.pan'))
        workspace['database_finished_utc'] = utc()
        signals = path.with_name('signals.json')
        if signals.is_symlink():
            raise ValueError('Invalid linked signals file')
        workspace['signals'] = signals.exists()
        if workspace['signals']:
            _copy_signals(signals, output/'signals.json')
        workspace['finished_utc'] = utc()
        manifest['workspaces'].append(workspace)
    for path in sorted(root.rglob('*')):
        if path.is_file():
            manifest['files'].append({'path': path.relative_to(root).as_posix(), 'bytes': path.stat().st_size,
                                      'sha256': recovery._digest(path)})
    recovery._write_json(root/'backup-manifest.json', manifest)
    if (root/'backup-manifest.json').stat().st_size > MAX_MANIFEST_BYTES:
        raise ValueError('Package manifest too large')
    return manifest


def validate_recipient(recipient):
    if not re.fullmatch(r'age1[023456789acdefghjklmnpqrstuvwxyz]{58}', recipient):
        raise ValueError('Expected a public age X25519 recipient')


def encrypt(root, recipient, output):
    validate_recipient(recipient)
    with output.open('xb') as target, subprocess.Popen(
            [age_executable(), '--encrypt', '--recipient', recipient], stdin=subprocess.PIPE, stdout=target,
            stderr=subprocess.DEVNULL) as age:
        with age.stdin as stream, zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED) as package:
            for path in sorted(root.rglob('*')):
                if path.is_file():
                    package.write(path, path.relative_to(root).as_posix())
        if age.wait() != 0:
            raise ValueError('Encryption failed')
        target.flush()
        os.fsync(target.fileno())


def _extract(package, root):
    names = package.namelist()
    if len(set(names)) != len(names) or 'backup-manifest.json' not in names:
        raise ValueError('Invalid package index')
    info = package.getinfo('backup-manifest.json')
    if info.file_size > MAX_MANIFEST_BYTES or info.compress_type != zipfile.ZIP_STORED:
        raise ValueError('Invalid package manifest')
    manifest = json.loads(package.read(info))
    if manifest['version'] != 1:
        raise ValueError('Unsupported package version')
    permitted = {f'recovery/{name}' for name in recovery.FILES}
    for index, workspace in enumerate(manifest['workspaces'], 1):
        directory = f'workspaces/{index:04d}'
        if workspace['directory'] != directory or not isinstance(workspace['signals'], bool):
            raise ValueError('Unexpected workspace')
        permitted.add(f'{directory}/workspace.pan')
        if workspace['signals']:
            permitted.add(f'{directory}/signals.json')
    entries = {entry['path']: entry for entry in manifest['files']}
    if (set(entries) != permitted or len(entries) != len(manifest['files'])
            or set(names) != permitted | {'backup-manifest.json'}):
        raise ValueError('Unexpected package members')
    for name, entry in entries.items():
        member = package.getinfo(name)
        if member.compress_type != zipfile.ZIP_STORED or member.file_size != entry['bytes']:
            raise ValueError('Invalid package file size')
        target = root/name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with package.open(member) as src, target.open('xb') as dst:
            shutil.copyfileobj(src, dst, recovery.CHUNK_BYTES)
            dst.flush()
            os.fsync(dst.fileno())
        target.chmod(0o600)
        if recovery._digest(target) != entry['sha256']:
            raise ValueError('Package checksum mismatch')
    inner = recovery.verify_backup(root/'recovery')
    boundary = manifest['canonical']
    if (inner['archive_schema'], inner['event_watermark'], inner['counts']) != (
            boundary['schema'], boundary['event_watermark'], boundary['counts']):
        raise ValueError('Canonical boundary mismatch')
    for workspace in manifest['workspaces']:
        result = _legacy_info(root/workspace['directory']/'workspace.pan')
        if any(workspace[key] != value for key, value in result.items()):
            raise ValueError('Panorama boundary mismatch')
    recovery._write_json(root/'backup-manifest.json', manifest)
    return manifest


def decrypt(ciphertext, identity, destination):
    destination = Path(destination).expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.ori-owner-') as tmp:
        root = Path(tmp)/'verified'
        root.mkdir(mode=0o700)
        with tempfile.TemporaryFile(dir=tmp) as plain, Path(ciphertext).open('rb') as encrypted:
            result = subprocess.run([age_executable(), '--decrypt', '--identity', str(Path(identity).absolute())],
                                    stdin=encrypted, stdout=plain, stderr=subprocess.DEVNULL)
            if result.returncode:
                raise ValueError('Decryption or ciphertext authentication failed')
            plain.seek(0)
            with zipfile.ZipFile(plain) as package:
                manifest = _extract(package, root)
        # Reserve the destination exclusively. Publish the completion marker last.
        destination.mkdir(mode=0o700)
        try:
            for path in sorted(root.iterdir(), key=lambda p: p.name == 'backup-manifest.json'):
                os.replace(path, destination/path.name)
            for directory in sorted((p for p in destination.rglob('*') if p.is_dir()), reverse=True):
                recovery._sync_directory(directory)
            recovery._sync_directory(destination)
            recovery._sync_directory(destination.parent)
        except BaseException:
            shutil.rmtree(destination)
            raise
    return manifest
