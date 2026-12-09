"""Validation and lossless export of the core's timing-only sweep intercept bounds."""
import json
import re
from .spectral_mask import same_json
from .sweep_average import save_analysis_bytes
from .sweep_context import require, validate_context
from .sweep_occupancy import finite_number

_DURATION_TOKEN = re.compile(r'[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')


def validate_durations_list(durations):
    require(isinstance(durations, list) and 1 <= len(durations) <= 16)
    values = []
    for item in durations:
        require(finite_number(item) and 0 < float(item) <= 86400.0)
        values.append(float(item))
    require(len(set(values)) == len(values))
    return sorted(values)


def parse_durations_text(text: str) -> list[float]:
    require(isinstance(text, str) and bool(text.strip()))
    parts = [part.strip() for part in text.split(',')]
    require(1 <= len(parts) <= 16 and all(part and _DURATION_TOKEN.fullmatch(part) for part in parts))
    return validate_durations_list([float(part) for part in parts])


def _valid_spread(spread, active: bool) -> bool:
    if not isinstance(spread, dict) or set(spread) != {'min', 'median', 'max'}:
        return False
    if not active:
        return all(spread[key] is None for key in ('min', 'median', 'max'))
    return (all(finite_number(spread[key]) and spread[key] >= 0 for key in ('min', 'median', 'max'))
            and spread['min'] <= spread['median'] + 1e-12
            and spread['median'] <= spread['max'] + 1e-12)


def validate_intercept(data, expected, source, before, after, durations):
    validate_context(data, expected, source, before, after)
    durations = validate_durations_list(durations)
    require(same_json(data.get('durations_seconds'), durations))
    value = data.get('intercept')
    require(isinstance(value, dict) and value.get('method') == 'periodic_scan_bounds')
    require(same_json(value.get('durations_seconds'), durations))
    cycles = len(data['items']) - 1
    require(type(value.get('cycle_count')) is int and value['cycle_count'] == cycles)
    require('detection_probability' in value and value['detection_probability'] is None)
    cycle_time, covered_time = value.get('cycle_time_seconds'), value.get('covered_time_seconds')
    require(finite_number(cycle_time) and cycle_time >= 0)
    require(finite_number(covered_time) and 0 <= covered_time <= cycle_time + 1e-12)
    require(_valid_spread(value.get('revisit_seconds'), cycles > 0))
    require(_valid_spread(value.get('covered_cycle_seconds'), cycles > 0))
    require(_valid_spread(value.get('blind_seconds'), cycles > 0))
    resolved = cycle_time > 0
    if resolved:
        require(finite_number(value.get('covered_fraction')) and 0 <= value['covered_fraction'] <= 1)
    else:
        require('covered_fraction' in value and value['covered_fraction'] is None)
    guaranteed = value.get('guaranteed_seconds')
    require(isinstance(guaranteed, dict) and set(guaranteed) == {'lower', 'sequential', 'upper'})
    if resolved:
        require(all(finite_number(guaranteed[m]) and guaranteed[m] >= 0 for m in ('lower', 'sequential', 'upper')))
        require(guaranteed['upper'] <= guaranteed['sequential'] + 1e-12
                and guaranteed['sequential'] <= guaranteed['lower'] + 1e-12)
    else:
        require(all(guaranteed[m] is None for m in ('lower', 'sequential', 'upper')))
    rows = value.get('intercept')
    require(isinstance(rows, list) and len(rows) == len(durations))
    for row, duration in zip(rows, durations):
        require(isinstance(row, dict) and set(row) == {'seconds', 'lower', 'sequential', 'upper'})
        require(finite_number(row['seconds']) and row['seconds'] == duration)
        if resolved:
            require(all(finite_number(row[m]) and 0 <= row[m] <= 1 for m in ('lower', 'sequential', 'upper')))
            require(row['lower'] <= row['sequential'] + 1e-12 and row['sequential'] <= row['upper'] + 1e-12)
        else:
            require(all(row[m] is None for m in ('lower', 'sequential', 'upper')))
    return data


def intercept_text(data):
    v = data['intercept']
    pct = lambda x: 'unknown' if x is None else f'{100 * x:.2f}%'
    sec = lambda x: 'unknown' if x is None else f'{x} с'
    lines = [
        f"Границы перехвата по времени свипов · циклов N={v['cycle_count']} · время циклов {v['cycle_time_seconds']} с · покрытие {v['covered_time_seconds']} с ({pct(v['covered_fraction'])})",
        f"Слепое время (медиана / макс): {sec(v['blind_seconds']['median'])} / {sec(v['blind_seconds']['max'])} · гарантированная длительность (lower / sequential / upper): {sec(v['guaranteed_seconds']['lower'])} / {sec(v['guaranteed_seconds']['sequential'])} / {sec(v['guaranteed_seconds']['upper'])}",
        'Вероятность обнаружения: unknown (уровень сигнала, SNR и детектор не моделируются).',
    ]
    lines.extend(
        f"τ = {row['seconds']} с → lower {pct(row['lower'])} · sequential {pct(row['sequential'])} · upper {pct(row['upper'])}"
        for row in v['intercept']
    )
    return '\n'.join(lines)


def save_intercept_file(path, data, data_json, overwrite=False):
    require(isinstance(data, dict) and isinstance(data_json, str) and same_json(json.loads(data_json), dict(data)))
    payload = ('{"format":"openradioinspector-sweep-intercept","format_version":1,"data":' + data_json + '}\n').encode('utf-8')
    save_analysis_bytes(path, payload, overwrite)
