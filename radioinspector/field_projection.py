"""Strict V1 measurement views for opt-in encrypted library exports."""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

from . import field_archive as field

MAX_FIELD_BYTES = 2_000_000_000  # Classic, non-ZIP64 interop on every client.


def line(record):
    return (json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False,
                       separators=(',', ':')) + '\n').encode('utf-8')


def _pick(record, names):
    return {key: record[key] for key in names.split() if key in record}


def _settings(values, gps):
    # Open-ended metadata can contain paths, coordinates, notes and attachments.
    allowed = _pick(values, 'rbw_hz vbw_hz attenuation_db gain_db generator_output hardware_validated')
    result = {k: v for k, v in allowed.items() if type(v) in (bool, float, int)}
    if gps and isinstance(values.get('field_fix_id'), str):
        result['field_fix_id'] = values['field_fix_id']
    return result


def _measurement(entry, gps):
    raw = entry['measurement']
    data = _pick(raw, 'id session_id stream_id level_unit')
    data['interval'] = _pick(raw['interval'], 'started_at ended_at')
    if entry['kind'] == 'sweep':
        data.update(_pick(raw, 'frequencies_hz levels'))
        data['settings'] = _settings(raw.get('settings', {}), gps)
    else:
        data.update(_pick(raw, 'frequency_hz level mode'))
        data.setdefault('level', None)
        data['metadata'] = _settings(raw.get('metadata', {}), gps)
        data['audio_uri'] = None
        for key, kind in [('squelch_open', bool), ('decoded_mode', str)]:
            field.require(raw.get(key) is None or type(raw[key]) is kind, 'invalid receiver field')
            data[key] = raw.get(key)
    return {'kind': entry['kind'], 'measurement': data}


def _events(source, events, track, gps, notes):
    count = fixes = 0
    track.write(field.TRACK_START)
    for raw in source:
        item = field.parse(raw)
        kind = item['kind']
        if (kind == 'gps' and not gps) or (kind == 'note' and not notes):
            continue
        clean = _pick(item, 'kind id session_id stream_id time_utc sweep_id observation_id')
        if kind == 'gps':
            clean.update(_pick(item, 'longitude latitude altitude_m accuracy_m'))
            track.write((b',' if fixes else b'') + line(field.track_feature(clean)))
            fixes += 1
        elif kind == 'gap':
            clean['reason'] = 'gap'  # Free-form reasons can reveal operators and location.
        else:
            clean['text'] = item['text']
        events.write(line(clean))
        count += 1
    track.write(b']}\n')
    return count, fixes


def project(source: Path, work: Path, *, gps=False, notes=False):
    """Rebuild from the validated bytes, never re-open a mutable input to export."""
    field.require(type(gps) is bool and type(notes) is bool, 'explicit boolean consent required')
    field.require(source.stat().st_size <= MAX_FIELD_BYTES, 'oversized field archive')
    inputs = work/'input'
    original = field.validate(source, inputs)
    result = _pick(original, 'format format_version session_id stream_ids sweep_count observation_count')
    result['streams'] = [dict(_pick(s, 'id device profile'), settings=_settings(s['settings'], False))
                         for s in original['streams']]
    counts = {}
    with (inputs/field.MEASUREMENTS).open('rb') as src, (work/field.MEASUREMENTS).open('xb') as out:
        out.write(line(_pick(field.parse(next(src)), 'format format_version session_id')))
        for raw in src:
            out.write(line(_measurement(field.parse(raw), gps)))
    counts[field.MEASUREMENTS] = result['sweep_count'] + result['observation_count']
    with (inputs/field.EVENTS).open('rb') as src, (work/field.EVENTS).open('xb') as events, \
            (work/field.TRACK).open('xb') as track:
        counts[field.EVENTS], counts[field.TRACK] = _events(src, events, track, gps, notes)
    return write_projection(work, result, counts)


def write_projection(work, result, counts):
    """Build and verify the same canonical ZIP for mobile and node inputs."""
    package = work/'view.orifield'
    result['files'] = {}
    with zipfile.ZipFile(package, 'x', allowZip64=False) as archive:
        for name in field.PAYLOADS:
            digest = hashlib.sha256()
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            with (work/name).open('rb') as src, archive.open(info, 'w') as dest:
                for block in iter(lambda: src.read(1024**2), b''):
                    digest.update(block)
                    dest.write(block)
            result['files'][name] = {'sha256': digest.hexdigest(), 'records': counts[name],
                                      'bytes': (work/name).stat().st_size}
        info = zipfile.ZipInfo(field.MANIFEST)
        info.create_system = 3
        archive.writestr(info, line(result))
    field.require(package.stat().st_size <= MAX_FIELD_BYTES, 'oversized projection')
    return package, field.validate(package)
