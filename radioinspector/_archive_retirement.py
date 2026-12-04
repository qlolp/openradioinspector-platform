"""Retire a verified archive through pinned directories and an open file identity."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
import errno
import os
import stat
import sys

from ._sealed_archive_source import file_identity, retirement_inode


_CAPTURED = "captured"
_SIDECARS = ("-wal", "-shm", "-journal")


def _entry(directory, name):
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


@contextmanager
def _directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _private_lock(directory):
    import fcntl

    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Retirement requires a private, owner-controlled directory")
    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _same(info, other):
    return info is not None and other is not None and bool(info.st_ino) and os.path.samestat(info, other)


def _rename_noreplace(parent, name, target_dir, target):
    # Plain POSIX rename can silently overwrite an interrupted quarantine.
    libc = ctypes.CDLL(None, use_errno=True)
    operation = "renameatx_np" if sys.platform == "darwin" else "renameat2"
    rename = getattr(libc, operation, None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "Atomic no-replace retirement is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    flag = 4 if sys.platform == "darwin" else 1  # RENAME_EXCL / RENAME_NOREPLACE
    if rename(parent, os.fsencode(name), target_dir, os.fsencode(target), flag):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), name)


def _capture(parent, name, stage):
    _rename_noreplace(parent, name, stage, _CAPTURED)


def _remove_empty(parent, name, directory):
    if _same(_entry(parent, name), os.fstat(directory)):
        try:
            os.rmdir(name, dir_fd=parent)
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                raise
        else:
            os.fsync(parent)


def _no_sidecars(parent, name):
    if any(_entry(parent, name + suffix) is not None for suffix in _SIDECARS):
        raise ValueError("The local restore has SQLite sidecars")


def _restore_name(parent, name, stage, captured):
    current = _entry(stage, _CAPTURED)
    if not _same(current, captured):
        raise ValueError("Quarantine changed; files retained for recovery")
    public = _entry(parent, name)
    if public is None:
        _rename_noreplace(stage, _CAPTURED, parent, name)
        os.fsync(parent)
        os.fsync(stage)
        return
    # Older interrupted link-based restores can have both names. Remove just
    # the quarantine alias once the public name points at the very same inode.
    if not _same(_entry(parent, name), current) or not _same(_entry(stage, _CAPTURED), current):
        raise ValueError("Public name occupied; both files retained for recovery")
    os.unlink(_CAPTURED, dir_fd=stage)
    os.fsync(stage)


def _retire_posix(path, expected_sha, check_retained, sqlite_file, prune_parent, expected_parent):
    grandchild = path.parent.name
    name = path.name
    stage_name = ".retiring-" + expected_sha
    with ExitStack() as stack:
        grand = stack.enter_context(_directory(path.parent.parent))
        if _entry(grand, grandchild) is None and expected_parent is None:
            return 0
        parent = stack.enter_context(_directory(grandchild, grand))
        _private_lock(parent)
        bound_parent = os.fstat(parent)
        if expected_parent is not None and not _same(bound_parent, expected_parent):
            raise ValueError("Retirement directory changed")
        if _entry(parent, name) is None and _entry(parent, stage_name) is None:
            if prune_parent:
                _remove_empty(grand, grandchild, parent)
            return 0
        try:
            os.mkdir(stage_name, mode=0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
        stage = stack.enter_context(_directory(stage_name, parent))
        _private_lock(stage)
        try:
            public = _entry(parent, name)
            held = _entry(stage, _CAPTURED)
            if _same(public, held):
                if held.st_nlink != 2:
                    raise ValueError("Unexpected hard links in interrupted retirement")
                _restore_name(parent, name, stage, held)
                held = None
            if held is None and public is None:
                return 0
            if sqlite_file:
                _no_sidecars(parent, name)
                _no_sidecars(stage, _CAPTURED)
            source_dir, source_name = (stage, _CAPTURED) if held is not None else (parent, name)
            with retirement_inode(source_dir, source_name, sqlite_file) as (opened, verify):
                if held is None:
                    _capture(parent, name, stage)
                    held = _entry(stage, _CAPTURED)
                    os.fsync(stage)
                    os.fsync(parent)
                try:
                    if held is None or file_identity(held)[:4] != opened[:4]:
                        raise ValueError("A different file arrived during retirement")
                    proof = verify(expected_sha)
                    check_retained()
                    if (not _same(_entry(grand, grandchild), bound_parent)
                            or not _same(_entry(parent, stage_name), os.fstat(stage))):
                        raise ValueError("Retirement directory changed during verification")
                    if sqlite_file:
                        _no_sidecars(stage, _CAPTURED)
                        _no_sidecars(parent, name)
                    current = _entry(stage, _CAPTURED)
                    if current is None or current.st_nlink != 1 or file_identity(current) != proof:
                        raise ValueError("Captured file changed before retirement")
                    os.unlink(_CAPTURED, dir_fd=stage)
                except BaseException as error:
                    if held is not None:
                        try:
                            _restore_name(parent, name, stage, held)
                        except (OSError, ValueError) as restore_error:
                            raise ValueError(f"File retained at {stage_name}/{_CAPTURED} in the opened archive "
                                             f"directory after failed retirement: {error}") from restore_error
                    raise
                os.fsync(stage)
                return proof[2]
        finally:
            _remove_empty(parent, stage_name, stage)
            if prune_parent:
                _remove_empty(grand, grandchild, parent)


def retire_checked_file(path, expected_sha, check_retained, *, sqlite_file=False, prune_parent=False,
                        expected_parent=None):
    if os.name == "nt":
        from ._archive_retirement_windows import retire_windows
        return retire_windows(path, expected_sha, check_retained, sqlite_file, prune_parent, expected_parent)
    return _retire_posix(path, expected_sha, check_retained, sqlite_file, prune_parent, expected_parent)
