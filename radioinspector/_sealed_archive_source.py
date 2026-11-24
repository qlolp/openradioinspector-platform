"""Stream an exact SQLite file without disturbing SQLite locks in the host process."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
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


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _snapshot_identity(path):
    info = regular_file(path)
    if info.st_nlink > 1:
        raise ValueError("SQLite hard links can hide journals under another name. Use a standalone recovery snapshot.")
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(path) + suffix):
            raise ValueError("SQLite sidecar present. Create a verified recovery backup, then pack its closed archive.sqlite.")
    return _identity(info)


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


def _serve(path):
    identity = _snapshot_identity(path)
    # An input swapped for a FIFO or a symlink must not block or redirect a read.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as original:
        opened = os.fstat(original.fileno())
        if _identity(opened) != identity:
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
            _read_exact(original, opened.st_size, output.write)
        expected = sys.stdin.buffer.readline(66)
        if not expected:
            return
        digest = hashlib.sha256()
        _read_exact(original, opened.st_size, digest.update)
        if digest.hexdigest().encode("ascii") + b"\n" != expected or _snapshot_identity(path) != identity:
            raise ValueError(_CHANGED)
        print("verified", file=sys.stderr, flush=True)
        sys.stdin.buffer.read(1)  # EOF also releases the lock if the caller exits.


def _expect(reader, status):
    reply = reader.stderr.readline(8192).rstrip(b"\r\n")
    if reply != status:
        raise ValueError(reply.decode(errors="replace").strip() or "Snapshot reader exited unexpectedly")


@contextmanager
def sealed_source(path):
    """Yield a binary stream and a final digest check while the source guard is held."""
    # POSIX releases *every* process-owned record lock on an inode when any
    # descriptor for it closes. Only the isolated stdlib reader opens the raw file.
    with subprocess.Popen([sys.executable, "-I", "-S", __file__, str(path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as reader:
        def confirm(digest):
            try:
                os.write(reader.stdin.fileno(), digest.hex().encode("ascii") + b"\n")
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
        _serve(Path(sys.argv[1]))
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr, flush=True)
        sys.exit(1)
