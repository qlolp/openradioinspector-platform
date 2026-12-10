"""Validation and lossless export of the core's read-only session journal."""
import json

from ..journal_export import HEX, SOURCE_KEYS
from ..report_text import EVENTS, SWEEPS, plural
from ..session_journal import render_journal, validate_journal_request
from .spectral_mask import same_json
from .sweep_average import save_analysis_bytes
from .sweep_context import require, scope_identity
from .sweep_occupancy import finite_number


def validate_journal(data, expected, *, start=None, until=None, max_gap_seconds=None):
    session_id, stream_id = expected
    require(scope_identity(session_id) and scope_identity(stream_id))
    _, norm_start, norm_until, norm_gap = validate_journal_request({
        'stream_id': stream_id,
        'from': start,
        'until': until,
        'max_gap_seconds': max_gap_seconds,
    })
    require(isinstance(data, dict) and set(data) == {'source', 'max_gap_seconds', 'journal'})
    if norm_gap is None:
        require(data['max_gap_seconds'] is None)
    else:
        require(finite_number(data['max_gap_seconds']) and data['max_gap_seconds'] == norm_gap)
    src = data['source']
    require(isinstance(src, dict) and set(src) == set(SOURCE_KEYS))
    require(src['session_id'] == session_id and src['stream_id'] == stream_id)
    require(src['from'] == norm_start and src['until'] == norm_until)
    require(all(type(src[k]) is int and src[k] >= 0 for k in ('boundary', 'sweeps_boundary', 'sweeps', 'events')))
    require(src['sweeps'] >= 1)
    require(all(isinstance(src[k], str) and len(src[k]) == 64 and set(src[k]) <= HEX
                for k in ('record_sha256', 'journal_sha256')))
    j = data['journal']
    require(isinstance(j, dict) and j.get('method') == 'archive_session_journal')
    require(same_json(j.get('source'), src))
    cond = j.get('conditions')
    require(isinstance(cond, dict)
            and cond.get('session_id') == session_id
            and cond.get('stream_id') == stream_id
            and cond.get('from') == norm_start
            and cond.get('until') == norm_until
            and cond.get('sweeps') == src['sweeps']
            and cond.get('events') == src['events']
            and cond.get('boundary') == src['boundary']
            and cond.get('sweeps_boundary') == src['sweeps_boundary']
            and finite_number(cond.get('duration_seconds')) and cond['duration_seconds'] >= 0
            and cond.get('threshold_from') in ('none', 'option', 'median_cycle'))
    events = j.get('events')
    require(isinstance(events, list) and cond.get('listed_events') == len(events))
    for ev in events:
        require(isinstance(ev, dict)
                and type(ev.get('sequence')) is int and ev['sequence'] >= 1
                and isinstance(ev.get('event_type'), str) and bool(ev['event_type'].strip())
                and isinstance(ev.get('occurred_at'), str) and bool(ev['occurred_at']))
    counts = j.get('counts')
    require(isinstance(counts, dict)
            and all(isinstance(k, str) and type(v) is int and v >= 0 for k, v in counts.items())
            and sum(counts.values()) == src['events'])
    breaks = j.get('breaks')
    require(isinstance(breaks, dict)
            and type(breaks.get('count')) is int and breaks['count'] >= 0
            and finite_number(breaks.get('total_seconds')) and breaks['total_seconds'] >= 0
            and finite_number(breaks.get('share')) and breaks['share'] >= 0
            and isinstance(breaks.get('largest'), list) and len(breaks['largest']) <= 5)
    limits = j.get('not_established')
    require(isinstance(limits, list) and len(limits) >= 2
            and all(isinstance(e, dict) and set(e) == {'code', 'text'}
                    and isinstance(e['code'], str) and isinstance(e['text'], str) and e['text']
                    for e in limits))
    codes = {e['code'] for e in limits}
    require({'selection', 'ether'} <= codes)
    return data


def journal_text(data):
    src = data['source']
    return (render_journal(data['journal'])
            + f"Источник: архив сеанса, {plural(src['sweeps'], *SWEEPS)} и {plural(src['events'], *EVENTS)}, "
            f"SHA-256 записи: {src['record_sha256']}, SHA-256 журнала: {src['journal_sha256']}.")


def save_journal_file(path, data, data_json, overwrite=False):
    require(isinstance(data, dict) and isinstance(data_json, str) and same_json(json.loads(data_json), dict(data)))
    payload = ('{"format":"openradioinspector-session-journal","format_version":1,"data":' + data_json + '}\n').encode('utf-8')
    save_analysis_bytes(path, payload, overwrite)
