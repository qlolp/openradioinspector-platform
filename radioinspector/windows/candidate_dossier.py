"""Validation and lossless export of the core's read-only candidate frequency dossier."""
import json

from ..candidate_dossier import render_dossier, validate_dossier_request
from ..dossier_export import HEX, SOURCE_KEYS
from ..report_text import SWEEPS, plural
from .spectral_mask import same_json
from .sweep_average import save_analysis_bytes
from .sweep_context import require, scope_identity
from .sweep_occupancy import finite_number


def validate_dossier(data, expected, *, frequency_hz, threshold_dbm, start=None, until=None, max_gap_seconds=None):
    session_id, stream_id = expected
    require(scope_identity(session_id) and scope_identity(stream_id))
    _, norm_start, norm_until, norm_freq, norm_thr, norm_gap = validate_dossier_request({
        'stream_id': stream_id,
        'from': start,
        'until': until,
        'frequency_hz': frequency_hz,
        'threshold_dbm': threshold_dbm,
        'max_gap_seconds': max_gap_seconds,
    })
    require(isinstance(data, dict)
            and set(data) == {'source', 'frequency_hz', 'threshold_dbm', 'max_gap_seconds', 'dossier'})
    require(type(data['frequency_hz']) is int and data['frequency_hz'] == norm_freq)
    require(finite_number(data['threshold_dbm']) and data['threshold_dbm'] == norm_thr)
    require(data['max_gap_seconds'] == norm_gap)
    src = data['source']
    require(isinstance(src, dict) and set(src) == set(SOURCE_KEYS))
    require(src['session_id'] == session_id and src['stream_id'] == stream_id)
    require(src['from'] == norm_start and src['until'] == norm_until)
    require(type(src['frequency_hz']) is int and src['frequency_hz'] == norm_freq)
    require(type(src['boundary']) is int and src['boundary'] >= 0)
    require(type(src['sweeps']) is int and src['sweeps'] >= 1)
    require(isinstance(src['record_sha256'], str)
            and len(src['record_sha256']) == 64
            and set(src['record_sha256']) <= HEX)
    d = data['dossier']
    require(isinstance(d, dict)
            and d.get('method') == 'archive_candidate_dossier'
            and same_json(d.get('source'), src))
    cond = d.get('conditions')
    require(isinstance(cond, dict)
            and cond.get('session_id') == session_id
            and cond.get('stream_id') == stream_id
            and cond.get('from') == norm_start
            and cond.get('until') == norm_until
            and cond.get('frequency_hz') == norm_freq
            and cond.get('threshold_dbm') == norm_thr
            and cond.get('comparison') == 'strictly_greater'
            and cond.get('sweeps') == src['sweeps']
            and cond.get('boundary') == src['boundary']
            and type(cond.get('covering_sweeps')) is int and 1 <= cond['covering_sweeps'] <= src['sweeps']
            and type(cond.get('settings_variants')) is int and cond['settings_variants'] >= 1
            and type(cond.get('breaks')) is int and cond['breaks'] >= 0
            and cond.get('threshold_from') in ('none', 'option', 'median_cycle')
            and finite_number(cond.get('duration_seconds')) and cond['duration_seconds'] >= 0)
    ep = d.get('episodes')
    require(isinstance(ep, dict)
            and type(ep.get('count')) is int and ep['count'] >= 0
            and type(ep.get('single_sweep')) is int and 0 <= ep['single_sweep'] <= ep['count']
            and isinstance(ep.get('list'), list) and ep.get('kept') == len(ep['list']) and len(ep['list']) <= 1000
            and finite_number(ep.get('total_seconds')) and ep['total_seconds'] >= 0
            and finite_number(ep.get('share')) and ep['share'] >= 0)
    lv = d.get('levels')
    if ep['count'] == 0:
        require('levels' in d and lv is None)
    else:
        require(isinstance(lv, dict)
                and type(lv.get('exceeding_sweeps')) is int and 1 <= lv['exceeding_sweeps'] <= cond['covering_sweeps']
                and finite_number(lv.get('min'))
                and finite_number(lv.get('median'))
                and finite_number(lv.get('max'))
                and isinstance(lv.get('max_sweep_id'), str) and bool(lv['max_sweep_id'].strip()))
    sched = d.get('schedule')
    if ep['count'] < 2:
        require('schedule' in d and sched is None)
    else:
        require(isinstance(sched, dict)
                and sched.get('intervals') == ep['count'] - 1
                and finite_number(sched.get('min_seconds')) and sched['min_seconds'] >= 0
                and finite_number(sched.get('median_seconds')) and sched['median_seconds'] >= 0
                and finite_number(sched.get('max_seconds')) and sched['max_seconds'] >= 0
                and type(sched.get('irregular')) is int and 0 <= sched['irregular'] <= sched['intervals']
                and sched.get('tolerance_percent') == 10)
    limits = d.get('not_established')
    require(isinstance(limits, list) and len(limits) >= 5
            and all(isinstance(e, dict) and set(e) == {'code', 'text'}
                    and isinstance(e['code'], str) and isinstance(e['text'], str) and e['text']
                    for e in limits))
    codes = {e['code'] for e in limits}
    require({'selection', 'absence', 'probability'} <= codes)
    return data


def dossier_text(data):
    src = data['source']
    return (render_dossier(data['dossier'])
            + f"Источник: архив сеанса, {plural(src['sweeps'], *SWEEPS)}, "
            f"SHA-256 записи: {src['record_sha256']}.")


def save_dossier_file(path, data, data_json, overwrite=False):
    require(isinstance(data, dict) and isinstance(data_json, str) and same_json(json.loads(data_json), dict(data)))
    payload = ('{"format":"openradioinspector-candidate-dossier","format_version":1,"data":' + data_json + '}\n').encode('utf-8')
    save_analysis_bytes(path, payload, overwrite)
