import type { Comparison, DisplayNumbers, DisplaySweep } from './types';

export type SignalChangeKind = 'new' | 'missing';

export interface SignalChange {
  kind: SignalChangeKind;
  frequency_hz: number;
  index: number;
  level: number;
  baseline_level: number;
  delta: number;
  unit: string;
  source: 'comparison' | 'history';
}

export interface SignalChangesSummary {
  source: 'comparison' | 'history' | 'none';
  threshold: number;
  unit: string;
  changes: SignalChange[];
  newCount: number;
  missingCount: number;
}

export interface NearestSample {
  index: number;
  frequency_hz: number;
  level: number;
  unit: string;
}

export const DEFAULT_CHANGE_THRESHOLD_DB = 6;
export const DEFAULT_CHANGE_THRESHOLD_SMETER = 15;

function medianInPlace(buf: Float64Array, len: number): number {
  for (let i = 1; i < len; i++) {
    const v = buf[i];
    let j = i - 1;
    while (j >= 0 && buf[j] > v) {
      buf[j + 1] = buf[j];
      j--;
    }
    buf[j + 1] = v;
  }
  const mid = len >>> 1;
  return len & 1 ? buf[mid] : (buf[mid - 1] + buf[mid]) * 0.5;
}

function noiseFloor(levels: DisplayNumbers, lowerIsStronger: boolean): number {
  if (!levels.length) return 0;
  const step = Math.max(1, Math.floor(levels.length / 256));
  const sample = new Float64Array(Math.ceil(levels.length / step));
  let used = 0;
  for (let i = 0; i < levels.length; i += step) {
    const value = levels[i];
    if (Number.isFinite(value)) sample[used++] = value;
  }
  if (!used) return 0;
  const sorted = sample.subarray(0, used).sort();
  const idx = lowerIsStronger
    ? Math.min(sorted.length - 1, Math.floor(sorted.length * 0.75))
    : Math.floor(sorted.length * 0.25);
  return sorted[idx];
}

function clusterChanges(raw: SignalChange[], minSpacingHz: number): SignalChange[] {
  if (raw.length <= 1) return raw;
  const sorted = raw.slice().sort((a, b) => a.frequency_hz - b.frequency_hz);
  const out: SignalChange[] = [];
  for (const item of sorted) {
    const prev = out.at(-1);
    if (
      prev &&
      prev.kind === item.kind &&
      Math.abs(item.frequency_hz - prev.frequency_hz) <= minSpacingHz
    ) {
      if (Math.abs(item.delta) > Math.abs(prev.delta)) {
        out[out.length - 1] = item;
      }
    } else {
      out.push(item);
    }
  }
  return out;
}

function compatibleHistory(sweep: DisplaySweep, rows: readonly DisplaySweep[]): DisplaySweep[] {
  const firstHz = sweep.frequencies_hz[0];
  const lastHz = sweep.frequencies_hz.at(-1);
  const count = sweep.levels.length;
  return rows.filter(
    (row) =>
      row.id !== sweep.id &&
      row.stream_id === sweep.stream_id &&
      row.level_unit === sweep.level_unit &&
      row.levels.length === count &&
      row.frequencies_hz[0] === firstHz &&
      row.frequencies_hz.at(-1) === lastHz,
  );
}

/**
 * Display-only detection of newly appeared and disappeared signals.
 * Never modifies original sweep arrays or converts units.
 */
