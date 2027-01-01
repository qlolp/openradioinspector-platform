"""Record Python oracle outcomes for native analyses through research_rpc."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from radioinspector.contracts import Candidate, MonitoringSession, Sweep, to_primitive  # noqa: E402
from radioinspector.research_rpc import process_request  # noqa: E402

FIXTURES = ROOT / 'contracts/fixtures/native-analysis'
BASE = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)
SESSION_ID = 'session-α'


def stamp(seconds: float) -> str:
    return (BASE + timedelta(microseconds=round(seconds * 1_000_000))).isoformat().replace('+00:00', 'Z')


def session() -> dict:
    return to_primitive(MonitoringSession.from_dict({
        'id': SESSION_ID, 'name': 'Synthetic analysis', 'created_at': stamp(0),
        'streams': [
            {'id': 'spectrum', 'session_id': SESSION_ID, 'device': 'synthetic', 'role': 'spectrum_analyzer', 'level_unit': 'dBm'},
            {'id': 'other', 'session_id': SESSION_ID, 'device': 'synthetic', 'role': 'spectrum_analyzer', 'level_unit': 'dBm'},
            {'id': 'receiver', 'session_id': SESSION_ID, 'device': 'synthetic', 'role': 'receiver', 'level_unit': 's_meter_count'},
        ],
    }))


def sweep(name: str, start: float, length: float = 0.5, **changes) -> dict:
    value = {
        'id': name, 'session_id': SESSION_ID, 'stream_id': 'spectrum',
        'interval': {'started_at': stamp(start), 'ended_at': stamp(start + length)},
        'frequencies_hz': [100_000_000, 100_100_000, 100_200_000, 100_300_000],
        'levels': [-90.5, -70.25, -85.0, -95.125], 'level_unit': 'dBm',
        'settings': {'adapter': 'synthetic', 'rbw_hz': 10000},
    }
    value.update(copy.deepcopy(changes))
    return to_primitive(Sweep.from_dict(value))


def candidate(value: dict) -> dict:
    return to_primitive(Candidate.from_dict(value))


def case(name: str, method: str, payload: dict, sweeps=(), candidates=(), missing_session=False) -> dict:
    request = {'version': 1, 'request_id': 'oracle', 'operation': 'analysis', 'method': method,
               'session': None if missing_session else session(), 'sweeps': list(sweeps),
               'candidates': list(candidates), 'payload': payload}
    if missing_session:
        request['session_id'] = SESSION_ID
    reply = process_request(json.dumps(request, ensure_ascii=False, allow_nan=False).encode('utf-8'))
    if reply['ok']:
        expected = {'result': reply['result']}
    else:
        error = reply['error']
        expected = {'error': {'status': error['http_status'], 'code': error['api_code'],
                              'message': error['api_message']}}
    return {'name': name, 'method': method, 'session_id': SESSION_ID, 'session': request['session'],
            'sweeps': request['sweeps'], 'candidates': request['candidates'], 'payload': payload,
            'expected': expected}


def write(group: str, cases: list[dict]) -> None:
    """Write `contracts/fixtures/native-analysis/<group>.json`, or verify it with --check."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    options = parser.parse_args()
    lines = ',\n'.join(json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(',', ':')) for item in cases)
    text = '{"fixture_version":1,"synthetic":true,"cases":[\n' + lines + '\n]}\n'
    path = FIXTURES / f'{group}.json'
    if options.check:
        if path.read_text(encoding='utf-8') != text:
            raise SystemExit(f'{path.name} is stale')
        return
    FIXTURES.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8', newline='\n')
