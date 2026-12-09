"""Check a passive conducted measurement against a separate, documented reference source."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from statistics import median

from tools.receiver_grid import STEP, windows
from tools.receiver_grid_report import ROLES, check, read_window
from tools.release.hardware_runs import utc


def number(value, name, nonnegative=False):
    check(type(value) in (int, float) and math.isfinite(value) and (not nonnegative or value >= 0), name)
    return value


def reference_result(run, reference_file):
    manifest = json.loads((run / 'run.json').read_bytes())
    check(manifest['receive_path'] == 'conducted-reference', 'requires a recorded conducted reference connection')
    data = reference_file.read_bytes()
    ref = json.loads(data)
    check(isinstance(ref['source'], str) and ref['source'].strip(), 'identify the independent reference source')
    hz = ref['frequency_hz']
    check(type(hz) is int and hz % STEP == 0, 'reference frequency must be on the physical grid')
    output_dbm = number(ref['source_output_dbm'], 'source output')
    first, last = (utc(ref['interval'][key]) for key in ('started_at','ended_at'))
    check(first < last, 'reference stability interval')
    check(set(ref['ports']) == set(ROLES), 'identify all three conducted paths')
    levels = {}
    for role in ROLES:
        port = ref['ports'][role]
        loss = number(port['loss_db'], 'measured loss of ' + role, True)
        uncertainty = number(port['reference_uncertainty_db'], 'reference uncertainty of ' + role, True)
        levels[role] = dict(expected_input_dbm=output_dbm-loss, reference_uncertainty_db=uncertainty)
    observed = {role: [] for role in ROLES}
    sessions = {}
    plan = windows(manifest['start_hz'], manifest['stop_hz'])
    check(manifest['schema'] == 1 and manifest['step_hz'] == STEP and manifest['windows'] == len(plan)
          and 0 <= manifest['captured_windows'] <= len(plan), 'invalid capture manifest')
    for n, (low, high) in enumerate(plan[:manifest['captured_windows']], 1):
        if not low <= hz <= high:
            continue
        folder = run / f'{n:04d}'
        grid = list(range(low, high+1, STEP))
        readings, _ = read_window(folder, grid, 'conducted-reference', manifest.get('rbw_hz',10_000))
        index = grid.index(hz)
        receipt = json.loads((folder/'capture.json').read_bytes())
        sessions[receipt['session_id']] = receipt['sha256']
        for role, items in readings.items():
            for reading in items:
                row = reading.raw
                if reading.start < first or reading.end > last or (role == 'ar' and row['frequency_hz'] != hz):
                    continue
                value = row['level'] if role == 'ar' else row['levels'][index]
                observed[role].append(dict(session_id=row['session_id'], stream_id=row['stream_id'], id=row['id'],
                                           interval=row['interval'], bin_index=None if role=='ar' else index,
                                           level=value, level_unit=row['level_unit']))
    for role, items in observed.items():
        check(bool(items), 'no qualified ' + role + ' measurement during the reference interval')
        value = median(r['level'] for r in items)
        if role == 'ar':
            levels[role]['median_s_meter_count'] = value
        else:
            levels[role].update(median_measured_dbm=value, level_error_db=value-levels[role]['expected_input_dbm'])
    return dict(frequency_hz=hz, reference=ref, reference_sha256=hashlib.sha256(data).hexdigest(),
                archives=sessions, instruments=levels, originals=observed)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('reference_json', type=Path)
    args = parser.parse_args()
    print(json.dumps(reference_result(args.run, args.reference_json), ensure_ascii=False, indent=2, allow_nan=False))
