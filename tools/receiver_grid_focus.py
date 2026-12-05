"""Inspect an archived frequency with an independent RF Explorer survey and a held AR-DV1."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import quote, urlencode
from urllib.request import Request
from uuid import uuid4

from radioinspector.contracts import Sweep
from radioinspector.three_source_duty import verified_rf_explorer_receive, verified_tinysa_receive
from tools.receiver_grid import HIGH, LOW, STEP, Node, cancellation, run_lock, save, session
from tools.receiver_grid_compare import frequency_sample
from tools.receiver_grid_report import check
from tools.release.hardware_runs import receiver_identity, utc


def detail_operation(hz):
    if not LOW <= hz <= HIGH or hz % STEP:
        raise ValueError('Select a measured frequency on the common grid')
    if hz == HIGH:
        # scanraw excludes its upper endpoint. At the profile ceiling, sample the target directly.
        return 'acquire.zero', dict(start_hz=hz, points=100)
    start = min(max(LOW, hz - 50_000), HIGH - 100_000)
    return 'acquire.raw', dict(start_hz=start, stop_hz=start + 100_000, points=100)


def latest(node, path, stream, kind, predicate):
    collection = 'observations' if kind == 'ar' else 'sweeps'
    route = path + '/' + collection + '?' + urlencode(dict(stream_id=stream, limit=8))
    until = time.monotonic() + 35
    while time.monotonic() < until:
        rows = node.request(route)
        for row in sorted(rows, key=lambda r: utc(r['interval']['ended_at']), reverse=True):
            check(row['session_id'] == path.rsplit('/', 1)[1] and row['stream_id'] == stream,
                  'unexpected original in focus session')
            if predicate(row):
                return row
        time.sleep(0.2)
    raise TimeoutError('No matching archived ' + kind + ' measurement')


def narrow(node, path, stream, hz, output):
    op, params = detail_operation(hz)
    route = path + '/streams/' + stream + '/instrument'
    job = node.request(route + '/operations', dict(operation=op, parameters=params, request_id=uuid4().hex))
    job_path = route + '/operations/' + quote(job['operation_id'], safe='')
    until = time.monotonic() + 45
    while time.monotonic() < until:
        job = node.request(job_path)
        if job['state'] == 'succeeded':
            break
        check(job['state'] in ('queued', 'running'), 'tinySA detail failed: ' + str(job.get('error') or job['state']))
        time.sleep(0.15)
    else:
        node.request(job_path + '/cancel', {})
        raise TimeoutError('tinySA detail expired')
    item = job['result']['artifact']
    source = route + '/artifacts/' + quote(item['id'], safe='') + '/content'
    with node.open(Request(node.base + source), timeout=30) as response:
        raw = response.read(2_000_001)
    check(len(raw) <= 2_000_000 and hashlib.sha256(raw).hexdigest() == item['sha256'], 'invalid raw detail digest')
    (output / 'detail.json').write_bytes(raw)
    record = json.loads(raw)
    check(record['level_unit'] == 'dBm' and len(record['levels']) == params['points'], 'invalid tinySA detail')
    timestamps = {key: record[key] for key in ('started_at', 'ended_at')}
    check(utc(timestamps['started_at']) <= utc(timestamps['ended_at']), 'invalid detail interval')
    actual = record['frequencies_hz']
    check(len(actual) == params['points'], 'missing raw detail frequency grid')
    nearest = min(actual, key=lambda value: abs(value - hz))
    return dict(operation=op, parameters=params, artifact=item, interval=timestamps,
                closest_actual_hz=nearest, offset_hz=nearest - hz)


def focus(node, run, output, hz):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    with run_lock(output):
        return capture_focus(node, run, output, hz)


def capture_focus(node, run, output, hz):
    candidates = frequency_sample(run, hz)
    check(bool(candidates), 'frequency requires a committed three-source original')
    bounds, (_, target) = min(candidates.items())
    manifest = json.loads((run / 'run.json').read_bytes())
    old = json.loads((run / f"{target['window']:04d}" / 'session.json').read_bytes())
    ports = {s['id']: s['port'] for s in old['streams']}
    ports = [ports[old['id'] + '-' + role] for role in ('tiny', 'rf', 'ar')]
    sid = 'focus-' + uuid4().hex
    draft = session(sid, *bounds, ports, target['receive_path'], target['tiny_rbw_requested_hz'])
    draft['metadata']['receiver_focus'] = dict(frequency_hz=hz, original_session_id=target['session_id'])
    tiny, rf, ar = draft['streams']
    rf['settings'].update(start_hz=manifest['start_hz'], stop_hz=manifest['stop_hz'])
    ar['settings'].pop('fast_scan')
    anchor = bounds[0] if bounds[0] != hz else bounds[1]
    ar['settings'].update(frequency_hz=anchor, period_s=0.15)
    path = '/sessions/' + sid
    tuning = path + '/streams/' + ar['id'] + '/tune'
    save(output / 'session.json', draft)
    evidence = dict(frequency_hz=hz, original=target, anchor_hz=anchor, restored=False)
    save(output / 'focus.json', evidence)

    def receiver(frequency, after=None):
        return latest(node, path, ar['id'], 'ar', lambda r: r['frequency_hz'] == frequency
                      and r['mode'] == 'FM' and receiver_identity(r, True) == '2504A'
                      and (after is None or utc(r['interval']['started_at']) >= after))
    def analyzer(stream, qualified, after=None):
        return latest(node, path, stream['id'], 'sweep', lambda r: qualified(Sweep.from_dict(r))
                      and (after is None or utc(r['interval']['started_at']) >= after))
    def run_focus():
        node.request('/sessions', draft)
        restore = False
        restore_after = None
        try:
            node.request(path + '/start', {})
            for s in (rf, tiny, ar):
                node.request(path + '/streams/' + s['id'] + '/start', {})
            evidence['anchor_before'] = receiver(anchor)
            evidence['survey_before'] = analyzer(rf, verified_rf_explorer_receive)
            evidence['wide_before'] = analyzer(tiny, verified_tinysa_receive)
            restore_after = utc(evidence['anchor_before']['interval']['ended_at'])
            restore = True
            evidence['restore_required'] = True
            save(output / 'focus.json', evidence)
            node.request(tuning, dict(frequency_hz=hz, mode='FM'))
            evidence['held'] = receiver(hz)
            restore_after = utc(evidence['held']['interval']['ended_at'])
            try:
                evidence['detail'] = narrow(node, path, tiny['id'], hz, output)
                end = utc(evidence['detail']['interval']['ended_at'])
                evidence['survey_after'] = analyzer(rf, verified_rf_explorer_receive, end)
                evidence['held_after'] = receiver(hz, utc(evidence['survey_after']['interval']['ended_at']))
                restore_after = utc(evidence['held_after']['interval']['ended_at'])
            finally:
                # A raw operation switches ZS405 into its control profile. Reopen only
                # our tinySA worker and require a new original in the receive profile.
                tiny_path = path + '/streams/' + tiny['id']
                node.request(tiny_path + '/stop', {'mode': 'graceful'})
                until = time.monotonic() + 10
                while any(w['stream_id'] == tiny['id'] and w['alive'] for w in node.request(path + '/workers')):
                    if time.monotonic() >= until:
                        node.request(tiny_path + '/stop', {'mode': 'force'})
                        break
                    time.sleep(.1)
                end = utc(evidence['wide_before']['interval']['ended_at'])
                if 'detail' in evidence:
                    end = utc(evidence['detail']['interval']['ended_at'])
                node.request(tiny_path + '/start', {})
                evidence['wide_after'] = analyzer(tiny, verified_tinysa_receive, end)
                check(evidence['wide_before']['id'] != evidence['wide_after']['id']
                      and evidence['wide_before']['frequencies_hz'] == evidence['wide_after']['frequencies_hz'],
                      'tinySA survey grid changed after narrow capture')
                evidence['wide_restored'] = True
        finally:
            try:
                if restore:
                    node.request(tuning, dict(frequency_hz=anchor, mode='FM'))
                    evidence['anchor_after'] = receiver(anchor, restore_after)
                    check(evidence['anchor_before']['id'] != evidence['anchor_after']['id']
                          and utc(evidence['anchor_after']['interval']['started_at']) >
                          utc(evidence['anchor_before']['interval']['ended_at']), 'restoration needs a fresh RX observation')
                    evidence['receiver_restored'] = True
                    evidence['restored'] = evidence.get('wide_restored', False)
                    evidence['restore_required'] = not evidence['restored']
            finally:
                save(output / 'focus.json', evidence)
                node.request(path + '/stop', {})
                check(not any(w['alive'] for w in node.request(path + '/workers')), 'focus workers still active')
                node.export(path, sid, output / 'originals.ndjson')
        return sid

    from tools.receiver_grid_restore import guarded
    with guarded(node, ports[1], output) as usb:
        rf['settings']['expected_usb_identity'] = usb
        save(output / 'session.json', draft)
        return run_focus()


def recover(node, output):
    """Recover only the persisted, matching focus session after a controller interruption."""
    with run_lock(output):
        draft = json.loads((output / 'session.json').read_bytes())
        evidence = json.loads((output / 'focus.json').read_bytes())
        sid = draft['id']
        check(sid.startswith('focus-') and draft['metadata'].get('receiver_focus') == {
            'frequency_hz': evidence['frequency_hz'], 'original_session_id': evidence['original']['session_id']},
            'folder does not identify a focus session')
        path = '/sessions/' + sid
        stored = node.request(path)
        check(stored['id'] == sid and stored['metadata'] == draft['metadata'], 'focus archive differs')
        if stored['state'] == 'running':
            try:
                if evidence.get('restore_required'):
                    node.request(path + '/workers/stop', {'mode': 'graceful'})
                    until = time.monotonic() + 15
                    while any(w['alive'] for w in node.request(path + '/workers')):
                        if time.monotonic() >= until:
                            raise TimeoutError('Focus recovery could not release workers')
                        time.sleep(.1)
                    tiny, _, ar = draft['streams']
                    for stream in (tiny, ar):
                        node.request(path + '/streams/' + stream['id'] + '/start', {})
                    # Worker start timestamps and original intervals come from the same core clock.
                    starts = {w['stream_id']: utc(w['started_at']) for w in node.request(path + '/workers')
                              if w['alive']}
                    evidence['wide_after'] = latest(node, path, tiny['id'], 'tiny', lambda r:
                        utc(r['interval']['started_at']) >= starts[tiny['id']]
                        and verified_tinysa_receive(Sweep.from_dict(r)))
                    evidence['anchor_after'] = latest(node, path, ar['id'], 'ar', lambda r:
                        utc(r['interval']['started_at']) >= starts[ar['id']] and r['frequency_hz'] == evidence['anchor_hz']
                        and r['mode'] == 'FM' and receiver_identity(r, True) == '2504A')
                    evidence.update(restored=True, wide_restored=True, receiver_restored=True, restore_required=False)
            finally:
                save(output / 'focus.json', evidence)
                node.request(path + '/stop', {})
        check(not any(w['alive'] for w in node.request(path + '/workers')), 'focus still active')
        if not (output / 'originals.ndjson').exists():
            node.export(path, sid, output / 'originals.ndjson')
        profile = output / 'rf-profile.json'
        if profile.exists():
            from tools.receiver_grid_restore import restore
            restore(node, draft['streams'][1]['port'], profile)
        return dict(session_id=sid, restored=evidence['restored'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path, nargs='?')
    parser.add_argument('frequency_hz', type=int, nargs='?')
    parser.add_argument('--recover', action='store_true', help='Finish an interrupted owned focus session')
    parser.add_argument('--node', required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.recover:
        if args.run is not None or args.frequency_hz is not None:
            parser.error('--recover takes only --node and the original --output directory')
        print(json.dumps(recover(Node(args.node), args.output)))
    else:
        if args.run is None or args.frequency_hz is None:
            parser.error('provide the grid directory and a measured frequency')
        with cancellation():
            print(focus(Node(args.node), args.run, args.output, args.frequency_hz))
