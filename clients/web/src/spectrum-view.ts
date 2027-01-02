import type { DisplaySweep, DisplayNumbers } from './types';

export interface FrequencyRange {
  low: number;
  high: number;
}
export interface LevelRange {
  low: number;
  high: number;
}
export function sourceRange(sweep?: Pick<DisplaySweep, 'frequencies_hz'>): FrequencyRange {
  const low = sweep?.frequencies_hz[0] ?? 88_000_000;
  const high = sweep?.frequencies_hz.at(-1) ?? 108_000_000;
  return high > low ? { low, high } : { low: Math.max(0, low - 1), high: low + 1 };
}
export function clampRange(requested: FrequencyRange, full: FrequencyRange): FrequencyRange {
  const available = full.high - full.low;
  if (
    !Number.isFinite(requested.low) ||
    !Number.isFinite(requested.high) ||
    requested.high <= requested.low
  )
    return { ...full };
  const width = Math.min(
    available,
    Math.max(Math.min(1, available), requested.high - requested.low),
  );
  const low = Math.max(full.low, Math.min(full.high - width, requested.low));
  return { low, high: low + width };
}
export function zoomRange(
  view: FrequencyRange,
  full: FrequencyRange,
  factor: number,
  anchor = 0.5,
): FrequencyRange {
  if (!Number.isFinite(factor) || factor <= 0) return { ...full };
  const at = Math.min(1, Math.max(0, anchor));
  const span = view.high - view.low;
  const width = Math.min(
    full.high - full.low,
    Math.max(Math.min(1, full.high - full.low), span * factor),
  );
  const low = view.low + span * at - width * at;
  return clampRange({ low, high: low + width }, full);
}
export function panRange(
  view: FrequencyRange,
  full: FrequencyRange,
  delta: number,
): FrequencyRange {
  return Number.isFinite(delta)
    ? clampRange({ low: view.low + delta, high: view.high + delta }, full)
    : { ...view };
}
/**
 * Two-finger multi-touch pinch-zoom + simultaneous midpoint pan.
 * Preserves the frequency initially located under `startMidFraction` at `currentMidFraction`.
 */
export function computePinchRange(
  startView: FrequencyRange,
  full: FrequencyRange,
  startDistancePx: number,
  currentDistancePx: number,
  startMidFraction: number,
  currentMidFraction: number,
): FrequencyRange {
  if (
    !Number.isFinite(startDistancePx) ||
    !Number.isFinite(currentDistancePx) ||
    startDistancePx <= 0 ||
    currentDistancePx <= 0
  ) {
    return { ...startView };
  }
  const fullSpan = full.high - full.low;
  const startSpan = startView.high - startView.low;
  if (fullSpan <= 0 || startSpan <= 0) return { ...full };
  const safeStartDist = Math.max(12, startDistancePx);
  const safeCurrentDist = Math.max(12, currentDistancePx);
  const scale = safeStartDist / safeCurrentDist;
  const nextSpan = Math.min(fullSpan, Math.max(Math.min(1, fullSpan), startSpan * scale));
  const m0 = Math.min(1, Math.max(0, startMidFraction));
  const m1 = Math.min(1, Math.max(0, currentMidFraction));
  const anchorHz = startView.low + m0 * startSpan;
  const nextLow = anchorHz - m1 * nextSpan;
  return clampRange({ low: nextLow, high: nextLow + nextSpan }, full);
}
const DBM_LOW = -130,
  DBM_HIGH = 10,
  TRACE_LIMIT = 4096;
