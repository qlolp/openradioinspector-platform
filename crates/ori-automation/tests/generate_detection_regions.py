"""Record Python outcomes for native automatic detection through research_rpc."""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from radioinspector.research_rpc import process_request  # noqa: E402

FIXTURE = ROOT / 'contracts/fixtures/native-detection-regions-v1.json'
START = '2026-11-11T12:00:00Z'


def sweep(hz=(100, 110, 130, 160, 200, 250), levels=(-90.0, -50.5, -40.25, -80.0, -45.0, -95.0), **changes):
    value = {'id': 'sweep-α', 'session_id': 'session-α', 'stream_id': 'spectrum',
             'interval': {'started_at': START, 'ended_at': '2026-11-11T12:00:00.5Z'},
             'frequencies_hz': list(hz), 'levels': list(levels), 'level_unit': 'dBm',
             'settings': {'adapter': 'synthetic'}}
    value.update(copy.deepcopy(changes))
    return value


def interval(started=START, ended='2026-11-11T12:00:01Z'):
    return sweep(interval={'started_at': started, 'ended_at': ended})


def case(name, source, threshold=-60.0, maximum=10):
    request = {'version': 1, 'request_id': 'oracle', 'operation': 'analysis',
               'method': 'automatic_detection_regions', 'sweep': source,
               'threshold_dbm': threshold, 'maximum': maximum}
    reply = process_request(json.dumps(request, ensure_ascii=False, allow_nan=False).encode('utf-8'))
    if reply['ok']:
        expected = {'result': reply['result']}
    else:
        error = reply['error']
        expected = {'error': {'status': error['http_status'], 'code': error['api_code'],
                              'message': error['api_message']}}
    return {'name': name, 'sweep': source, 'threshold_dbm': threshold, 'maximum': maximum,
            'expected': expected}


def cases():
    out = [case('basic', sweep()), case('basic-max-1', sweep(), maximum=1)]
    bare = sweep()
    del bare['settings']
    out += [
        case('no-settings', bare),
        case('extension', sweep(extension={'é': -0.0, 'big': 10 ** 400})),
        case('padded-id', sweep(id=' padded ')),
        case('whole-sweep', sweep(levels=[-10.0] * 6)),
        case('integer-levels', sweep(levels=[-90, -50, -50, -90, -60, -60]), -60),
        case('signed-zero-ties', sweep([1, 2, 3, 4, 5], [0.0, -1.0, -0.0, -1.0, 0.0]), -0.5),
        case('signed-zero-run', sweep([1, 2], [-0.0, 0.0]), 0.0),
        case('duplicate-ties', sweep([5, 5, 5, 5, 9], [-20.0, -90.0, -20.0, -20.0, -90.0])),
        case('duplicate-run-fallback', sweep([1, 5, 5, 7], [-90.0, -20.0, -30.0, -90.0])),
        case('u64-span', sweep([0, 2 ** 64 - 1], [-10.0, -20.0])),
        case('u64-neighbour', sweep([0, 2 ** 64 - 1], [-90.0, -20.0])),
        case('threshold-high', sweep(levels=[100.0, 99.0, 101.0, 0.0, 0.0, 0.0]), 100.0, 100),
        case('fractional-score', sweep([1, 2, 3], [-59.9, -90.1, -33.3]), -60.1),
        case('leap-day', interval('2024-02-29T23:59:59.999999Z', '2024-03-01T00:00:00Z')),
        case('year-bounds', interval('0001-01-01T00:00:00Z', '9999-12-31T23:59:59.999999Z')),
        case('equal-instants', interval('2026-11-11T12:00:00.100Z', '2026-11-11T12:00:00.1Z')),
    ]
    rng = random.Random(20261111)
    for index in range(12):
        hz, current = [], rng.randrange(0, 10 ** 9)
        for _ in range(40):
            current += rng.choice([0, 1, 250, 12_500, 100_000])
            hz.append(current)
        levels = [round(rng.uniform(-100, -20) * 2) / 2 for _ in hz]
        out.append(case(f'random-{index}', sweep(hz, levels), rng.choice([-70.0, -55.5, -40.0]),
                        rng.choice([1, 3, 10, 100])))

    out += [case('threshold-low', sweep(), -300.5), case('threshold-too-high', sweep(), 100.5),
            case('maximum-0', sweep(), maximum=0), case('maximum-101', sweep(), maximum=101),
            case('threshold-before-sweep', None, 200.0), case('sweep-null', None), case('sweep-list', [])]
    for key in sweep():
        if key != 'settings':
            missing = sweep()
            del missing[key]
            out.append(case(f'missing-{key}', missing))
    bad = {
        'id': ['', '  ', '\u001c', 7, None],
        'session_id': ['', ' s', 's\u3000', 1],
        'stream_id': [' ', 's\u001f', False],
        'level_unit': ['s_meter_count', 'dbm', ' dBm', None],
        'settings': [[], None, 'x'],
        'frequencies_hz': ['x', None, [], [1, 2], [6, 5, 4, 3, 2, 1], [True] * 6, [1.0] * 6,
                           ['1'] * 6, [-1] * 6, [2 ** 64] * 6, [None] * 6],
        'levels': [{}, [-1.0], [True] * 6, ['-1'] * 6, [None] * 6, [10 ** 400] * 6],
        'interval': [None, {}, {'started_at': START}],
    }
    for key, values in bad.items():
        for index, value in enumerate(values):
            out.append(case(f'bad-{key}-{index}', sweep(**{key: value})))
    for index, stamp in enumerate([
        None, 5, '', '2026-11-11', '2026-11-11 12:00:00Z', '2026-11-11T12:00:00+00:00',
        '2026-11-11T12:00:00z', '2026-11-11T12:00:00.Z', '2026-11-11T12:00:00.1234567Z',
        '2026-11-11T12:00:00Z\n', '2026-02-30T00:00:00Z', '2025-02-29T00:00:00Z',
        '0000-01-01T00:00:00Z', '2026-13-01T00:00:00Z', '2026-00-01T00:00:00Z',
        '2026-01-00T00:00:00Z', '2026-01-01T25:00:00Z', '2026-01-01T00:60:00Z',
        '2026-12-31T23:59:60Z', '٢٠٢٦-11-11T12:00:00Z',
    ]):
        out.append(case(f'bad-start-{index}', interval(stamp)))
    out += [case('bad-end', interval(ended='soon')),
            case('start-before-end-shape', interval('2026-02-30T00:00:00Z', 'soon')),
            case('reversed', interval('2026-11-11T12:00:00.000002Z', '2026-11-11T12:00:00.000001Z')),
            case('unit-before-grid', sweep(level_unit='x', frequencies_hz=[])),
            case('grid-before-interval', sweep(frequencies_hz=[], interval=None))]
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    options = parser.parse_args()
    lines = ',\n'.join(json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                       for item in cases())
    text = '{"fixture_version":1,"synthetic":true,"cases":[\n' + lines + '\n]}\n'
    if options.check:
        if FIXTURE.read_text(encoding='utf-8') != text:
            raise SystemExit(f'{FIXTURE.name} is stale')
        return
    FIXTURE.write_text(text, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    main()
