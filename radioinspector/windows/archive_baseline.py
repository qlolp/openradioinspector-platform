"""Validation and lossless export of the core's read-only archive baseline difference."""
import json

from ..archive_baseline import render_difference, validate_baseline_request
from ..baseline_export import HEX, SOURCE_KEYS
from ..report_text import SWEEPS, plural
from .spectral_mask import same_json
from .sweep_average import save_analysis_bytes
from .sweep_context import require, scope_identity
from .sweep_occupancy import finite_number


def validate_baseline(
    data,
    expected,
    *,
    increase_db,
    baseline_from=None,
    baseline_until=None,
    start=None,
    until=None,
):
    session_id, stream_id = expected
    require(scope_identity(session_id) and scope_identity(stream_id))
    _, norm_base_from, norm_base_until, norm_from, norm_until, norm_inc = validate_baseline_request({
        'stream_id': stream_id,
        'baseline_from': baseline_from,
        'baseline_until': baseline_until,
        'from': start,
        'until': until,
        'increase_db': increase_db,
    })
    require(isinstance(data, dict) and set(data) == {'source', 'increase_db', 'difference'})
    require(finite_number(data['increase_db']) and data['increase_db'] == norm_inc)
    src = data['source']
    require(isinstance(src, dict) and set(src) == set(SOURCE_KEYS))
    require(src['session_id'] == session_id and src['stream_id'] == stream_id)
    require(src['baseline_from'] == norm_base_from and src['baseline_until'] == norm_base_until)
    require(src['from'] == norm_from and src['until'] == norm_until)
    require(type(src['boundary']) is int and src['boundary'] >= 0)
    require(type(src['sweeps']) is int and src['sweeps'] >= 1)
    require(type(src['baseline_sweeps']) is int and src['baseline_sweeps'] >= 1)
    for key in ('record_sha256', 'baseline_sha256'):
        require(isinstance(src[key], str) and len(src[key]) == 64 and set(src[key]) <= HEX)
    diff = data['difference']
    require(isinstance(diff, dict)
            and diff.get('method') == 'archive_baseline_difference'
            and same_json(diff.get('source'), src))
    cond = diff.get('conditions')
    require(isinstance(cond, dict)
            and cond.get('session_id') == session_id
            and cond.get('stream_id') == stream_id
            and cond.get('from') == norm_from
            and cond.get('until') == norm_until
            and cond.get('increase_db') == norm_inc
            and cond.get('comparison') == 'at_least'
            and cond.get('sweeps') == src['sweeps']
            and cond.get('boundary') == src['boundary']
            and finite_number(cond.get('duration_seconds')) and cond['duration_seconds'] >= 0
            and finite_number(cond.get('between_seconds'))
            and isinstance(cond.get('baseline'), dict)
            and cond['baseline'].get('sweeps') == src['baseline_sweeps'])
    runs = diff.get('runs')
    require(isinstance(runs, list) and len(runs) >= 1
            and all(isinstance(r, dict) and type(r.get('compared')) is bool
                    and type(r.get('sweeps')) is int and r['sweeps'] >= 1
                    and type(r.get('points')) is int and r['points'] >= 1
                    and finite_number(r.get('duration_seconds')) and r['duration_seconds'] >= 0
                    for r in runs)
            and sum(r['sweeps'] for r in runs) == src['sweeps'])
    reg = diff.get('registered')
    require(isinstance(reg, dict)
            and reg.get('increase_db') == norm_inc
            and reg.get('comparison') == 'at_least'
            and type(reg.get('exceeding_samples')) is int and reg['exceeding_samples'] >= 0
            and type(reg.get('samples')) is int and reg['samples'] >= 0
            and type(reg.get('runs_compared')) is int and type(reg.get('runs_without_baseline')) is int
            and reg['runs_compared'] + reg['runs_without_baseline'] == len(runs))
    peak = diff.get('peak')
    if reg['exceeding_samples'] == 0:
        require('peak' in diff and peak is None)
    else:
        require(isinstance(peak, dict) and finite_number(peak.get('increase_db')))
    limits = diff.get('not_established')
    require(isinstance(limits, list) and len(limits) >= 6
            and all(isinstance(e, dict) and set(e) == {'code', 'text'}
                    and isinstance(e['code'], str) and isinstance(e['text'], str) and e['text']
                    for e in limits))
    codes = {e['code'] for e in limits}
    require({'selection', 'absence', 'probability', 'polluted', 'stale'} <= codes)
    return data


def baseline_text(data):
    src = data['source']
    return (render_difference(data['difference'])
            + f"Источник: архив сеанса, эталон — {plural(src['baseline_sweeps'], *SWEEPS)}, "
            f"наблюдение — {plural(src['sweeps'], *SWEEPS)}, "
            f"SHA-256 записи эталона: {src['baseline_sha256']}, "
            f"SHA-256 записи наблюдения: {src['record_sha256']}.")


def save_baseline_file(path, data, data_json, overwrite=False):
    require(isinstance(data, dict) and isinstance(data_json, str) and same_json(json.loads(data_json), dict(data)))
    payload = ('{"format":"openradioinspector-baseline-difference","format_version":1,"data":' + data_json + '}\n').encode('utf-8')
    save_analysis_bytes(path, payload, overwrite)