export function sourceLevels(sweep?: DisplaySweep): LevelRange {
  if (!sweep || sweep.level_unit === 'dBm') return { low: DBM_LOW, high: DBM_HIGH };
  let low = Infinity,
    high = -Infinity;
  for (const level of sweep.levels) {
    low = Math.min(low, level);
    high = Math.max(high, level);
  }
  const padding = Math.max(1, (high / 2 - low / 2) / 10);
  return {
    low: Math.max(-Number.MAX_VALUE, low - padding),
    high: Math.min(Number.MAX_VALUE, high + padding),
  };
}
function levelPosition(level: number, bounds: LevelRange): number {
  const span = bounds.high - bounds.low;
  const relative = Number.isFinite(span)
    ? (level - bounds.low) / span
    : (level / 2 - bounds.low / 2) / (bounds.high / 2 - bounds.low / 2);
  // GPU clipping is display only. Bound extreme off-axis coordinates before f32
  // conversion; original f64 arrays and the source peak remain untouched.
  return Math.max(-1e6, Math.min(1e6, relative * 2 - 1));
}
function lowerBound(values: DisplayNumbers, target: number, after = false) {
  let first = 0,
    last = values.length;
  while (first < last) {
    const mid = (first + last) >>> 1;
    if (values[mid] < target || (after && values[mid] === target)) first = mid + 1;
    else last = mid;
  }
  return first;
}
/** CPU projection uses local f64 Hz offsets; absolute Hz never enter float32. */
export function traceVertices(
  frequencies: DisplayNumbers,
  levels: DisplayNumbers,
  view: FrequencyRange,
  bounds: LevelRange,
  limit = TRACE_LIMIT,
): Float32Array {
  if (!frequencies.length || frequencies.length !== levels.length || limit < 4)
    return new Float32Array();
  const first = lowerBound(frequencies, view.low),
    end = lowerBound(frequencies, view.high, true);
  const boundary = (hz: number, index: number) => {
    const a = index - 1,
      b = index;
    const fraction = (hz - frequencies[a]) / (frequencies[b] - frequencies[a]);
    const ya = levelPosition(levels[a], bounds),
      yb = levelPosition(levels[b], bounds);
    return ya + (yb - ya) * fraction;
  };
  const left = first > 0 && first < frequencies.length && frequencies[first] > view.low;
  const right = end > 0 && end < frequencies.length && frequencies[end - 1] < view.high;
  const budget = limit - Number(left) - Number(right);
  // Most traces already fit. Project directly to the final buffer, preserving
  // the original f64 operations and rounding only when writing each vertex.
  let indices: number[] | undefined;
  if (end - first > budget && budget === 2) {
    let peak = first;
    for (let i = first + 1; i < end; i++) if (levels[i] > levels[peak]) peak = i;
    indices = peak === first ? [first, end - 1] : [first, peak];
  } else if (end - first > budget) {
    // Display-only bucket maxima retain first ties and the global visible peak.
    const selected = new Set([first, end - 1]);
    for (let bucket = 0; bucket < budget - 2; bucket++) {
      const start = first + Math.floor((bucket * (end - first)) / (budget - 2));
      const stop = first + Math.floor(((bucket + 1) * (end - first)) / (budget - 2));
      let peak = start;
      for (let i = start + 1; i < stop; i++) if (levels[i] > levels[peak]) peak = i;
      selected.add(peak);
    }
    indices = [...selected].sort((a, b) => a - b);
  }
  const count = indices?.length ?? Math.max(0, end - first);
  const output = new Float32Array(2 * (count + Number(left) + Number(right)));
  let offset = 0;
  if (left) {
    output[offset++] = -1;
    output[offset++] = boundary(view.low, first);
  }
  for (let j = 0; j < count; j++) {
    const i = indices ? indices[j] : first + j;
    output[offset++] = ((frequencies[i] - view.low) / (view.high - view.low)) * 2 - 1;
    output[offset++] = levelPosition(levels[i], bounds);
  }
  if (right) {
    output[offset++] = 1;
    output[offset] = boundary(view.high, end);
  }
  return output;
}

// Skip a Canvas line join only if the original samples prove it redundant.
// A power of two changes the exponent only. Reject non-integral results rather
// than rounding, so the products are exact integers or the point stays.
function straight(hz: DisplayNumbers, levels: DisplayNumbers, i: number, minGap: number) {
  const a = levels[i - 1],
    b = levels[i],
    c = levels[i + 1];
  if (!(
    a >= DBM_LOW &&
    a <= DBM_HIGH &&
    b >= DBM_LOW &&
    b <= DBM_HIGH &&
    c >= DBM_LOW &&
    c <= DBM_HIGH
  ))
    return false;
  const x = hz[i - 1],
    y = hz[i],
    z = hz[i + 1];
  if (!(Number.isSafeInteger(x) && Number.isSafeInteger(y) && Number.isSafeInteger(z) && x >= 0))
    return false;
  const left = y - x,
    right = z - y;
  if (left <= minGap || right <= minGap) return false;
  if (a === b && b === c) return true;
  const scale = 65536;
  if (!(Number.isInteger(a * scale) && Number.isInteger(b * scale) && Number.isInteger(c * scale)))
    return false;
  const lhs = (b - a) * scale * right,
    rhs = (c - b) * scale * left;
  return lhs === rhs && Number.isSafeInteger(lhs) && Number.isSafeInteger(rhs);
}

