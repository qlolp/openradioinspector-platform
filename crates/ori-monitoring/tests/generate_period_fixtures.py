"""Generate deterministic period-conclusion and session-journal parity evidence from the actual Python kernel.

Run from any cwd with the repository's supported Python interpreter:
    python crates/ori-monitoring/tests/generate_period_fixtures.py
The fixture contains authored synthetic intervals, never private/captured
measurements. Rust tests in tests/period_journal_parity.rs compare the native
ports with the recorded Python oracle outputs.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from radioinspector.contracts import parse_time
from radioinspector.period_conclusion import build_period
from radioinspector.session_journal import build_journal

BASE = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
GRID_A = [100_000_000 + n * 1_000_000 for n in range(16)]
GRID_B = [200_000_000 + n * 2_000_000 for n in range(8)]
SESSION = 'synthetic-session'
STREAM = 'analyzer/alpha'


def stamp(seconds: float, micros: int = 0) -> str:
    moment = BASE + timedelta(seconds=seconds, microseconds=micros)
    text = moment.strftime('%Y-%m-%dT%H:%M:%S')
    if moment.microsecond:
        text += f'.{moment.microsecond:06d}'
    return text + 'Z'


def micros(text: str) -> int:
    return (parse_time(text) - EPOCH) // timedelta(microseconds=1)


def levels_for(index: int, points: int) -> list:
    return [-90.0 + ((index * 7 + j * 3) % 40) * 0.5 for j in range(points)]


def sweep(index: int, started: int, ended: int, grid: list, *, session: str = SESSION, rbw: int = 10000) -> dict:
    # started/ended are microseconds since BASE; stamp() takes seconds.
    return {
        'id': f'sweep-{index}',
        'session_id': session,
        'stream_id': STREAM,
        'started_at': stamp(started / 1_000_000),
        'ended_at': stamp(ended / 1_000_000),
        'frequencies_hz': list(grid),
        'levels': levels_for(index, len(grid)),
        'settings': {'adapter': 'synthetic', 'rbw_hz': rbw, 'sequence': index},
        'sha256': hashlib.sha256(f'sweep-{index}'.encode()).hexdigest(),
    }


def python_items(items: list) -> list:
    """The Python kernel shape: items carry a nested interval and raw sha256 bytes."""
    out = []
    for item in items:
        entry = {key: copy.deepcopy(value) for key, value in item.items()
                 if key not in ('started_at', 'ended_at', 'sha256')}
        entry['interval'] = {'started_at': item['started_at'], 'ended_at': item['ended_at']}
        entry['sha256'] = bytes.fromhex(item['sha256'])
        out.append(entry)
    return out


def period_case(name: str, items: list, threshold: float, durations: list, *,
                start: str | None = None, until: str | None = None, boundary: int = 0) -> dict:
    record = {'name': name,
              'input': {'items': copy.deepcopy(items), 'threshold_dbm': threshold,
                        'durations_seconds': copy.deepcopy(durations), 'from': start, 'until': until,
                        'from_us': None if start is None else micros(start),
                        'until_us': None if until is None else micros(until), 'boundary': boundary}}
    try:
        record['expected_conclusion'] = build_period(python_items(items), threshold, durations,
                                                     start=start, until=until, boundary=boundary)
    except ValueError as exc:
        record['expected_error'] = str(exc)
    return record


def journal_case(name: str, items: list, events: list, counts: dict, journal_sha: str, *,
                 max_gap_seconds: float | None = None, start: str | None = None, until: str | None = None,
                 boundary: int = 0, sweeps_boundary: int = 0) -> dict:
    record = {'name': name,
              'input': {'items': copy.deepcopy(items), 'events': copy.deepcopy(events),
                        'counts': dict(counts), 'total': len(events), 'journal_sha256': journal_sha,
                        'max_gap_seconds': max_gap_seconds, 'from': start, 'until': until,
                        'from_us': None if start is None else micros(start),
                        'until_us': None if until is None else micros(until),
                        'boundary': boundary, 'sweeps_boundary': sweeps_boundary}}
    try:
        record['expected_journal'] = build_journal(
            python_items(items),
            {'events': copy.deepcopy(events), 'counts': dict(counts), 'total': len(events), 'sha256': journal_sha},
            max_gap_seconds=max_gap_seconds, start=start, until=until, boundary=boundary,
            sweeps_boundary=sweeps_boundary)
    except ValueError as exc:
        record['expected_error'] = str(exc)
    return record


def event(sequence: int, event_type: str, occurred: float, **extra) -> dict:
    entry = {'sequence': sequence, 'event_type': event_type, 'occurred_at': stamp(occurred)}
    entry.update(extra)
    return entry


def fixture_json(value, depth=0):
    """Keep scalar vectors compact while leaving oracle records reviewable."""
    if isinstance(value, dict):
        prefix = ' ' * (depth + 2)
        return ('{\n' + ',\n'.join(prefix + json.dumps(key, ensure_ascii=True) + ': ' + fixture_json(item, depth + 2)
                                    for key, item in value.items()) + '\n' + ' ' * depth + '}') if value else '{}'
    if isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value):
        return '[\n' + ',\n'.join(' ' * (depth + 2) + fixture_json(item, depth + 2) for item in value) + '\n' + ' ' * depth + ']'
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


def regular(count: int, grid=None) -> list:
    return [sweep(i, i * 1_000_000, i * 1_000_000 + 500_000, grid or GRID_A) for i in range(count)]


def main() -> None:
    period_cases = []
    # 1. One run of a constant grid, regular 1 s cycles with 0.5 s sweeps.
    period_cases.append(period_case('regular_single_run', regular(7), -75.0, [1.0, 0.5], boundary=7))
    # 2. A grid change splits the period into two runs.
    two_runs = regular(3) + [sweep(i, i * 1_000_000, i * 1_000_000 + 500_000, GRID_B) for i in range(3, 7)]
    period_cases.append(period_case('grid_change_two_runs', two_runs, -60.0, [1.0], boundary=7))
    # 3. The period is wider than the record: edges are named, not observed.
    period_cases.append(period_case('period_open_edges', regular(7), -75.0, [1.0, 0.5],
                                    start=stamp(-60), until=stamp(3600), boundary=7))
    # 4. Per-sweep metadata is not a setting; differing rbw_hz makes variants.
    varied = [sweep(i, i * 1_000_000, i * 1_000_000 + 500_000, GRID_A,
                    rbw=10000 if i % 2 == 0 else 20000) for i in range(4)]
    period_cases.append(period_case('varied_settings_same_grid', varied, -75.0, [1.0], boundary=4))
    # 5./6. Refusals: the record order and one session per period.
    period_cases.append(period_case('out_of_order_is_refused',
                                    [sweep(2, 2_000_000, 2_500_000, GRID_A), sweep(1, 1_000_000, 1_500_000, GRID_A)],
                                    -75.0, [1.0], boundary=2))
    period_cases.append(period_case('mixed_sessions_are_refused',
                                    [sweep(0, 0, 500_000, GRID_A), sweep(1, 1_000_000, 1_500_000, GRID_A,
                                                                          session='other-session')],
                                    -75.0, [1.0], boundary=2))

    journal_cases = []
    counts = {'device.state': 1, 'session.start': 1, 'session.stop': 1}
    events = [
        event(1, 'session.start', -5),
        event(3, 'device.state', 2, stream_id=STREAM, state='online'),
        event(7, 'session.stop', 8),
    ]
    journal_cases.append(journal_case('regular_cycles_with_events', regular(6), events, counts,
                                      'synthetic-journal-sha256-1', boundary=7, sweeps_boundary=6))
    # A 120 s gap behind a 1 s cycle is a break; the option rule names it.
    broken = [sweep(i, i * 1_000_000, i * 1_000_000 + 500_000, GRID_A) for i in range(5)]
    broken.append(sweep(5, 124_000_000, 124_500_000, GRID_A))
    break_events = [event(3, 'device.state', 60, stream_id=STREAM, state='paused')]
    journal_cases.append(journal_case('break_detected_with_max_gap', broken, break_events, {'device.state': 1},
                                      'synthetic-journal-sha256-2', max_gap_seconds=30.0, boundary=3,
                                      sweeps_boundary=6))
    journal_cases.append(journal_case('out_of_order_is_refused',
                                      [sweep(1, 1_000_000, 1_500_000, GRID_A), sweep(0, 0, 500_000, GRID_A)],
                                      [], {}, 'synthetic-journal-sha256-3', boundary=0, sweeps_boundary=2))
    journal_cases.append(journal_case('empty_period_is_refused', [], [], {}, 'synthetic-journal-sha256-4',
                                      boundary=0, sweeps_boundary=0))

    fixture = {'period_cases': period_cases, 'journal_cases': journal_cases}
    destination = ROOT / 'contracts' / 'fixtures' / 'monitoring-period-v1.json'
    destination.write_text(fixture_json(fixture) + '\n', encoding='utf-8')
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    print(f'{destination.relative_to(ROOT)}: {destination.stat().st_size} bytes, sha256 {digest}')


if __name__ == '__main__':
    main()
