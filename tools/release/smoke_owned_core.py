#!/usr/bin/env python3
"""Exercise a built core executable with private data and a parent EOF lifeline."""
import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def reject_nonfinite(value):
    raise ValueError(f'Invalid JSON number {value}')


def _windows_descendants(root_pid):
    """PIDs in the CreateProcess tree of root_pid, children first, excluding the root."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD),
                    ("pid", wintypes.DWORD), ("heap", ctypes.POINTER(ctypes.c_ulong)),
                    ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("pri", wintypes.LONG),
                    ("flags", wintypes.DWORD), ("file", ctypes.c_wchar * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32FirstW.restype = wintypes.BOOL
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (0, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = Entry(); entry.size = ctypes.sizeof(Entry)
        if not kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        parents = {}
        while True:
            parents[entry.pid] = entry.parent
            if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel.CloseHandle(snapshot)
    children = []
    def walk(pid):
        for child, parent in list(parents.items()):
            if parent == pid and child not in children and child != root_pid:
                walk(child)
                children.append(child)
    walk(root_pid)
    return children


def _windows_pid_running(pid):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0x00000102  # WAIT_TIMEOUT
    finally:
        kernel.CloseHandle(handle)


def _terminate_windows_pids(pids):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    for target in pids:
        if not _windows_pid_running(target):
            continue
        handle = kernel.OpenProcess(0x0001, False, target)  # PROCESS_TERMINATE
        if not handle:
            continue
        try:
            kernel.TerminateProcess(handle, 1)
        finally:
            kernel.CloseHandle(handle)


def _stop_owned(child, timeout):
    """EOF the lifeline first; if a Windows .cmd wrapper remains, reap its tree.

    Snapshot the tree while the wrapper is still the parent. Killing only the
    .cmd process leaves the Python child inside the outer release Job.
    """
    tree = _windows_descendants(child.pid) if sys.platform == "win32" else []
    if child.stdin is not None:
        try:
            child.stdin.close()
        except OSError:
            pass
        child.stdin = None
    try:
        output = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        output = None
    if sys.platform == "win32":
        still = [pid for pid in tree if _windows_pid_running(pid)]
        if output is None or child.poll() is None or still:
            _terminate_windows_pids([*still, child.pid])
            output = child.communicate(timeout=timeout)
        return output
    if output is None:
        if child.poll() is None:
            child.kill()
        output = child.communicate(timeout=timeout)
    return output


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('executable', type=Path)
args = parser.parse_args()
with tempfile.TemporaryDirectory(prefix='ori-frozen-core-') as directory:
    root = Path(directory)
    ready = root/'ready'
    child = subprocess.Popen([str(args.executable.resolve()), '--data-dir', directory,
        '--port', '0', '--ready-file', str(ready), '--stdin-lifeline'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic()+30
        while not ready.exists() and child.poll() is None and time.monotonic()<deadline:
            time.sleep(.05)
        if not ready.exists():
            raise RuntimeError('Frozen core did not confirm startup')
        url = ready.read_text().strip()
        address = re.fullmatch(r'http://127\.0\.0\.1:([1-9][0-9]{0,4})', url)
        if address is None or int(address[1]) > 65535:
            raise RuntimeError('Frozen readiness must be owned loopback')
        connection = HTTPConnection('127.0.0.1', int(address[1]), timeout=5)
        try:
            connection.request('GET','/api/v1/health')
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f'Frozen core health returned HTTP {response.status}')
            try:
                status = json.loads(response.read(), parse_constant=reject_nonfinite)['data']['status']
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError('Frozen core returned an invalid health response') from exc
            if status != 'ok':
                raise RuntimeError('Frozen core did not report healthy status')
        finally:
            connection.close()
        output, error = _stop_owned(child, 30)
        if child.returncode != 0:
            raise RuntimeError(error.decode('utf-8',errors='replace'))
        if ready.exists() or not (root/'sessions.sqlite3').exists():
            raise RuntimeError('Frozen core did not clean readiness/preserve archive')
        print('Frozen owned core readiness, EOF shutdown and archive retention passed')
    finally:
        if child.poll() is None:
            _stop_owned(child, 10)
        elif sys.platform == "win32":
            _terminate_windows_pids(_windows_descendants(child.pid))
