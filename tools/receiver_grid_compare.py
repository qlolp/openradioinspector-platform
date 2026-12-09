"""Compare one observed frequency across two controlled, archived window captures."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median

from tools.receiver_grid import BINS, STEP, windows
from tools.receiver_grid_report import ROLES, check, read_window, window_rows


def frequency_sample(run, hz):
    manifest = json.loads((run / 'run.json').read_bytes())
    plan = windows(manifest['start_hz'], manifest['stop_hz'])
    check(manifest['schema'] == 1 and manifest['step_hz'] == STEP and hz % STEP == 0, 'frequency or schema')
    # A final overlapping window is eligible only when its actual endpoints also match the repeat.
    result = {}
    for number, (low, high) in enumerate(plan[:manifest['captured_windows']], 1):
        if not low <= hz <= high:
            continue
        grid = list(range(low, high + 1, STEP))
        path = manifest['receive_path']
        rbw = manifest.get('rbw_hz', 10_000)
        folder = run / f'{number:04d}'
        draft = json.loads((folder / 'session.json').read_bytes())
        sources, excluded = read_window(folder, grid, path, rbw)
        index = grid.index(hz)
        point = next(p for p in window_rows(sources, grid) if p['frequency_hz'] == hz)
        check(set(point['sources']) == set(ROLES), 'repeat requires all three verified sources')
        stats = {}
        for role in ROLES[:2]:
            sweeps = sources[role]
            trace = [median(r.raw['levels'][j] for r in sweeps) for j in range(BINS)]
            neighbors = trace[max(0, index-8):index] + trace[index+1:index+9]
            stats[role] = dict(median_dbm=trace[index], local_excess_db=trace[index] - median(neighbors),
                               sweeps=len(sweeps), flat_sweeps=sum(len(set(r.raw['levels'])) == 1 for r in sweeps),
                               neighbor_bins=len(neighbors))
        streams = {s['id']: s for s in draft['streams']}
        parameters = {}
        for role in ROLES:
            original = streams[draft['id'] + '-' + role]
            settings = dict(original['settings'])
            # Compare the fixed setup separately from the position of the common window.
            if role == 'ar':
                scan = dict(settings['fast_scan'])
                check((scan.pop('start_hz'), scan.pop('stop_hz'), settings.pop('frequency_hz'))
                      == (low, high, low), 'receiver scan differs from declared window')
                settings['fast_scan'] = scan
            else:
                check((settings.pop('start_hz'), settings.pop('stop_hz')) == (low, high),
                      'analyzer span differs from declared window')
            if role == 'tiny':
                check(settings.pop('rbw_hz') == rbw, 'declared RBW differs from stream')
            parameters[role] = dict(port=original['port'], settings=settings)
        result[low, high] = (parameters, dict(session_id=draft['id'], window=number, receive_path=path,
            tiny_rbw_requested_hz=rbw, sha256=json.loads((folder / 'capture.json').read_bytes())['sha256'],
            excluded=dict(excluded), analyzers=stats, point=point))
    return result


def compare(first, repeat, hz, allow_window_shift=False):
    a = frequency_sample(first, hz)
    b = frequency_sample(repeat, hz)
    pairs = [(x, y) for x in a for y in b if x == y or allow_window_shift]
    check(bool(pairs), 'captures must share a completed window or an explicitly requested shift')
    first_bounds, repeat_bounds = min(pairs, key=lambda pair: (abs(pair[0][0] - pair[1][0]), pair))
    p, before = a[first_bounds]
    q, after = b[repeat_bounds]
    check(p == q, 'other port or receive settings changed')
    check(before['session_id'] != after['session_id'] and before['sha256'] != after['sha256'],
          'select two independent captures')
    changes = [k for k in ('receive_path', 'tiny_rbw_requested_hz') if before[k] != after[k]]
    if first_bounds != repeat_bounds:
        changes.append('window_position')
    check(len(changes) <= 1, 'change one declared variable at a time')
    difference = {role: after['analyzers'][role]['median_dbm'] - before['analyzers'][role]['median_dbm']
                  for role in ROLES[:2]}
    return dict(frequency_hz=hz, first_window_hz=first_bounds, repeat_window_hz=repeat_bounds, changed=changes, before=before, after=after,
                within_analyzer_delta_db=difference, origin='undetermined')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('first', type=Path)
    parser.add_argument('repeat', type=Path)
    parser.add_argument('frequency_hz', type=int)
    parser.add_argument('--allow-window-shift', action='store_true',
                        help='Compare a translated 112-point window at exactly the same frequency')
    args = parser.parse_args()
    print(json.dumps(compare(args.first, args.repeat, args.frequency_hz, args.allow_window_shift), indent=2, allow_nan=False))