export function detectSignalChanges(
  sweep: DisplaySweep | undefined,
  options: {
    comparison?: Comparison;
    historyRows?: readonly DisplaySweep[];
    threshold?: number;
    maxMarkers?: number;
  } = {},
): SignalChangesSummary {
  const unit = sweep?.level_unit ?? 'dBm';
  const defaultThreshold =
    unit === 's_meter_count' ? DEFAULT_CHANGE_THRESHOLD_SMETER : DEFAULT_CHANGE_THRESHOLD_DB;
  const threshold =
    options.threshold !== undefined && Number.isFinite(options.threshold) && options.threshold > 0
      ? options.threshold
      : defaultThreshold;
  const maxMarkers = options.maxMarkers ?? 16;

  if (!sweep || sweep.levels.length < 2 || sweep.frequencies_hz.length !== sweep.levels.length) {
    return { source: 'none', threshold, unit, changes: [], newCount: 0, missingCount: 0 };
  }

  const lowerIsStronger = unit === 's_meter_count';
  const spanHz = (sweep.frequencies_hz.at(-1) ?? 0) - (sweep.frequencies_hz[0] ?? 0);
  const clusterSpacingHz = Math.max(1, spanHz / 80);
  const raw: SignalChange[] = [];

  if (options.comparison?.compatible && options.comparison.items.length > 0) {
    const items = options.comparison.items;
    const p50Values = items.map((i) => i.baseline_p50_dbm).filter(Number.isFinite);
    const floor = noiseFloor(p50Values, false);
    for (let i = 0; i < items.length; i++) {
      const item = items[i];
      if (
        !Number.isFinite(item.current_dbm) ||
        !Number.isFinite(item.baseline_p50_dbm) ||
        !Number.isFinite(item.baseline_p95_dbm)
      ) {
        continue;
      }
      const riseOverP95 = item.current_dbm - item.baseline_p95_dbm;
      const dropFromP50 = item.baseline_p50_dbm - item.current_dbm;
      if (riseOverP95 >= threshold) {
        raw.push({
          kind: 'new',
          frequency_hz: item.frequency_hz,
          index: i,
          level: item.current_dbm,
          baseline_level: item.baseline_p95_dbm,
          delta: riseOverP95,
          unit: 'dBm',
          source: 'comparison',
        });
      } else if (item.baseline_p50_dbm >= floor + threshold && dropFromP50 >= threshold) {
        raw.push({
          kind: 'missing',
          frequency_hz: item.frequency_hz,
          index: i,
          level: item.current_dbm,
          baseline_level: item.baseline_p50_dbm,
          delta: -dropFromP50,
          unit: 'dBm',
          source: 'comparison',
        });
      }
    }
    const clustered = clusterChanges(raw, clusterSpacingHz);
    const limited = clustered
      .slice()
      .sort((a, b) => Math.abs(b.delta) - Math.abs(a.delta))
      .slice(0, maxMarkers)
      .sort((a, b) => a.frequency_hz - b.frequency_hz);
    return {
      source: 'comparison',
      threshold,
      unit: 'dBm',
      changes: limited,
      newCount: limited.filter((c) => c.kind === 'new').length,
      missingCount: limited.filter((c) => c.kind === 'missing').length,
    };
  }

  const history = options.historyRows ? compatibleHistory(sweep, options.historyRows) : [];
  if (history.length < 3) {
    return { source: 'none', threshold, unit, changes: [], newCount: 0, missingCount: 0 };
  }

  // Use the older half (up to 16 rows) as the rolling display reference so a newly
  // appearing or disappearing signal stands out immediately before it becomes the norm.
  const olderCount = Math.max(2, Math.floor(history.length / 2));
  const referenceRows = history.slice(0, Math.min(olderCount, 16));
  const refLen = referenceRows.length;
  const count = sweep.levels.length;
  const baselineLevels = new Float64Array(count);
  const scratch = new Float64Array(refLen);
  for (let i = 0; i < count; i++) {
    for (let r = 0; r < refLen; r++) {
      scratch[r] = referenceRows[r].levels[i];
    }
    baselineLevels[i] = medianInPlace(scratch, refLen);
  }
  const floor = noiseFloor(baselineLevels, lowerIsStronger);

  for (let i = 0; i < count; i++) {
    const cur = sweep.levels[i];
    const base = baselineLevels[i];
    if (!Number.isFinite(cur) || !Number.isFinite(base)) continue;
    const strengthGain = lowerIsStronger ? base - cur : cur - base;
    const baseAboveFloor = lowerIsStronger ? floor - base : base - floor;
    if (strengthGain >= threshold) {
      raw.push({
        kind: 'new',
        frequency_hz: sweep.frequencies_hz[i],
        index: i,
        level: cur,
        baseline_level: base,
        delta: cur - base,
        unit,
        source: 'history',
      });
    } else if (baseAboveFloor >= threshold && strengthGain <= -threshold) {
      raw.push({
        kind: 'missing',
        frequency_hz: sweep.frequencies_hz[i],
        index: i,
        level: cur,
        baseline_level: base,
        delta: cur - base,
        unit,
        source: 'history',
      });
    }
  }

  const clustered = clusterChanges(raw, clusterSpacingHz);
  const limited = clustered
    .slice()
    .sort((a, b) => Math.abs(b.delta) - Math.abs(a.delta))
    .slice(0, maxMarkers)
    .sort((a, b) => a.frequency_hz - b.frequency_hz);
  return {
    source: 'history',
    threshold,
    unit,
    changes: limited,
    newCount: limited.filter((c) => c.kind === 'new').length,
    missingCount: limited.filter((c) => c.kind === 'missing').length,
  };
}

/** Find the closest measured point to a requested frequency using binary search. */
export function nearestSample(
  sweep: DisplaySweep | undefined,
  frequencyHz: number,
): NearestSample | undefined {
  if (!sweep || !sweep.frequencies_hz.length || !Number.isFinite(frequencyHz)) return undefined;
  const freqs = sweep.frequencies_hz;
  let lo = 0;
  let hi = freqs.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (freqs[mid] < frequencyHz) lo = mid + 1;
    else hi = mid;
  }
  let best = lo;
  if (lo > 0 && Math.abs(freqs[lo - 1] - frequencyHz) < Math.abs(freqs[lo] - frequencyHz)) {
    best = lo - 1;
  }
  return {
    index: best,
    frequency_hz: freqs[best],
    level: sweep.levels[best],
    unit: sweep.level_unit,
  };
}
