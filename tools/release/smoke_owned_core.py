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


# The Windows gate inherits the smoke harness's stdin. The parent assigns it
# to a private kernel Job before allowing it to launch the executable.
if sys.argv[1:2] == ["--_start-owned"]:
    if sys.stdin.buffer.readline() != b"go\n":
        raise SystemExit(2)
    raise SystemExit(subprocess.call(sys.argv[2:], stdin=sys.stdin))


def start_owned(command):
    job = None
    if sys.platform == "win32":
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from tests.run_release_checks import WindowsJob
        job = WindowsJob()
        # Assign the actual interpreter. A Windows venv redirector may spawn it before assignment.
        interpreter = getattr(sys, "_base_executable", None) or sys.executable
        command = [interpreter, "-I", str(Path(__file__).resolve()), "--_start-owned", *command]
    child = None
    try:
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if job is not None:
            job.assign(child)
            child.stdin.write(b"go\n")
            child.stdin.flush()
        return child, job
    except BaseException:
        if job is not None:
            job.close()
        if child is not None:
            child.kill()
            child.communicate()
        raise


def _stop_owned(child, job, timeout):
    if child.stdin is not None:
        try:
            child.stdin.close()
        except OSError:
            pass
        child.stdin = None
    try:
        return child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if job is None:
            child.kill()
        else:
            job.terminate()
        return child.communicate(timeout=timeout)


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('executable', type=Path)
args = parser.parse_args()
with tempfile.TemporaryDirectory(prefix='ori-frozen-core-') as directory:
    root = Path(directory)
    ready = root/'ready'
    child, job = start_owned([str(args.executable.resolve()), '--data-dir', directory,
        '--port', '0', '--ready-file', str(ready), '--stdin-lifeline'])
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
        output, error = _stop_owned(child, job, 30)
        if child.returncode != 0:
            raise RuntimeError(error.decode('utf-8',errors='replace'))
        if ready.exists() or not (root/'sessions.sqlite3').exists():
            raise RuntimeError('Frozen core did not clean readiness/preserve archive')
        print('Frozen owned core readiness, EOF shutdown and archive retention passed')
    finally:
        try:
            if child.poll() is None:
                _stop_owned(child, job, 10)
        finally:
            if job is not None:
                job.close()