/** Project the full dBm source for Canvas only. No change to display DTOs or GL. */
export function canvasSignalVertices(
  sweep: Pick<DisplaySweep, 'frequencies_hz' | 'levels' | 'level_unit'>,
  view: FrequencyRange,
  bounds: LevelRange,
): Float32Array {
  const { frequencies_hz: hz, levels } = sweep;
  const n = hz.length;
  const span = view.high - view.low;
  if (
    sweep.level_unit !== 'dBm' ||
    bounds.low !== DBM_LOW ||
    bounds.high !== DBM_HIGH ||
    n < 3 ||
    n > TRACE_LIMIT ||
    n !== levels.length ||
    view.low !== hz[0] ||
    view.high !== hz[n - 1] ||
    !Number.isSafeInteger(span) ||
    span <= 0
  )
    return traceVertices(hz, levels, view, bounds);
  // Reject X gaps close enough to collapse into one projected float32.
  // An eligible nonzero Y step is at least 2/140/65536 in normalized units.
  const minGap = span * 2 ** -23;
  // Noisy traces seldom have a straight segment. Bound the probe cost before
  // committing to a full per-point check. Missed runs only cost extra joins.
  const step = Math.max(1, Math.ceil((n - 2) / 32));
  let needed = step === 1 ? 1 : 4;
  for (let i = 1; i < n - 1 && needed; i += step) if (straight(hz, levels, i, minGap)) needed--;
  if (needed) return traceVertices(hz, levels, view, bounds);
  const vertices = new Float32Array(n * 2);
  let used = 0;
  for (let i = 0; i < n; i++) {
    if (i > 0 && i < n - 1 && straight(hz, levels, i, minGap)) continue;
    vertices[used++] = ((hz[i] - view.low) / span) * 2 - 1;
    vertices[used++] = levelPosition(levels[i], bounds);
  }
  return vertices.subarray(0, used);
}

export function peakPosition(
  sweep: DisplaySweep,
  view: FrequencyRange,
  bounds: LevelRange,
): [number, number] | undefined {
  const hz = sweep.peak.frequency_hz;
  if (hz < view.low || hz > view.high) return;
  return [
    ((hz - view.low) / (view.high - view.low)) * 2 - 1,
    Math.max(-1, Math.min(1, levelPosition(sweep.peak.level, bounds))),
  ];
}

/** One display texture row. Bucket maxima keep even a one-point source peak. */
export function waterfallPixels(
  sweep: DisplaySweep,
  width = 1024,
  band?: FrequencyRange,
): Uint8Array<ArrayBuffer> {
  const output = new Uint8Array(width * 4),
    maxima = new Float64Array(width);
  maxima.fill(-Infinity);
  const sweepLow = sweep.frequencies_hz[0],
    sweepHigh = sweep.frequencies_hz.at(-1)!;
  const low = band?.low ?? sweepLow,
    high = band?.high ?? sweepHigh;
  for (let i = 0; i < sweep.levels.length; i++) {
    if (sweep.frequencies_hz[i] < low || sweep.frequencies_hz[i] > high) continue;
    const bucket = Math.min(
      width - 1,
      Math.floor(((sweep.frequencies_hz[i] - low) / (high - low || 1)) * width),
    );
    if (sweep.levels[i] > maxima[bucket]) maxima[bucket] = sweep.levels[i];
  }
  let point = 0;
  const bounds = sourceLevels(sweep);
  for (let x = 0; x < width; x++) {
    const hz = low + ((high - low) * x) / Math.max(1, width - 1);
    if (
      band &&
      maxima[x] === -Infinity &&
      (!sweep.frequencies_hz.length || hz < sweepLow || hz > sweepHigh)
    ) {
      output[x * 4 + 3] = 255;
      continue;
    }
    while (
      point + 1 < sweep.levels.length &&
      Math.abs(sweep.frequencies_hz[point + 1] - hz) < Math.abs(sweep.frequencies_hz[point] - hz)
    )
      point++;
    const value = maxima[x] === -Infinity ? sweep.levels[point] : maxima[x];
    const heat = Math.max(
      0,
      Math.min(
        1,
        sweep.level_unit === 'dBm' ? (value + 120) / 100 : (levelPosition(value, bounds) + 1) / 2,
      ),
    );
    output[x * 4] = Math.min(255, Math.max(0, heat - 0.42) * 440);
    output[x * 4 + 1] = Math.min(255, heat * 390);
    output[x * 4 + 2] = Math.max(35, 110 + heat * 140 - Math.max(0, heat - 0.6) * 500);
    output[x * 4 + 3] = 255;
  }
  return output;
}
