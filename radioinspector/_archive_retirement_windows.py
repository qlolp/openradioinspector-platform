"""Windows archive retirement using no-delete-sharing directories and one file HANDLE."""
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import msvcrt
import os
import stat

from ._sealed_archive_source import _guard_writer, _read_exact, file_identity


_api = ctypes.WinDLL("kernel32", use_last_error=True)
_api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_api.CreateFileW.restype = wintypes.HANDLE
_api.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
_api.SetFileInformationByHandle.restype = wintypes.BOOL
_api.CloseHandle.argtypes = [wintypes.HANDLE]
_api.CloseHandle.restype = wintypes.BOOL
_DELETE = 0x10000
_LIST_DIRECTORY = 0x1
_READ_ATTRIBUTES = 0x80
_WRITE_ATTRIBUTES = 0x100
_READ = 0x80000000


def _open(path, access, share, *, directory=False):
    flags = 0x00200000 | (0x02000000 if directory else 0)  # OPEN_REPARSE_POINT, BACKUP_SEMANTICS
    handle = _api.CreateFileW(str(path), access, share, None, 3, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


@contextmanager
def _pin_directory(path, *, deletable=False):
    # Metadata-only opens are exempt from normal Windows share checks. Listing
    # access and omission of FILE_SHARE_DELETE pin the component through close.
    handle = _open(path, _LIST_DIRECTORY | _READ_ATTRIBUTES | (_DELETE if deletable else 0), 3, directory=True)
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Expected an unlinked retirement directory")
        yield handle
    finally:
        _api.CloseHandle(handle)


class _RenameInfo(ctypes.Structure):
    _fields_ = [("flags", wintypes.DWORD), ("root", wintypes.HANDLE), ("length", wintypes.DWORD),
                ("filename", wintypes.WCHAR * 1)]


def _set_info(handle, kind, value):
    if not _api.SetFileInformationByHandle(handle, kind, ctypes.byref(value), ctypes.sizeof(value)):
        raise ctypes.WinError(ctypes.get_last_error())


def _rename(handle, path):
    # FileRenameInfo with ReplaceIfExists=FALSE renames exactly this HANDLE.
    name = str(path).encode("utf-16-le")
    buffer = ctypes.create_string_buffer(max(ctypes.sizeof(_RenameInfo), _RenameInfo.filename.offset + len(name) + 2))
    _RenameInfo.from_buffer(buffer).length = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + _RenameInfo.filename.offset, name, len(name))
    _set_info(handle, 3, buffer)


def _dispose(handle, readonly=False):
    if readonly:
        # FileDispositionInfoEx supports read-only files on current NTFS. A
        # filesystem that cannot honor this request retains the protected object.
        _set_info(handle, 21, wintypes.DWORD(0x11))  # DELETE | IGNORE_READONLY_ATTRIBUTE
    else:
        _set_info(handle, 4, ctypes.c_ubyte(1))  # FileDispositionInfo.DeleteFile


def _dispose_empty(handle, directory):
    with os.scandir(directory) as entries:
        if next(entries, None) is not None:
            return
    try:
        _dispose(handle)
    except OSError as error:
        if error.winerror != 145:  # ERROR_DIR_NOT_EMPTY
            raise


def _sidecars(path):
    return any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))


@contextmanager
def _locked_file(path):
    access = _READ | _DELETE
    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
        access |= _WRITE_ATTRIBUTES
    handle = _open(path, access, 1)  # Deny concurrent writing, replacement and deletion.
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _api.CloseHandle(handle)
        raise
    with os.fdopen(descriptor, "rb") as file:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Refusing to retire a linked or non-regular file")
        yield file, handle, info


def _verify(file, expected):
    before = os.fstat(file.fileno())
    digest = hashlib.sha256()
    _read_exact(file, before.st_size, digest.update)
    if digest.hexdigest() != expected or file_identity(os.fstat(file.fileno())) != file_identity(before):
        raise ValueError("Retirement checksum or captured file changed")
    return before


def _reconcile_alias(path, captured, expected, sqlite_file):
    # A prior link-based rollback might have stopped with both names durable.
    if not os.path.lexists(path):
        return
    public, held = path.lstat(), captured.lstat()
    if not public.st_ino or not held.st_ino:
        raise ValueError("The filesystem cannot identify both retirement entries")
    if not os.path.samestat(public, held):
        return
    with _locked_file(captured) as (file, handle, info):
        if info.st_nlink != 2 or not os.path.samestat(info, path.lstat()):
            raise ValueError("Unexpected hard links in interrupted retirement")
        if sqlite_file:
            _guard_writer(file)
        _verify(file, expected)
        _dispose(handle, bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY))


def retire_windows(path, expected_sha, check_retained, sqlite_file, prune_parent, expected_parent):
    stage = path.parent / (".retiring-" + expected_sha)
    captured = stage / "captured"
    with ExitStack() as stack:
        for parent in reversed(path.parent.parents):
            stack.enter_context(_pin_directory(parent))
        if not os.path.lexists(path.parent) and expected_parent is None:
            return 0
        parent_handle = stack.enter_context(_pin_directory(path.parent, deletable=prune_parent))
        metadata = path.parent.lstat()
        if expected_parent is not None and (not metadata.st_ino or not os.path.samestat(metadata, expected_parent)):
            raise ValueError("Retirement directory changed")
        if not os.path.lexists(path) and not os.path.lexists(stage):
            if prune_parent:
                _dispose_empty(parent_handle, path.parent)
            return 0
        stage.mkdir(mode=0o700, exist_ok=True)
        with _pin_directory(stage, deletable=True) as stage_handle:
            try:
                if sqlite_file and (_sidecars(path) or _sidecars(captured)):
                    raise ValueError("The local restore has SQLite sidecars")
                if os.path.lexists(captured):
                    _reconcile_alias(path, captured, expected_sha, sqlite_file)
                existing = os.path.lexists(captured)
                source = captured if existing else path
                if not os.path.lexists(source):
                    return 0
                with _locked_file(source) as (file, handle, info):
                    if info.st_nlink != 1:
                        raise ValueError("Refusing to retire a multiply linked file")
                    if sqlite_file:
                        _guard_writer(file)
                    if not existing:
                        _rename(handle, captured)
                    try:
                        before = _verify(file, expected_sha)
                        check_retained()
                        if file_identity(os.fstat(file.fileno())) != file_identity(before):
                            raise ValueError("Captured file changed before retirement")
                        if sqlite_file and (_sidecars(path) or _sidecars(captured)):
                            raise ValueError("The local restore has SQLite sidecars")
                        _dispose(handle, bool(before.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY))
                    except BaseException as error:
                        try:
                            _rename(handle, path)
                        except OSError as restore_error:
                            raise ValueError(f"File retained for recovery at {captured}: {error}") from restore_error
                        raise
                size = before.st_size
            finally:
                _dispose_empty(stage_handle, stage)
        if prune_parent:
            _dispose_empty(parent_handle, path.parent)
        return size
