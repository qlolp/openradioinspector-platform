"""Build an offline, linked frequency-by-frequency report from archived ORI measurements."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
from html import escape
import json
from pathlib import Path
import statistics
from datetime import datetime

from radioinspector.contracts import Sweep
from radioinspector.three_source_duty import verified_tinysa_receive, verified_rf_explorer_receive
from tools.receiver_grid import BINS, PATHS, STEP, windows, save
from tools.release.hardware_runs import receiver_identity, utc

ROLES = ('tiny', 'rf', 'ar')
UNITS = {'tiny': 'dBm', 'rf': 'dBm', 'ar': 's_meter_count'}


@dataclass
class Reading:
    raw: dict
    start: datetime
    end: datetime

    @property
    def middle(self):
        return self.start + (self.end - self.start) / 2


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def validate(row, role, grid, rbw_hz):
    info = row['metadata'] if role == 'ar' else row['settings']
    check(info['simulated'] is False and row['level_unit'] == UNITS[role], 'physical source and units')
    if role == 'ar':
        check(receiver_identity(row, True) == '2504A' and row['mode'] == 'FM'
              and info['scope_source'] == 'sequential_receiver_readback'
              and info['requested_frequency_hz'] == row['frequency_hz'] in grid, 'AR-DV1 RX profile')
    else:
        check(row['frequencies_hz'] == grid, 'original bin grid')
        sweep = Sweep.from_dict(row)
        if role == 'rf':
            check(verified_rf_explorer_receive(sweep) and info['active_input'] == 'right'
                  and info['step_hz'] == STEP, 'RF Explorer configuration')
        else:
            check(info['adapter'] == 'tinysa-serial' and info['rbw_requested_hz'] == rbw_hz
                  and verified_tinysa_receive(sweep),
                  'tinySA ZS405 receive profile')
    start, end = (utc(row['interval'][key]) for key in ('started_at', 'ended_at'))
    check(start <= end, 'reversed UTC interval')
    return Reading(row, start, end)


def read_window(folder, grid, expected_path, rbw_hz):
    draft = json.loads((folder / 'session.json').read_bytes())
    sid = draft['id']
    check(draft['metadata']['receiver_grid'] == {'step_hz': STEP, 'receive_path': expected_path},
          'receive path differs from run')
    ids = {sid + '-' + role: role for role in ROLES}
    check({s['id'] for s in draft['streams']} == set(ids), 'unexpected stream IDs')
    raw = (folder / 'originals.ndjson').read_bytes()
    receipt = json.loads((folder / 'capture.json').read_bytes())
    check(receipt['sha256'] == hashlib.sha256(raw).hexdigest() and receipt['session_id'] == sid,
          'capture checksum or session differs')
    lines = iter(raw.splitlines())
    header = json.loads(next(lines, b'{}'))
    check((header.get('format'), header.get('format_version'), header.get('session_id')) ==
          ('openradioinspector-archive-ndjson', 1, sid), 'archive header')
    readings = {r: [] for r in ROLES}
    rejected = Counter()
    seen = set()
    for line in lines:
        entry = json.loads(line)
        row = entry['measurement']
        role = ids[row['stream_id']]
        key = (row['stream_id'], row['id'])
        check(row['session_id'] == sid and key not in seen, 'foreign or duplicated original')
        seen.add(key)
        try:
            check(entry['kind'] == ('observation' if role == 'ar' else 'sweep'), 'measurement kind')
            readings[role].append(validate(row, role, grid, rbw_hz))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            rejected[role + ': ' + str(exc)] += 1
    return readings, rejected


def gap(*rows):
    return max(0., (max(r.start for r in rows) - min(r.end for r in rows)).total_seconds())


def pick(sweeps, receiver):
    # Try every analyzer acquisition intersecting RX. A sweep interval bounds all its bins.
    # When there is no intersection, pick the closest original and disclose the gap.
    def nearest(rows):
        return min(rows, key=lambda r: (gap(r, receiver), abs(r.middle - receiver.middle), r.raw['id']))
    groups = []
    for source in sweeps:
        touching = [r for r in source if gap(r, receiver) == 0]
        groups.append(touching or ([nearest(source)] if source else []))
    if all(groups):
        first, second = min(((a, b) for a in groups[0] for b in groups[1]),
                            key=lambda pair: (gap(*pair, receiver),
                            max(abs(r.middle - receiver.middle) for r in pair),
                            pair[0].raw['id'], pair[1].raw['id']))
        return first, second, receiver
    return tuple(nearest(g) if g else None for g in groups) + (receiver,)


def window_rows(readings, grid):
    observations = {}
    for r in readings['ar']:
        observations.setdefault(r.raw['frequency_hz'], []).append(r)
    for i, hz in enumerate(grid):
        candidates = observations.get(hz, [])
        if candidates:
            choices = (pick((readings['tiny'], readings['rf']), r) for r in candidates)
            picked = min(choices, key=lambda rows: gap(*[r for r in rows if r]))
        else:
            picked = tuple(readings[r][0] if readings[r] else None for r in ROLES[:2]) + (None,)
        refs = {}
        for role, r in zip(ROLES, picked):
            if r:
                src = r.raw
                settings = src.get('settings', {})
                refs[role] = dict(id=src['id'], stream_id=src['stream_id'], interval=src['interval'],
                                  bin_index=None if role == 'ar' else i, unit=src['level_unit'],
                                  level=src['level'] if role == 'ar' else src['levels'][i],
                                  rbw_hz=settings.get('rbw_hz'), rbw_state=settings.get('rbw_applied_state',
                                      'readback' if settings.get('settings_readback') else None))
        complete = all(picked)
        yield dict(frequency_hz=hz, sources=refs, gap_ms=round(gap(*picked)*1000, 6) if complete else None,
                   midpoint_spread_ms=round((max(r.middle for r in picked) - min(r.middle for r in picked)
                                            ).total_seconds()*1000, 6) if complete else None)


def write_page(path, rows, originals):
    def anchor(r):
        return 'm-' + hashlib.sha256(json.dumps([r['stream_id'], r['id']]).encode()).hexdigest()
    with path.open('w', encoding='utf-8') as page:
        page.write('<!doctype html><meta charset=utf-8><title>Исходные измерения</title><style>'
                   'body{font:16px system-ui;margin:2em}td,th{padding:.3em .7em;text-align:right}'
                   'pre{white-space:pre-wrap;overflow-wrap:anywhere}a{color:#175694}</style>'
                   '<a href="index.html">Все окна</a><h1>Исходные измерения</h1>'
                   '<p>Интервал свипа охватывает все его частоты. Зазор 0 означает пересечение интервалов. '
                   'Для каждой точки приведены исходные единицы и фактическое расхождение середин интервалов.</p>'
                   '<table><tr><th>Гц</th><th>tinySA, дБм</th><th>RF Explorer, дБм</th>'
                   '<th>AR-DV1, S-метр</th><th>Зазор, мс</th><th>Расхождение, мс</th></tr>')
        used = {}
        for row in rows:
            page.write(f'<tr id="f{row["frequency_hz"]}"><td>{row["frequency_hz"]}</td>')
            for role in ROLES:
                ref = row['sources'].get(role)
                if ref:
                    key = anchor(ref)
                    used[key] = originals[(ref['stream_id'], ref['id'])]
                    page.write(f'<td><a href="#{key}">{ref["level"]}</a></td>')
                else:
                    page.write('<td>Нет измерения</td>')
            page.write(''.join(f'<td>{row[k] if row[k] is not None else "—"}</td>'
                               for k in ('gap_ms', 'midpoint_spread_ms')) + '</tr>')
        page.write('</table><h2>Оригиналы</h2>')
        for key, src in used.items():
            page.write(f'<section id="{escape(key)}"><h3>{escape(src["id"])}</h3><pre>')
            page.write(escape(json.dumps(src, ensure_ascii=False, indent=1)) + '</pre></section>')


def local_residuals(trace):
    """Difference from up to eight real neighbors on each side, including edge bins."""
    for i, level in enumerate(trace):
        neighbors = [v for v in trace[max(0, i-8):i] + trace[i+1:i+9] if v is not None]
        yield None if level is None or len(neighbors) < 4 else level - statistics.median(neighbors)


def recurring_bins(positions):
    """Screen index-dependent deviations across separate tunings, in each analyzer's native dB."""
    flags = []
    for (role, index), samples in sorted(positions.items()):
        if len(samples) < 20:
            continue
        center = statistics.median(v for v, _, _ in samples)
        if abs(center) < 6:
            continue
        hits = [(v, hz, href) for v, hz, href in samples if (v >= 6 if center > 0 else v <= -6)]
        if len(hits) * 2 < len(samples):
            continue
        refs = [hits[i] for i in sorted({0, len(hits)//2, len(hits)-1})]
        flags.append(dict(source=role, bin_index=index, direction='high' if center > 0 else 'low',
                          median_residual_db=center, windows=len(samples), matching_windows=len(hits),
                          examples=[dict(frequency_hz=hz, href=href) for _, hz, href in refs]))
    return flags


def sweep_shape(levels, trace):
    """Describe spatial variation of the native sweeps separately from their median trace."""
    flat = Counter(row[0] for row in levels if min(row) == max(row))
    return dict(sweeps=len(levels), flat_sweeps=sum(flat.values()),
                flat_levels=[dict(dbm=dbm, sweeps=count) for dbm, count in sorted(flat.items())],
                median_trace_span_db=max(trace) - min(trace))


def report(run, output):
    manifest = json.loads((run / 'run.json').read_bytes())
    low, high = manifest['start_hz'], manifest['stop_hz']
    plan = windows(low, high)
    check(manifest['schema'] == 1 and manifest['step_hz'] == STEP and manifest['windows'] == len(plan),
          'invalid grid manifest')
    rbw = manifest.get('rbw_hz', 10_000)
    committed = manifest['captured_windows']
    check(manifest['receive_path'] in PATHS and rbw in (10_000, 30_000)
          and type(committed) is int and 0 <= committed <= len(plan), 'invalid receiver configuration')
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    coverage = {role: set() for role in ROLES}
    triples, overlapping = set(), set()
    totals, exclusions, gaps = Counter(), Counter(), []
    links = []
    local_peaks = defaultdict(list)
    positions = defaultdict(list)
    shapes = {role: [] for role in ROLES[:2]}
    with (output / 'points.ndjson').open('w', encoding='utf-8') as dest:
        for number, (a, b) in enumerate(plan[:committed], 1):
            folder = run / f'{number:04d}'
            grid = list(range(a, b + STEP, STEP))
            readings, errors = read_window(folder, grid, manifest['receive_path'], rbw)
            exclusions.update(errors)
            totals.update({r: len(values) for r, values in readings.items()})
            originals = {(r.raw['stream_id'], r.raw['id']): r.raw for vs in readings.values() for r in vs}
            rows = list(window_rows(readings, grid))
            name = f'{number:04d}.html'
            write_page(output / name, rows, originals)
            links.append(f'<li><a href="{name}">{a:,}–{b:,} Гц</a></li>')
            # Process each native scale separately. Smaller AR-DV1 S-meter counts mean stronger reception.
            for role in ROLES:
                if not readings[role]:
                    continue
                if role == 'ar':
                    by_hz = defaultdict(list)
                    for item in readings[role]:
                        by_hz[item.raw['frequency_hz']].append(item.raw['level'])
                    trace = [statistics.median(by_hz[hz]) if hz in by_hz else None for hz in grid]
                else:
                    levels = [r.raw['levels'] for r in readings[role]]
                    trace = [statistics.median(column) for column in zip(*levels)]
                    shapes[role].append(dict(window=number, start_hz=a, stop_hz=b, href=name,
                                             **sweep_shape(levels, trace)))
                for j, delta in enumerate(local_residuals(trace)):
                    if delta is None:
                        continue
                    href = f'{name}#f{grid[j]}'
                    if role != 'ar':
                        positions[role, j].append((delta, grid[j], href))
                    sign = -1 if role == 'ar' else 1
                    if (0 < j < BINS-1 and trace[j-1] is not None and trace[j+1] is not None
                            and sign * delta > 0 and sign * trace[j] > sign * trace[j-1]
                            and sign * trace[j] >= sign * trace[j+1]):
                        local_peaks[role].append((sign * delta, grid[j], href, trace[j]))

            for row in rows:
                hz = row['frequency_hz']
                for role in row['sources']:
                    coverage[role].add(hz)
                if row['gap_ms'] is not None:
                    triples.add(hz)
                    gaps.append(row['midpoint_spread_ms'])
                    if row['gap_ms'] == 0:
                        overlapping.add(hz)
                dest.write(json.dumps(dict(window=number, **row), allow_nan=False) + '\n')
    expected = (high-low)//STEP + 1
    result = dict(expected_frequencies=expected, receive_path=manifest['receive_path'], archived_windows=len(links),
                  expected_windows=len(plan), tiny_rbw_requested_hz=rbw, original_counts=dict(totals), excluded=dict(exclusions),
                  frequencies={r: len(hz) for r, hz in coverage.items()}, three_sources=len(triples),
                  intersecting_intervals=len(overlapping), complete=len(triples) == expected,
                  max_midpoint_spread_ms=max(gaps, default=None),
                  median_midpoint_spread_ms=round(statistics.median(gaps), 6) if gaps else None)
    save(output / 'summary.json', result)
    shape_totals = {role: dict(windows=len(entries), sweeps=sum(e['sweeps'] for e in entries),
                               flat_sweeps=sum(e['flat_sweeps'] for e in entries),
                               flat_median_traces=sum(e['median_trace_span_db'] == 0 for e in entries))
                    for role, entries in shapes.items()}
    save(output / 'frame-quality.json', dict(totals=shape_totals, windows=shapes))
    patterns = recurring_bins(positions)
    save(output / 'bin-patterns.json', dict(minimum_windows=20, residual_threshold_db=6,
                                           minimum_fraction=0.5, candidates=patterns))
    ranked = []
    for role in ROLES:
        seen = set()
        for excess, freq, href, level in sorted(local_peaks[role], reverse=True):
            if freq in seen:
                continue
            seen.add(freq)
            item = dict(source=role, frequency_hz=freq, href=href)
            if role == 'ar':
                item.update(local_excess_s_meter_counts=excess, median_s_meter_count=level)
            else:
                item.update(local_excess_db=excess, median_dbm=level)
            ranked.append(item)
            if len(seen) == 15:
                break
    save(output / 'peaks.json', ranked)
    peak_links = []
    for peak in ranked:
        excess = (f"+{peak['local_excess_db']:.2f} дБ" if 'local_excess_db' in peak
                  else f"{peak['local_excess_s_meter_counts']:g} отсч. ниже соседних")
        peak_links.append(f'<li><a href="{peak["href"]}">{peak["frequency_hz"]:,} Гц</a> · '
                          f'{peak["source"]} · {excess}</li>')
    (output / 'index.html').write_text('<!doctype html><meta charset=utf-8><title>Общий диапазон</title>'
        '<h1>Совместный проход трёх приборов</h1>'
        + f'<p>Тракт: {escape(manifest["receive_path"])}. Три источника: {len(triples)} из {expected} частот. '
        + f'Частоты с пересечением интервалов: {len(overlapping)}.</p>'
        + '<p><a href="summary.json">Сводка</a> · <a href="points.ndjson">Все точки и ссылки на исходники</a></p>'
        + '<h2>Частоты для повтора</h2><p>Медиана по свипам одного прибора, превышение над соседними '
        + 'частотами до восьми точек в каждую сторону. Цифра служит для выбора частоты повторного измерения.</p>'
        + '<ol>' + ''.join(peak_links) + '</ol>'
        + f'<h2>Положение точки в свипе</h2><p>Повторяющихся отклонений: {len(patterns)}. '
        + 'Порог — 6 дБ одного знака как минимум в половине окон при наличии 20 окон. '
        + '<a href="bin-patterns.json">Индексы бинов и ссылки на примеры</a>.</p>'
        + '<h2>Свипы с одинаковым уровнем на всех частотах</h2><ul>'
        + ''.join(f'<li>{label}: {shape_totals[role]["flat_sweeps"]} из {shape_totals[role]["sweeps"]} '
                  f'исходных свипов. Медианный спектр ровный в {shape_totals[role]["flat_median_traces"]} '
                  f'из {shape_totals[role]["windows"]} окон.</li>' for role, label in
                  (('tiny', 'tinySA'), ('rf', 'RF Explorer'))) + '</ul>'
        + '<p>Для таких свипов прибор сообщил один уровень во всех 112 точках. '
        + '<a href="frame-quality.json">Уровни, число свипов и разброс медианного спектра по окнам</a>.</p>'
        + '<h2>Окна</h2><ol>' + ''.join(links) + '</ol>', encoding='utf-8')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(json.dumps(report(args.run, args.output), indent=2))
