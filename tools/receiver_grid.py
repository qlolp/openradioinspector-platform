"""Coordinate three physical receive streams through the local ORI v1 API."""
from __future__ import annotations

import argparse
import hashlib
import shutil
import signal
from contextlib import contextmanager
import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

LOW, HIGH, STEP, BINS = 15_000_000, 800_000_000, 10_000, 112
PATHS = ('separate-antennas', 'shared-splitter', '50-ohm-loads', 'conducted-reference')


def windows(low=LOW, high=HIGH):
    if not LOW <= low < high <= HIGH or (low - LOW) % STEP or (high - LOW) % STEP:
        raise ValueError('Use endpoints on the common 10 kHz grid within 15–800 MHz')
    span = (BINS - 1) * STEP
    if high - low < span:
        raise ValueError('The RF Explorer needs a complete 112-point window')
    return [(min(start, high - span), min(start + span, high))
            for start in range(low, high + STEP, BINS * STEP)]


def session(sid, low, high, ports, path, rbw_hz=10_000):
    if path not in PATHS or rbw_hz not in (10_000, 30_000):
        raise ValueError('Unknown receive path or tinySA RBW')
    if len(ports) != 3 or len(set(ports)) != 3 or any(not p.strip() or '://' in p for p in ports):
        raise ValueError('Three distinct physical serial ports are required')
    bounds = dict(start_hz=low, stop_hz=high)
    port_by_role = dict(zip(('tiny', 'rf', 'ar'), ports))

    def stream(suffix, device, adapter, settings, role='spectrum_analyzer', unit='dBm'):
        return dict(id=sid + '-' + suffix, device=device, role=role, level_unit=unit,
                    port=port_by_role[suffix],
                    settings=dict(adapter=adapter, **settings))
    return dict(id=sid, name=f'{low}–{high} Hz', metadata=dict(receive_only=True,
                duty_plan='crosscheck', receiver_grid=dict(step_hz=STEP, receive_path=path)),
                streams=[
                    stream('tiny', 'tinySA Ultra', 'tinysa-serial', dict(**bounds, points=BINS,
                           rbw_hz=rbw_hz, period_s=0.05, receive_profile='tinysa-ultra-zs405-receive-v1')),
                    stream('rf', 'RF Explorer 3G Combo', 'rf-explorer-3g-serial', dict(**bounds,
                           survey_step_hz=STEP, detector='normal', period_s=0.05, baud=500000)),
                    stream('ar', 'AR-DV1', 'ardv1-serial', dict(frequency_hz=low,
                           receiver_profile='ardv1-monitor-v1', mode='FM', period_s=0,
                           monitoring_rx_readback=True, fast_scan=dict(**bounds, step_hz=STEP,
                           strategy='auto', settle_s=0.015)), 'receiver', 's_meter_count')])


