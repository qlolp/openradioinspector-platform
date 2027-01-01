#!/usr/bin/env python3
"""Reject known research blobs, proprietary asset paths, and the closed Gitea address.

The closed address is stored only as SHA-256 digests. Candidate hostnames and
tailnet tokens are hashed at scan time, so the public tree does not embed the
address in order to reject its return. This is not a legal opinion.
"""
import argparse
import hashlib
import os
import re
import tarfile
import zipfile
import subprocess
from pathlib import Path

FORBIDDEN = ('CD Ligtht 32314', 'docs/commercial-help-texts.md', 'docs/images/rinspectorrt-light')

# SHA-256 of the closed host, its HTTPS git URL, and the tailnet token.
CLOSED_NEEDLE_HASHES = frozenset({
    'a981392df933009927909567424232270a9e6084a88e57dad183ad2eea92cc31',
    '19e32e52c10edaba707b033685dfab269195ddd3ffb7fdeaeabe74a4fe2bab37',
    'fa6e2d2d722bd5cb61c5c28e76695da3ccb7989083158063ae3955654e21617d',
})
HOST_RE = re.compile(rb'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.ts\.net')
TAILNET_RE = re.compile(rb'tail[a-z0-9]{4,}')
URL_RE = re.compile(rb'https://[A-Za-z0-9.-]+\.ts\.net/git')


def needle_hashes():
    hashes = set(CLOSED_NEEDLE_HASHES)
    extra = os.environ.get('ORI_PUBLIC_TREE_EXTRA_HASHES', '')
    hashes.update(part.strip() for part in extra.split(',') if part.strip())
    return hashes


def forbidden_tree_needles():
    """Return digest-matched needles. Kept for callers that still expect this name."""
    return tuple(sorted(needle_hashes()))

# Decompression-bomb guards: screening reads archive members into memory, so
# both a single member and the archive total must stay within explicit limits.
UNPACKED_MEMBER_LIMIT_BYTES = 512 * 1024 * 1024
UNPACKED_ARCHIVE_LIMIT_BYTES = 2 * 1024 * 1024 * 1024


def violations(repository, blocked, history=False, revision='HEAD', history_from=None):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repository), '-c', 'core.quotePath=false', *args])
    bad = []
    if history or history_from is not None:
        tip = '--all' if history_from is None else git(
            'rev-parse', '--verify', '--end-of-options', history_from + '^{commit}'
        ).decode().strip()
        for line in git('rev-list', '--objects', tip).decode(errors='surrogateescape').splitlines():
            oid, _, path = line.partition(' ')
            if oid in blocked or any(path == p or path.startswith(p+'/') for p in FORBIDDEN):
                bad.append((oid, path))
            elif path and git('cat-file', '-t', oid).decode().strip() == 'blob' and blob_contains_forbidden_text(
                git('cat-file', 'blob', oid)
            ):
                bad.append((oid, path))
        # rev-list names each object only once. A blob shared with an allowed
        # path must still be detected at every forbidden name in a past tree.
        changes = git('log', '--full-history', '-m', '--root', '--raw', '--no-abbrev',
                      '--no-renames', '--diff-filter=AMT', '--format=', '-z', tip, '--', *FORBIDDEN)
        records = iter(changes.split(b'\0'))
        aliases = set()
        for metadata in records:
            if metadata.strip():
                oid = metadata.split()[3].decode('ascii')
                path = next(records).decode(errors='surrogateescape')
                aliases.add((oid, path))
        bad.extend(sorted(aliases.difference(bad)))
    else:
        for item in git('ls-tree', '-r', '-z', revision).split(b'\0'):
            if not item:
                continue
            metadata, path = item.decode(errors='surrogateescape').split('\t', 1)
            _, kind, oid = metadata.split()
            if kind == 'blob' and (oid in blocked or any(path == p or path.startswith(p+'/') for p in FORBIDDEN)):
                bad.append((oid, path))
            elif kind == 'blob' and blob_contains_forbidden_text(git('cat-file', 'blob', oid)):
                bad.append((oid, path))
    return bad


