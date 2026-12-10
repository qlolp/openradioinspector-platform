"""Generate deterministic observation-limits parity evidence from the actual Python kernel.

Run from any cwd with the repository's supported Python interpreter:
    python crates/ori-monitoring/tests/generate_observation_fixtures.py
The fixture contains authored synthetic intervals, never private/captured
measurements. Rust tests in tests/observation_parity.rs compare the native
ports with the recorded Python oracle outputs.
"""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from radioinspector.observation_conclusion import build_conclusion, threshold_value
from radioinspector.sweep_intercept import summarize_intercept_micros
from radioinspector.contracts import parse_time
from datetime import datetime, timedelta, timezone

BASE = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


def stamp(seconds: float, micros: int = 0) -> str:
    moment = BASE + timedelta(seconds=seconds, microseconds=micros)
    text = moment.strftime('%Y-%m-%dT%H:%M:%S')
    if moment.microsecond:
        text += f'.{moment.microsecond:06d}'
    return text + 'Z'


def sweep_item(index: int, levels, *, started: float, ended: float, micros: int = 0):
    return {
        'id': f'sweep-{index}',
        'started_at': stamp(started, micros),
        'ended_at': stamp(ended, micros),
        'levels': copy.deepcopy(levels),
        'settings': {'adapter': 'synthetic', 'rbw_hz': 10000, 'sequence': index},
    }