class LocalOnly(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Node:
    def __init__(self, url):
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', '::1') or
                parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
            raise ValueError('Use the installed core loopback URL')
        self.base = url.rstrip('/') + '/api/v1'
        self.instrument_client = uuid4().hex
        self.open = build_opener(ProxyHandler({}), LocalOnly()).open

    def request(self, path, data=None):
        body = None if data is None else json.dumps(data).encode()
        headers = {'Content-Type': 'application/json'}
        if '/instrument/' in path:
            headers['X-Instrument-Client'] = self.instrument_client
        req = Request(self.base + path, data=body, headers=headers)
        try:
            with self.open(req, timeout=45) as response:
                return json.load(response)['data']
        except TimeoutError as exc:
            raise TimeoutError(f'Core request timed out at {path}') from exc
        except HTTPError as exc:
            raise RuntimeError(f'{path} returned {exc.code}: {exc.read(2048).decode(errors="replace")}') from exc

    def export(self, path, sid, dest, grid=None):
        counts = {'sweep': 0, 'observation': 0}
        seen = {sid + '-' + k: set() for k in ('tiny', 'rf', 'ar')}
        partial = dest.with_name(dest.name + '.' + uuid4().hex + '.partial')
        url = self.base + path + '/archive/export.ndjson'
        response = None
        last_error = None
        for attempt in range(5):
            try:
                response = self.open(url, timeout=90)
                break
            except HTTPError as exc:
                body = exc.read(2048).decode(errors='replace')
                last_error = RuntimeError(f'{path}/archive/export.ndjson returned {exc.code}: {body}')
                if exc.code not in (503, 429) or attempt == 4:
                    raise last_error from exc
                time.sleep(1.5 * (attempt + 1))
            except TimeoutError as exc:
                last_error = TimeoutError(f'Core request timed out at {path}/archive/export.ndjson')
                if attempt == 4:
                    raise last_error from exc
                time.sleep(1.5 * (attempt + 1))
        if response is None:
            raise last_error or RuntimeError(f'{path}/archive/export.ndjson failed')
        with response, partial.open('xb') as out:
            header = response.readline()
            meta = json.loads(header)
            if (meta.get('session_id'), meta.get('format'), meta.get('format_version')) != (
                    sid, 'openradioinspector-archive-ndjson', 1):
                raise ValueError('Unexpected archive export header')
            out.write(header)
            for line in response:
                row = json.loads(line)
                value = row['measurement']
                if value['session_id'] != sid:
                    raise ValueError('Export includes a foreign session')
                counts[row['kind']] += 1
                if grid is not None:
                    frequencies = seen[value['stream_id']]
                    if (value['stream_id'] in (sid + '-tiny', sid + '-rf') and row['kind'] == 'sweep'
                            and value['level_unit'] == 'dBm'
                            and value['settings'].get('simulated') is False
                            and value['frequencies_hz'] == grid and len(value['levels']) == len(grid)):
                        frequencies.update(grid)
                    elif (value['stream_id'] == sid + '-ar' and row['kind'] == 'observation'
                          and value['level_unit'] == 's_meter_count'
                          and value['metadata'].get('simulated') is False
                          and value['metadata'].get('observed_frequency_hz') == value['frequency_hz']):
                        frequencies.add(value['frequency_hz'])
                out.write(line)
            for kind, n in counts.items():
                if n != int(response.headers['X-Archive-' + kind.title() + 's']):
                    raise ValueError('Incomplete archive export')
        partial.rename(dest)
        return seen


def save(path, value):
    partial = path.with_suffix('.tmp')
    partial.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(partial, path)


def capture(node, folder, draft, timeout):
    """Start both analyzers first so the receiver never races their initial setup."""
    sid = draft['id']
    path = '/sessions/' + sid
    node.request('/sessions', draft)
    node.request(path + '/start', {})
    readings = []
    try:
        deadline = time.monotonic() + timeout
        for stream in draft['streams'][:2]:
            node.request(path + '/streams/' + stream['id'] + '/start', {})
        receiver = draft['streams'][2]['id']
        receiver_started = False
        while time.monotonic() < deadline:
            readings = node.request(path + '/workers')
            if any(row.get('last_error') for row in readings):
                raise RuntimeError(str([(r['device'], r['last_error']) for r in readings if r.get('last_error')]))
            analyzers = [r for r in readings if r['stream_id'] != receiver]
            if len(analyzers) == 2 and all(r['measurements'] for r in analyzers) and not receiver_started:
                node.request(path + '/streams/' + receiver + '/start', {})
                receiver_started = True
            if any(r['stream_id'] == receiver and r['measurements'] >= BINS and not r['alive'] for r in readings):
                break
            time.sleep(0.2)
        else:
            raise TimeoutError(f'Window timed out after {timeout} seconds')
    finally:
        save(folder / 'workers.json', readings)
        try:
            node.request(path + '/workers/stop', {'mode': 'graceful'})
            started = time.monotonic()
            while True:
                pending = [r for r in node.request(path + '/workers') if r['alive']]
                if not pending:
                    break
                elapsed = time.monotonic() - started
                if elapsed >= 15:
                    save(folder / 'shutdown.json', {
                        'graceful_timeout': True,
                        'elapsed_ms': round(elapsed * 1000),
                        'pending': [
                            dict(device=r.get('device'), state=r.get('state'), stopping=r.get('stopping'),
                                 measurements=r.get('measurements'), has_error=bool(r.get('last_error')))
                            for r in pending],
                    })
                    break
                time.sleep(0.1)
        finally:
            node.request(path + '/stop', {})
            if any(r['alive'] for r in node.request(path + '/workers')):
                raise RuntimeError('Session stop left an active receiver')
            # Let archive checkpoint / QoS release before opening a live export cursor.
            time.sleep(1.5)
            settings = draft['streams'][0]['settings']
            grid = list(range(settings['start_hz'], settings['stop_hz'] + 1, STEP))
            seen = node.export(path, sid, folder / 'originals.ndjson', grid)
    expected = set(grid)
    if any(frequencies != expected for frequencies in seen.values()):
        raise RuntimeError('Archived sources do not cover the requested frequency window')


@contextmanager
def run_lock(output):
    # The OS releases the advisory lock if a controller exits between windows.
    with (output / 'controller.lock').open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            if not handle.tell():
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def stored_session(node, draft, *, allow_missing):
    path = '/sessions/' + draft['id']
    try:
        stored = node.request(path)
    except RuntimeError as exc:
        if allow_missing and str(exc).startswith(f'{path} returned 404:'):
            return None
        raise
    if stored['id'] != draft['id'] or stored['metadata'] != draft['metadata']:
        raise ValueError('Session belongs to a different archive')
    return stored


def close_interrupted(node, folder, draft):
    stored = stored_session(node, draft, allow_missing=True)
    if stored is None:
        return
    path = '/sessions/' + draft['id']
    if stored['state'] == 'running':
        node.request(path + '/stop', {})
    if not any((folder / name).exists() for name in ('originals.ndjson', 'recovered.ndjson')):
        node.export(path, draft['id'], folder / 'recovered.ndjson')


def configuration(args, plan, ports):
    if args.timeout < 1:
        raise ValueError('Window timeout must be positive')
    return dict(schema=1, start_hz=args.start_hz, stop_hz=args.stop_hz, step_hz=STEP,
                windows=len(plan), receive_path=args.receive_path, ports=ports, rbw_hz=args.rbw_hz)


def resume_manifest(args, node, plan, ports):
    """Only local reads and GETs here. Do not stop workers or touch a profile yet."""
    manifest = json.loads((args.output / 'run.json').read_bytes())
    manifest.setdefault('rbw_hz', 10_000)
    if any(manifest.get(k) != v for k, v in configuration(args, plan, ports).items()):
        raise ValueError('Stored grid or receiver configuration differs from this request')
    completed = manifest['captured_windows']
    if type(completed) is not int or not 0 <= completed <= len(plan):
        raise ValueError('Invalid number of committed windows')
    for index in range(1, completed + 1):
        folder = args.output / f'{index:04d}'
        receipt = json.loads((folder / 'capture.json').read_bytes())
        draft = json.loads((folder / 'session.json').read_bytes())
        if (hashlib.sha256((folder / 'originals.ndjson').read_bytes()).hexdigest() != receipt['sha256']
                or receipt['session_id'] != draft['id']):
            raise ValueError(f'Archive digest mismatch in {folder}')
    # The same URL can serve a different archive. Before the first commit,
    # use the interrupted session, or require the very same core instance.
    last = args.output / f'{max(1, completed):04d}' / 'session.json'
    if completed or last.exists():
        draft = json.loads(last.read_bytes())
        # capture_remaining writes the draft before capture creates the session.
        if stored_session(node, draft, allow_missing=completed == 0) is not None:
            return manifest
    if not manifest.get('runtime') or node.request('/health').get('runtime_instance_id') != manifest['runtime']:
        raise ValueError('Cannot verify the original archive before the first window')
    return manifest


def acquire(args, node, plan, ports):
    if args.resume:
        manifest = resume_manifest(args, node, plan, ports)
    else:
        manifest = dict(configuration(args, plan, ports), run_id=uuid4().hex, captured_windows=0,
                        runtime=node.request('/health').get('runtime_instance_id'))
        save(args.output / 'run.json', manifest)
    capture_remaining(args, node, plan, ports, manifest)


def capture_remaining(args, node, plan, ports, manifest):
    manifest_path = args.output / 'run.json'
    for i in range(manifest['captured_windows'], len(plan)):
        low, high = plan[i]
        folder = args.output / f'{i+1:04d}'
        if shutil.disk_usage(args.output).free < 1024 ** 3:
            raise OSError('Less than 1 GiB free for archive and recovery')
        for attempt in range(3):
            if folder.exists():
                previous = folder / 'session.json'
                if previous.exists():
                    close_interrupted(node, folder, json.loads(previous.read_bytes()))
                folder.rename(args.output / (folder.name + '-partial-' + uuid4().hex))
            folder.mkdir(mode=0o700)
            draft = session(f'grid-{uuid4().hex}-{i+1}', low, high, ports, args.receive_path, args.rbw_hz)
            if getattr(args, 'rf_identity', None):
                draft['streams'][1]['settings']['expected_usb_identity'] = args.rf_identity
            save(folder / 'session.json', draft)
            try:
                capture(node, folder, draft, args.timeout)
                break
            except (TimeoutError, RuntimeError) as exc:
                save(folder / 'failure.json', {'error': str(exc)})
                transient = ('unread bytes before command', 'Window timed out', 'Core request timed out',
                             'instrument I/O deadline exceeded', 'После запроса конфигурации C0',
                             'returned 503', 'archive_export_busy', 'acquisition_pressure',
                             'archive_queue_full')
                if attempt == 2 or not any(msg in str(exc) for msg in transient):
                    raise
                time.sleep(2)
        digest = hashlib.sha256((folder / 'originals.ndjson').read_bytes()).hexdigest()
        save(folder / 'capture.json', dict(sha256=digest, session_id=draft['id']))
        manifest['captured_windows'] = i + 1
        save(manifest_path, manifest)
        print(f'{i+1}/{len(plan)} {low}–{high} Hz', flush=True)
        # Let the native archive checkpoint thread run with all serial workers idle.
        if i + 1 < len(plan):
            time.sleep(1.2)


@contextmanager
def cancellation():
    # SIGINT already raises KeyboardInterrupt. SIGTERM must take the same
    # finally path so an operator stop still attempts the saved RF profile.
    def stop(_signal, _frame):
        raise KeyboardInterrupt('Receiver check cancelled')
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--node', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--tiny-port', required=True)
    parser.add_argument('--rf-port', required=True)
    parser.add_argument('--ar-port', required=True)
    parser.add_argument('--receive-path', required=True, choices=PATHS)
    parser.add_argument('--start-hz', type=int, default=LOW)
    parser.add_argument('--stop-hz', type=int, default=HIGH)
    parser.add_argument('--rbw-hz', type=int, choices=(10_000, 30_000), default=10_000)
    parser.add_argument('--timeout', type=int, default=90)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--resume', action='store_true')
    mode.add_argument('--restore-only', action='store_true', help='Recover the saved RF profile without acquiring')
    args = parser.parse_args()
    plan = windows(args.start_hz, args.stop_hz)
    node = Node(args.node)
    ports = [args.tiny_port, args.rf_port, args.ar_port]
    if not (args.resume or args.restore_only):
        args.output.mkdir(mode=0o700, parents=True)
    with run_lock(args.output), cancellation():
        from tools.receiver_grid_restore import guarded, restore
        resume = resume_manifest(args, node, plan, ports) if args.resume else None
        if resume and resume['captured_windows'] == len(plan):
            profile = json.loads((args.output / 'rf-profile.json').read_bytes())
            if (profile.get('restored') is True and profile.get('port') == args.rf_port
                    and profile['before']['profile'] == profile['after']['profile']):
                print('All windows already captured and RF profile restored', flush=True)
                return
        if args.resume or args.restore_only:
            # Release interrupted sessions before opening the restore worker.
            for folder in args.output.glob('[0-9][0-9][0-9][0-9]'):
                previous = folder / 'session.json'
                if previous.exists() and not (folder / 'capture.json').exists():
                    close_interrupted(node, folder, json.loads(previous.read_bytes()))
        if args.restore_only:
            restore(node, args.rf_port, args.output / 'rf-profile.json')
            return
        with guarded(node, args.rf_port, args.output) as args.rf_identity:
            if resume is not None:
                capture_remaining(args, node, plan, ports, resume)
            else:
                acquire(args, node, plan, ports)


if __name__ == '__main__':
    main()