def blob_contains_forbidden_text(data):
    if not data:
        return False
    hashes = needle_hashes()
    candidates = set(HOST_RE.findall(data))
    candidates.update(TAILNET_RE.findall(data))
    candidates.update(URL_RE.findall(data))
    return any(hashlib.sha256(item).hexdigest() in hashes for item in candidates)


def artifact_violations(path, blocked):
    bad = []
    unpacked = 0

    def check(name, data=None):
        nonlocal unpacked
        if data is not None:
            unpacked += len(data)
            if unpacked > UNPACKED_ARCHIVE_LIMIT_BYTES:
                raise ValueError('archive unpacks beyond the scanner limit; refusing to screen it')
        oid = "" if data is None else hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        normalized = "/" + name.strip("/")
        if oid in blocked or any(normalized.endswith("/" + p) or "/" + p + "/" in normalized for p in FORBIDDEN):
            bad.append((oid, name))

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                if not member.is_dir() and (
                    unpacked + member.file_size > UNPACKED_ARCHIVE_LIMIT_BYTES
                    or member.file_size > UNPACKED_MEMBER_LIMIT_BYTES
                ):
                    raise ValueError('archive unpacks beyond the scanner limit; refusing to screen it')
                payload = None if member.is_dir() else archive.read(member)
                check(member.filename, payload)
                if payload is not None and blob_contains_forbidden_text(payload):
                    bad.append(("", member.filename))
    else:
        with tarfile.open(path) as archive:
            for member in archive:
                if member.isfile() and (
                    unpacked + member.size > UNPACKED_ARCHIVE_LIMIT_BYTES
                    or member.size > UNPACKED_MEMBER_LIMIT_BYTES
                ):
                    raise ValueError('archive unpacks beyond the scanner limit; refusing to screen it')
                payload = archive.extractfile(member).read() if member.isfile() else None
                check(member.name, payload)
                if payload is not None and blob_contains_forbidden_text(payload):
                    bad.append(("", member.name))
    return bad


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--repository', type=Path, default=Path('.'))
    p.add_argument('--blocked-blobs', type=Path, help='Use a custom hash registry instead of the distribution registries')
    history = p.add_mutually_exclusive_group()
    history.add_argument('--history', action='store_true', help='Scan objects reachable from all local refs')
    history.add_argument('--history-from', metavar='REV', help='Scan only objects reachable from this release revision')
    p.add_argument('--summary-only', action='store_true', help='Report counts without asset names or object IDs')
    p.add_argument('--artifact', type=Path)
    p.add_argument('--directory', type=Path, help='Scan an unpacked desktop package')
    p.add_argument('--revision', default='HEAD')
    args = p.parse_args()
    registries = [args.blocked_blobs] if args.blocked_blobs else [
        Path(__file__).with_name('blocked-blobs.txt'),
        Path(__file__).with_name('deferred-source-blobs.txt'),
    ]
    blocked = {oid for registry in registries for oid in registry.read_text().splitlines() if oid}
    if args.directory:
        bad = []
        for path in args.directory.rglob('*'):
            if path.is_file():
                data = path.read_bytes()
                oid = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
                name = path.relative_to(args.directory).as_posix()
                if oid in blocked or any(name == p or name.startswith(p + '/') for p in FORBIDDEN):
                    bad.append((oid, name))
                elif blob_contains_forbidden_text(data):
                    bad.append((oid, name))
    else:
        bad = artifact_violations(args.artifact, blocked) if args.artifact else violations(args.repository, blocked, args.history, args.revision, args.history_from)
    if args.summary_only:
        print(f'Matched entries: {len(bad)}; distinct denylisted objects: {len({oid for oid, _ in bad} & blocked)}')
    else:
        for oid, path in bad:
            print(f'Forbidden asset: {oid} {path}'.rstrip())
    if bad:
        return 1
    print('No known proprietary assets found in ' + (str(args.directory or args.artifact) if args.directory or args.artifact else ('reachable history' if args.history or args.history_from else args.revision)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
