"""Validation and lossless export of the core's window observation conclusion."""
import json
from ..observation_conclusion import render_conclusion
from .spectral_mask import same_json
from .sweep_average import save_analysis_bytes
from .sweep_context import require
from .sweep_intercept import validate_durations_list, validate_intercept
from .sweep_occupancy import finite_number


def validate_conclusion(data, expected, source, before, after, durations, threshold_dbm=None):
    require(isinstance(data, dict) and set(data) == {'window', 'threshold_dbm', 'conclusion'})
    durations = validate_durations_list(durations)
    if threshold_dbm is not None:
        require(finite_number(threshold_dbm))
        threshold_dbm = float(threshold_dbm)
        require(finite_number(data['threshold_dbm']) and data['threshold_dbm'] == threshold_dbm)
    else:
        require(data['threshold_dbm'] is None)
    window = validate_intercept(data['window'], expected, source, before, after, durations)
    c = data['conclusion']
    require(isinstance(c, dict) and c.get('method') == 'window_observation_conclusion')
    require('detection_probability' in c and c['detection_probability'] is None)
    cond = c.get('conditions')
    require(isinstance(cond, dict) and cond.get('session_id') == window['session_id']
            and cond.get('stream_id') == window['stream_id'] and cond.get('anchor_id') == window['anchor_id']
            and cond.get('sweeps') == len(window['items']) and cond.get('points') == window['points']
            and cond.get('complete') is window['complete']
            and finite_number(cond.get('duration_seconds')) and cond['duration_seconds'] >= 0)
    peak = c.get('peak')
    require(isinstance(peak, dict) and finite_number(peak.get('level'))
            and type(peak.get('offset')) is int and 0 <= peak['offset'] < window['points']
            and peak.get('frequency_hz') == window['frequencies_hz'][peak['offset']])
    if threshold_dbm is None:
        require('registered' in c and c['registered'] is None)
    else:
        reg = c.get('registered')
        require(isinstance(reg, dict) and reg.get('threshold_dbm') == threshold_dbm
                and reg.get('comparison') == 'strictly_greater'
                and reg.get('sample_count') == len(window['items']) and reg.get('bins') == window['points']
                and isinstance(reg.get('exceedance_counts'), list) and len(reg['exceedance_counts']) == window['points']
                and type(reg.get('exceeding_samples')) is int and reg['exceeding_samples'] >= 0
                and isinstance(reg.get('top_bins'), list) and len(reg['top_bins']) <= 5)
    timing = c.get('timing')
    require(isinstance(timing, dict) and timing.get('cycle_count') == window['intercept']['cycle_count']
            and isinstance(timing.get('bounds'), list) and len(timing['bounds']) == len(durations))
    limits = c.get('not_established')
    require(isinstance(limits, list) and len(limits) >= 4
            and all(isinstance(e, dict) and set(e) == {'code', 'text'}
                    and isinstance(e['code'], str) and isinstance(e['text'], str) and e['text'] for e in limits))
    codes = {e['code'] for e in limits}
    require({'absence', 'probability'} <= codes)
    return data


def conclusion_text(data):
    return render_conclusion(data['conclusion']).rstrip('\n')


def save_conclusion_file(path, data, data_json, overwrite=False):
    require(isinstance(data, dict) and isinstance(data_json, str) and same_json(json.loads(data_json), dict(data)))
    payload = ('{"format":"openradioinspector-observation-conclusion","format_version":1,"data":' + data_json + '}\n').encode('utf-8')
    save_analysis_bytes(path, payload, overwrite)
