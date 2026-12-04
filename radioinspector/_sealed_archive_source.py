"""Stream an exact SQLite file without disturbing SQLite locks in the host process."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


_CHANGED = "Source changed while packing or verifying. Create a stable recovery snapshot."
_CHUNK = 1024 * 1024
# SQLite puts the PENDING, RESERVED and SHARED locks in this 512-byte range.
_PENDING_BYTE = 0x40000000


def regular_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    return info


def file_identity(info):
    # On Windows, st_ctime is creation/birth time. lstat() and fstat() routinely
    # disagree on it after an in-place rewrite (create an empty file, then let
    # SQLite fill it), which is how day segments are built. That is not a file
    # replacement: st_dev, st_ino, st_size and st_mtime_ns still match. POSIX
    # st_ctime is metadata-change time and stays part of the identity.
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if os.name != "nt":
        return identity + (info.st_ctime_ns,)
    return identity


def _snapshot_identity(path):
    info = regular_file(path)
    if info.st_nlink > 1:
        raise ValueError("SQLite hard links can hide journals under another name. Use a standalone recovery snapshot.")
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(path) + suffix):
            raise ValueError("SQLite sidecar present. Create a verified recovery backup, then pack its closed archive.sqlite.")
    return file_identity(info)


def _guard_writer(file):
    # A read lock on RESERVED excludes an existing or future rollback writer.
    # PENDING also prevents an exclusive checkpoint from deleting WAL sidecars
    # before our final check. Neither operation writes to the source.
    try:
        if os.name == "nt":
            import msvcrt
            file.seek(_PENDING_BYTE)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 2)
        else:
            import fcntl
            fcntl.lockf(file, fcntl.LOCK_SH | fcntl.LOCK_NB, 512, _PENDING_BYTE)
    except OSError as error:
        raise ValueError(f"SQLite writer active or snapshot locking unavailable: {error}") from error


def _read_exact(file, size, consume):
    file.seek(0)
    remaining = size
    while remaining:
        block = file.read(min(remaining, _CHUNK))
        if not block:
            raise ValueError(_CHANGED)
        consume(block)
        remaining -= len(block)
    if file.read(1):
        raise ValueError(_CHANGED)


def _serve(path, stream):
    identity = _snapshot_identity(path)
    # An input swapped for a FIFO or a symlink must not block or redirect a read.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as original:
        opened = os.fstat(original.fileno())
        if file_identity(opened) != identity:
            raise ValueError(_CHANGED)
        _guard_writer(original)
        if _snapshot_identity(path) != identity:
            raise ValueError(_CHANGED)
        original.seek(0)
        if original.read(16) != b"SQLite format 3\0":
            raise ValueError("Expected a closed SQLite database")
        print("ready", file=sys.stderr, flush=True)
        # Closing the pipe signals the end of the binary stream. The original
        # descriptor and its lock live until the caller finishes publishing.
        with os.fdopen(sys.stdout.fileno(), "wb") as output:
            if stream:
                _read_exact(original, opened.st_size, output.write)
        for request in sys.stdin.buffer:  # EOF releases the lock if the caller exits.
            digest = hashlib.sha256()
            _read_exact(original, opened.st_size, digest.update)
            if digest.hexdigest().encode("ascii") + b"\n" != request.removeprefix(b"readonly "):
                raise ValueError("Source checksum mismatch. " + _CHANGED)
            if _snapshot_identity(path) != identity:
                raise ValueError(_CHANGED)
            if request.startswith(b"readonly "):
                # Local day registration explicitly protects its verified restore.
                if os.name == "posix":
                    os.fchmod(original.fileno(), stat.S_IRUSR)
                    os.fsync(original.fileno())
                else:
                    path.chmod(stat.S_IRUSR)
                if file_identity(os.fstat(original.fileno())) != _snapshot_identity(path):
                    raise ValueError(_CHANGED)
            print("verified", file=sys.stderr, flush=True)


def _expect(reader, status):
    reply = reader.stderr.readline(8192).rstrip(b"\r\n")
    if reply != status:
        raise ValueError(reply.decode(errors="replace").strip() or "Snapshot reader exited unexpectedly")


def _serve_inode(directory, name, sqlite_file):
    # Retirement may rename the entry while this descriptor remains open.
    # Only this process ever opens a raw descriptor for the SQLite inode.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as original:
        info = os.fstat(original.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Refusing to retire a linked or non-regular file")
        if sqlite_file:
            _guard_writer(original)
            if original.read(16) != b"SQLite format 3\0":
                raise ValueError("Expected a standalone restored SQLite file")
        print(json.dumps(file_identity(info)), flush=True)
        for expected in sys.stdin.buffer:
            before = os.fstat(original.fileno())
            digest = hashlib.sha256()
            _read_exact(original, before.st_size, digest.update)
            after = os.fstat(original.fileno())
            if (file_identity(after) != file_identity(before) or after.st_nlink != 1
                    or digest.hexdigest().encode() + b"\n" != expected):
                raise ValueError("Retirement checksum or captured file changed")
            print(json.dumps(file_identity(after)), flush=True)


@contextmanager
def retirement_inode(directory, name, sqlite_file):
    args = [sys.executable, "-I", "-S", __file__, name, "inode", str(directory), str(int(sqlite_file))]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          pass_fds=(directory,)) as reader:
        def identity():
            line = reader.stdout.readline(8192)
            try:
                return tuple(json.loads(line))
            except (ValueError, TypeError):
                raise ValueError(line.decode(errors="replace").strip() or "Retirement reader exited") from None

        def verify(expected):
            os.write(reader.stdin.fileno(), expected.encode("ascii") + b"\n")
            return identity()

        try:
            yield identity(), verify
        except BaseException:
            reader.kill()
            raise


@contextmanager
def sealed_source(path, *, stream=True):
    """Optionally stream bytes and check a supplied digest while the guard is held."""
    # POSIX releases *every* process-owned record lock on an inode when any
    # descriptor for it closes. Only the isolated stdlib reader opens the raw file.
    identity = _snapshot_identity(path)
    mode = "stream" if stream else "verify"
    with subprocess.Popen([sys.executable, "-I", "-S", __file__, str(path), mode], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as reader:
        def confirm(digest, *, make_readonly=False):
            if _snapshot_identity(path) != identity:
                raise ValueError(_CHANGED)
            request = (b"readonly " if make_readonly else b"") + digest.hex().encode("ascii") + b"\n"
            try:
                os.write(reader.stdin.fileno(), request)
            except BrokenPipeError:
                pass  # The worker reports source and I/O failures on its control pipe.
            _expect(reader, b"verified")

        try:
            _expect(reader, b"ready")
            yield reader.stdout, confirm
        except BaseException:
            reader.kill()
            raise


if __name__ == "__main__":
    try:
        if sys.argv[2] == "inode":
            _serve_inode(int(sys.argv[3]), sys.argv[1], bool(int(sys.argv[4])))
        else:
            _serve(Path(sys.argv[1]), sys.argv[2] == "stream")
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr, flush=True)
        sys.exit(1)
