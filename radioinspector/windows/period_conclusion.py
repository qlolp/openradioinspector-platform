"""Validation and lossless export of the core's read-only period observation conclusion."""
import json

from ..period_conclusion import render_period, validate_period_request
from ..period_export import HEX, SOURCE_KEYS
from ..report_text import SWEEPS, plural
from .spectral_mask import same_json
from .sweep_average import save_analysis_bytes
from .sweep_context import require, scope_identity
from .sweep_occupancy import finite_number


def validate_period(data, expected, *, threshold_dbm, durations_seconds, start=None, until=None):
    session_id, stream_id = expected
    require(scope_identity(session_id) and scope_identity(stream_id))
    _, norm_start, norm_until, norm_thr, norm_durations = validate_period_request({
        'stream_id': stream_id,
        'from': start,
        'until': until,
        'threshold_dbm': threshold_dbm,
        'durations_seconds': durations_seconds,
    })
    require(isinstance(data, dict)
            and set(data) == {'source', 'threshold_dbm', 'durations_seconds', 'conclusion'})
    require(finite_number(data['threshold_dbm']) and data['threshold_dbm'] == norm_thr)
    require(data['durations_seconds'] == norm_durations)
    src = data['source']
    require(isinstance(src, dict) and set(src) == set(SOURCE_KEYS))
    require(src['session_id'] == session_id and src['stream_id'] == stream_id)
    require(src['from'] == norm_start and src['until'] == norm_until)
    require(type(src['boundary']) is int and src['boundary'] >= 0)
    require(type(src['sweeps']) is int and src['sweeps'] >= 1)
    require(isinstance(src['record_sha256'], str)
            and len(src['record_sha256']) == 64
            and set(src['record_sha256']) <= HEX)
    c = data['conclusion']
    require(isinstance(c, dict)
            and c.get('method') == 'archive_period_observation_conclusion'
            and c.get('detection_probability') is None
            and same_json(c.get('source'), src)
            and c.get('durations_seconds') == norm_durations)
    cond = c.get('conditions')
    require(isinstance(cond, dict)
            and cond.get('session_id') == session_id
            and cond.get('stream_id') == stream_id
            and cond.get('from') == norm_start
            and cond.get('until') == norm_until
            and cond.get('sweeps') == src['sweeps']
            and cond.get('boundary') == src['boundary']
            and finite_number(cond.get('duration_seconds')) and cond['duration_seconds'] >= 0)
    runs = c.get('runs')
    require(isinstance(runs, list) and len(runs) >= 1 and cond.get('runs') == len(runs))
    for run in runs:
        require(isinstance(run, dict)
                and type(run.get('sweeps')) is int and run['sweeps'] >= 1
                and type(run.get('points')) is int and run['points'] >= 1
                and type(run.get('settings_variants')) is int and run['settings_variants'] >= 1
                and finite_number(run.get('duration_seconds')) and run['duration_seconds'] >= 0
                and finite_number(run.get('period_share')) and run['period_share'] >= 0)
    require(sum(run['sweeps'] for run in runs) == src['sweeps'])
    reg = c.get('registered')
    require(isinstance(reg, dict)
            and reg.get('threshold_dbm') == norm_thr
            and reg.get('comparison') == 'strictly_greater'
            and type(reg.get('exceeding_samples')) is int and reg['exceeding_samples'] >= 0
            and type(reg.get('samples')) is int and reg['samples'] >= src['sweeps']
            and type(reg.get('runs_with_exceedance')) is int and 0 <= reg['runs_with_exceedance'] <= len(runs))
    peak = c.get('peak')
    require(isinstance(peak, dict)
            and finite_number(peak.get('level'))
            and type(peak.get('frequency_hz')) is int and peak['frequency_hz'] >= 0
            and type(peak.get('offset')) is int and peak['offset'] >= 0
            and isinstance(peak.get('sweep_id'), str) and bool(peak['sweep_id'].strip())
            and type(peak.get('run')) is int and 1 <= peak['run'] <= len(runs))
    between = c.get('between_sweeps')
    require(isinstance(between, dict)
            and type(between.get('count')) is int and between['count'] == src['sweeps'] - 1
            and finite_number(between.get('total_seconds')) and between['total_seconds'] >= 0
            and isinstance(between.get('largest'), list) and len(between['largest']) <= 5)
    limits = c.get('not_established')
    require(isinstance(limits, list) and len(limits) >= 5
            and all(isinstance(e, dict) and set(e) == {'code', 'text'}
                    and isinstance(e['code'], str) and isinstance(e['text'], str) and e['text']
                    for e in limits))
    codes = {e['code'] for e in limits}
    require({'selection', 'absence', 'probability'} <= codes)
    return data


def period_text(data):
    src = data['source']
    return (render_period(data['conclusion'])
            + f"Источник: архив сеанса, {plural(src['sweeps'], *SWEEPS)}, "
            f"SHA-256 записи: {src['record_sha256']}.")


def save_period_file(path, data, data_json, overwrite=False):
    require(isinstance(data, dict) and isinstance(data_json, str) and same_json(json.loads(data_json), dict(data)))
    payload = ('{"format":"openradioinspector-period-conclusion","format_version":1,"data":' + data_json + '}\n').encode('utf-8')
    save_analysis_bytes(path, payload, overwrite)