def relative(items):
    first = parse_time(items[0]['started_at'])
    starts = [(parse_time(item['started_at']) - first) // timedelta(microseconds=1) for item in items]
    ends = [(parse_time(item['ended_at']) - first) // timedelta(microseconds=1) for item in items]
    return starts, ends


def intercept_case(name, starts, ends, durations):
    expected = summarize_intercept_micros(copy.deepcopy(starts), copy.deepcopy(ends), copy.deepcopy(durations))
    return {'name': name, 'starts_us': starts, 'ends_us': ends,
            'durations_seconds': durations, 'expected': expected}


def python_window(items, frequencies, durations, *, requested, missing, complete):
    """The Python kernel shape: items carry a nested interval object."""
    nested = []
    for item in items:
        entry = {key: copy.deepcopy(value) for key, value in item.items() if key not in ('started_at', 'ended_at')}
        entry['interval'] = {'started_at': item['started_at'], 'ended_at': item['ended_at']}
        nested.append(entry)
    window = {
        'session_id': 'synthetic-session', 'stream_id': 'analyzer/α', 'anchor_id': items[-1]['id'],
        'level_unit': 'dBm', 'frequencies_hz': copy.deepcopy(frequencies),
        'requested': {'before': requested[0], 'after': requested[1]},
        'missing': {'before': missing[0], 'after': missing[1]},
        'complete': complete, 'points': len(frequencies), 'items': nested,
    }
    window['durations_seconds'] = copy.deepcopy(durations)
    starts, ends = relative(items)
    window['intercept'] = summarize_intercept_micros(starts, ends, window['durations_seconds'])
    return window


def window_case(name, items, frequencies, durations, threshold, *, requested=(0, 0), missing=(0, 0),
                complete=True):
    record = {'name': name, 'durations_seconds': copy.deepcopy(durations),
              'input': {'session_id': 'synthetic-session', 'stream_id': 'analyzer/α',
                        'anchor_id': items[-1]['id'], 'level_unit': 'dBm',
                        'frequencies_hz': copy.deepcopy(frequencies),
                        'requested': {'before': requested[0], 'after': requested[1]},
                        'missing': {'before': missing[0], 'after': missing[1]},
                        'complete': complete, 'items': copy.deepcopy(items)}}
    if threshold is not None:
        record['threshold_dbm'] = threshold
    try:
        window = python_window(items, frequencies, durations, requested=requested, missing=missing, complete=complete)
        record['expected_conclusion'] = build_conclusion(window, threshold_value(threshold))
    except ValueError as exc:
        record['expected_error'] = str(exc)
    return record


def fixture_json(value, depth=0):
    """Keep scalar vectors compact while leaving conclusion records reviewable."""
    if isinstance(value, dict):
        prefix = ' ' * (depth + 2)
        return ('{\n' + ',\n'.join(prefix + json.dumps(key, ensure_ascii=True) + ': ' + fixture_json(item, depth + 2)
                                    for key, item in value.items()) + '\n' + ' ' * depth + '}') if value else '{}'
    if isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value):
        return '[\n' + ',\n'.join(' ' * (depth + 2) + fixture_json(item, depth + 2) for item in value) + '\n' + ' ' * depth + ']'
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def main() -> None:
    # Regular cycles of 1 s with half-second sweeps; a pause cycle of 21 s in the middle.
    starts = [n * 1_000_000 for n in range(7)] + [1_000_000 * (n + 20) for n in range(7, 12)]
    ends = [s + 500_000 for s in starts]
    intercept_cases = [intercept_case('regular_and_paused_cycles', starts, ends, [1.0, 1.0 / 3.0, 21.5])]

    intercept_cases.append(intercept_case('overlapping_sweeps_non_whole_dyadic_durations',
                                          [0, 1_000_000, 4_000_000], [3_000_000, 1_500_000, 4_500_000],
                                          [1e-9, 0.1, 1.0 / 7.0, 0.5, 2.5]))
    intercept_cases.append(intercept_case('single_sweep_zero_cycle', [0], [500_000], [0.5]))
    intercept_cases.append(intercept_case('zero_cycle_repeated_start', [0, 0], [100_000, 100_000], [0.1]))
    # Long spans exercise the exact big-integer ratio path.
    intercept_cases.append(intercept_case('long_cycle_exact_ratio',
                                          [0, 100_000_000_000], [50_000_000_000, 150_000_000_000],
                                          [1.0, 86400.0]))
    # Duration near the whole-microsecond tolerance boundary.
    intercept_cases.append(intercept_case('sub_microsecond_durations', [0, 1_000_000, 2_000_000],
                                          [500_000, 1_500_000, 2_500_000],
                                          [0.0000005, 0.0000004999999999997, 0.00000025]))
    # Unordered window is refused by both kernels with the same fail-closed text.
    refused = 'Свипы окна должны быть упорядочены по времени начала с корректными интервалами'
    intercept_cases.append({'name': 'unordered_window_is_refused', 'starts_us': [10, 5],
                            'ends_us': [20, 25], 'durations_seconds': [1.0],
                            'expected_error': refused})
    intercept_cases.append({'name': 'negative_length_is_refused', 'starts_us': [0],
                            'ends_us': [-1], 'durations_seconds': [1.0],
                            'expected_error': refused})

    frequencies = [100_000_000, 100_100_000, 100_200_000, 100_300_000, 100_400_000]
    quiet = [-100.0] * 5
    golden = []
    for index in range(4):
        levels = list(quiet)
        levels[1] = -71.0
        if index == 2:
            levels[0], levels[2] = -86.25, -89.5
        golden.append(sweep_item(index + 1, levels, started=4.0 * index, ended=4.0 * index + 0.5))
    conclusion_cases = [
        window_case('golden_window_with_threshold', golden, frequencies,
                    [0.125, 1.0, 2.5, 5.0], -75.0),
        window_case('golden_window_without_threshold', golden, frequencies,
                    [0.125, 1.0, 2.5, 5.0], None),
        window_case('incomplete_window_reports_missing_counts', golden, frequencies,
                    [1.0], -90.0, requested=(3, 3), missing=(1, 2), complete=False),
        window_case('disagreeing_completeness_is_refused', golden, frequencies,
                    [1.0], None, requested=(3, 3), missing=(1, 2), complete=True),
    ]

    signed_zero = []
    for index in range(3):
        levels = [-0.0, 0.0, -0.0, 0.0, -0.0]
        if index == 1:
            levels = [-0.0, 0.0, 0.0, 0.0, -0.0]
        signed_zero.append(sweep_item(index + 1, levels, started=4.0 * index, ended=4.0 * index + 1.0))
    conclusion_cases.append(window_case('negative_zero_threshold_is_not_normalized',
                                        signed_zero, frequencies, [1.0], -0.0))

    revision = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    output = {
        'schema_version': 1,
        'source': f'radioinspector.sweep_intercept and radioinspector.observation_conclusion at {revision[:7]}',
        'evidence': 'authored_synthetic_replay',
        'intercept_cases': intercept_cases,
        'conclusion_cases': conclusion_cases,
    }
    path = ROOT / 'contracts' / 'fixtures' / 'monitoring-observation-v1.json'
    path.write_text(fixture_json(output) + '\n', encoding='utf-8')
    print(path, 'sha256', hashlib.sha256(path.read_bytes()).hexdigest(), 'bytes', path.stat().st_size)


if __name__ == '__main__':
    main()
