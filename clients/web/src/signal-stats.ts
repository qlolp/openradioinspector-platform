import type { FrequencyRange } from './spectrum-view';
import type { DisplaySweep } from './types';

export type SignalPatternKind =
  'continuous' | 'periodic' | 'quasi_periodic' | 'bursty' | 'transient' | 'below_threshold';

export interface SignalActivitySummary {
  frequency_hz: number;
  peak_level: number;
  unit: string;
  hits: number;
  total: number;
  occupancy_pct: number;
  bandwidth_hz: number;
  episodes: number;
  total_duration_s: number;
  median_period_s: number | null;
  pattern: SignalPatternKind;
}

export interface OccupancyTrack {
  bins: number[];
  threshold: number;
  unit: string;
  sweeps: number;
  findings: SignalActivitySummary[];
}

export interface DossierSource {
  session_id: string;
  stream_id: string;
  from: string | null;
  until: string | null;
  boundary: number;
  sweeps: number;
  frequency_hz: number;
  record_sha256: string;
}

export interface DossierConditions {
  session_id: string;
  stream_id: string;
  from: string | null;
  until: string | null;
  started_at: string;
  ended_at: string;
  duration_seconds: number;
  sweeps: number;
  covering_sweeps: number;
  frequency_hz: number;
  threshold_dbm: number;
  median_cycle_seconds: number | null;
  breaks: number;
}

export interface DossierLevels {
  exceeding_sweeps: number;
  min: number;
  median: number;
  max: number;
  max_sweep_id: string;
}

export interface DossierEpisodeWidth {
  bins: number;
  min_hz: number;
  max_hz: number;
  sweep_id: string;
  reaches_edge: boolean;
}

export interface DossierEpisodeEntry {
  from: string;
  until: string;
  seconds: number;
  sweeps: number;
  first_sweep_id: string;
  last_sweep_id: string;
  min_level: number;
  max_level: number;
  peak_sweep_id: string;
  width: DossierEpisodeWidth;
}

export interface DossierEpisodes {
  count: number;
  total_seconds: number;
  single_sweep: number;
  kept: number;
  list: DossierEpisodeEntry[];
  share: number;
}

export interface DossierSchedule {
  intervals: number;
  min_seconds: number;
  median_seconds: number;
  max_seconds: number;
  irregular: number;
  tolerance_percent: number;
}

export interface DossierDisclaimer {
  code: string;
  text: string;
}

export interface CandidateDossier {
  method: string;
  source: DossierSource;
  conditions: DossierConditions;
  levels: DossierLevels | null;
  episodes: DossierEpisodes;
  schedule: DossierSchedule | null;
  not_established: DossierDisclaimer[];
}

export interface CandidateDossierEnvelope {
  source: DossierSource;
  frequency_hz: number;
  threshold_dbm: number;
  max_gap_seconds: number | null;
  dossier: CandidateDossier;
}

function medianValue(values: number[]): number {
  if (!values.length) return 0;
  const sorted = values.slice().sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length & 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) * 0.5;
}

export function estimateNoiseThreshold(sweep?: DisplaySweep): number {
  if (!sweep || !sweep.levels.length) return -90;
  const step = Math.max(1, Math.floor(sweep.levels.length / 256));
  const sample = new Float64Array(Math.ceil(sweep.levels.length / step));
  let used = 0;
  for (let i = 0; i < sweep.levels.length; i += step) {
    const v = sweep.levels[i];
    if (Number.isFinite(v)) sample[used++] = v;
  }
  let med = 0;
  if (used > 0) {
    const sorted = sample.subarray(0, used).sort();
    const mid = used >> 1;
    med = used & 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) * 0.5;
  }
  if (sweep.level_unit === 's_meter_count') {
    return Math.round(med - 10);
  }
  return Math.round((med + 8) * 10) / 10;
}

export function classifyDossierPattern(dossier: CandidateDossier): {
  kind: SignalPatternKind;
  periodSeconds: number | null;
} {
  if (!dossier.levels || dossier.episodes.count === 0) {
    return { kind: 'below_threshold', periodSeconds: null };
  }
  if (dossier.episodes.share >= 0.85) {
    return { kind: 'continuous', periodSeconds: null };
  }
  if (dossier.schedule && dossier.schedule.intervals >= 2) {
    if (dossier.schedule.irregular === 0) {
      return { kind: 'periodic', periodSeconds: dossier.schedule.median_seconds };
    }
    if (dossier.schedule.irregular / dossier.schedule.intervals <= 0.34) {
      return { kind: 'quasi_periodic', periodSeconds: dossier.schedule.median_seconds };
    }
  }
  if (dossier.episodes.count === 1 && dossier.episodes.single_sweep === 1) {
    return { kind: 'transient', periodSeconds: null };
  }
  return {
    kind: 'bursty',
    periodSeconds: dossier.schedule ? dossier.schedule.median_seconds : null,
  };
}

/**
 * Display-only live occupancy & activity analyzer over the retained sweep buffer.
 * Never alters raw archived measurements; respects inverted s_meter_count units.
 */
export function computeOccupancyTrack(
  rows: readonly DisplaySweep[] | undefined,
  view: FrequencyRange,
  binCount = 80,
): OccupancyTrack {
  const newest = rows?.at(-1);
  if (!rows || rows.length < 2 || !newest || view.high <= view.low || binCount < 4) {
    return {
      bins: [],
      threshold: -90,
      unit: newest?.level_unit ?? 'dBm',
      sweeps: rows?.length ?? 0,
      findings: [],
    };
  }
  const unit = newest.level_unit;
  const inverted = unit === 's_meter_count';
  const compatible = rows.filter(
    (r) =>
      r.stream_id === newest.stream_id &&
      r.level_unit === unit &&
      r.frequencies_hz.length === newest.frequencies_hz.length &&
      r.frequencies_hz[0] === newest.frequencies_hz[0] &&
      r.frequencies_hz.at(-1) === newest.frequencies_hz.at(-1),
  );
  if (compatible.length < 2) {
    return {
      bins: [],
      threshold: estimateNoiseThreshold(newest),
      unit,
      sweeps: compatible.length,
      findings: [],
    };
  }
  const recent = compatible.slice(-64);
  const threshold = estimateNoiseThreshold(newest);
  const exceeds = (level: number) => (inverted ? level < threshold : level > threshold);
  const stronger = (a: number, b: number) => (inverted ? a < b : a > b);

  // 1. Visual occupancy heatmap strip over [view.low, view.high]
  const span = view.high - view.low;
  const binHits = new Uint16Array(binCount);
  const binCovered = new Uint16Array(binCount);
  const freqs = newest.frequencies_hz;
  const nPoints = freqs.length;

  // Map grid indices into view bins once (all compatible sweeps share the exact grid)
  const indexToBin = new Int16Array(nPoints).fill(-1);
  for (let i = 0; i < nPoints; i++) {
    const f = freqs[i];
    if (f < view.low || f > view.high) continue;
    indexToBin[i] = Math.min(binCount - 1, Math.floor(((f - view.low) / span) * binCount));
  }

  const total = recent.length;
  const pointHits = new Uint16Array(nPoints);
  const pointPeak = new Float64Array(nPoints).fill(inverted ? Infinity : -Infinity);
  const binSeenThisSweep = new Uint8Array(binCount);
  const binHitThisSweep = new Uint8Array(binCount);
  for (let s = 0; s < total; s++) {
    const levels = recent[s].levels;
    binSeenThisSweep.fill(0);
    binHitThisSweep.fill(0);
    for (let i = 0; i < nPoints; i++) {
      const b = indexToBin[i];
      if (b < 0) continue;
      binSeenThisSweep[b] = 1;
      const lv = levels[i];
      if (exceeds(lv)) {
        binHitThisSweep[b] = 1;
        pointHits[i]++;
        if (stronger(lv, pointPeak[i])) pointPeak[i] = lv;
      }
    }
    for (let b = 0; b < binCount; b++) {
      if (binSeenThisSweep[b]) binCovered[b]++;
      if (binHitThisSweep[b]) binHits[b]++;
    }
  }
  const bins = Array.from({ length: binCount }, (_, b) =>
    binCovered[b] > 0 ? Math.round((binHits[b] / binCovered[b]) * 100) : 0,
  );

  // 2. Per-grid-point occupancy, bandwidth clustering, episodes, and periodicity
  const stepHz = nPoints > 1 ? Math.max(1, (freqs[nPoints - 1] - freqs[0]) / (nPoints - 1)) : 1;
  const parsedTs = new Float64Array(total).fill(NaN);
  const tsAt = (idx: number): number => {
    let v = parsedTs[idx];
    if (Number.isNaN(v)) {
      const parsed = Date.parse(recent[idx].interval.ended_at);
      v = Number.isFinite(parsed) ? parsed : -Infinity;
      parsedTs[idx] = v;
    }
    return v;
  };
  const firstTs = tsAt(0);
  const lastTs = tsAt(total - 1);
  const avgCycleS =
    total >= 2 && Number.isFinite(firstTs) && Number.isFinite(lastTs)
      ? Math.max(0.1, (lastTs - firstTs) / 1000 / (total - 1))
      : 1;

  const findings: SignalActivitySummary[] = [];
  let i = 0;
  while (i < nPoints) {
    if (indexToBin[i] < 0 || pointHits[i] === 0) {
      i++;
      continue;
    }
    const startIdx = i;
    let bestIdx = i;
    while (i + 1 < nPoints && indexToBin[i + 1] >= 0 && pointHits[i + 1] > 0) {
      i++;
      if (
        pointHits[i] > pointHits[bestIdx] ||
        (pointHits[i] === pointHits[bestIdx] && stronger(pointPeak[i], pointPeak[bestIdx]))
      ) {
        bestIdx = i;
      }
    }
    const endIdx = i;
    const widthHz = Math.max(
      Math.round(stepHz),
      freqs[endIdx] - freqs[startIdx] + Math.round(stepHz),
    );

    // Trace episodes on bestIdx across recent sweeps
    let episodes = 0;
    let inEpisode = false;
    const episodeStartsS: number[] = [];
    for (let s = 0; s < total; s++) {
      const hit = exceeds(recent[s].levels[bestIdx]);
      if (hit && !inEpisode) {
        episodes++;
        inEpisode = true;
        const ts = tsAt(s);
        if (Number.isFinite(ts)) episodeStartsS.push(ts / 1000);
      } else if (!hit) {
        inEpisode = false;
      }
    }
    const hits = pointHits[bestIdx];
    const occPct = Math.round((hits / total) * 100);
    let medianPeriodS: number | null = null;
    let pattern: SignalPatternKind = 'bursty';
    if (occPct >= 85) {
      pattern = 'continuous';
    } else if (episodes === 1 && hits === 1) {
      pattern = 'transient';
    } else if (episodeStartsS.length >= 3) {
      const intervals: number[] = [];
      for (let k = 1; k < episodeStartsS.length; k++) {
        const dt = episodeStartsS[k] - episodeStartsS[k - 1];
        if (dt > 0) intervals.push(dt);
      }
      if (intervals.length >= 2) {
        const med = medianValue(intervals);
        medianPeriodS = Math.round(med * 10) / 10;
        const irregular = intervals.filter((dt) => Math.abs(dt - med) > med * 0.15).length;
        if (irregular === 0) pattern = 'periodic';
        else if (irregular / intervals.length <= 0.34) pattern = 'quasi_periodic';
      }
    }

    findings.push({
      frequency_hz: freqs[bestIdx],
      peak_level: pointPeak[bestIdx],
      unit,
      hits,
      total,
      occupancy_pct: occPct,
      bandwidth_hz: widthHz,
      episodes,
      total_duration_s: Math.round(hits * avgCycleS * 10) / 10,
      median_period_s: medianPeriodS,
      pattern,
    });
    i++;
  }

  findings.sort((a, b) => {
    if (b.occupancy_pct !== a.occupancy_pct) return b.occupancy_pct - a.occupancy_pct;
    return inverted ? a.peak_level - b.peak_level : b.peak_level - a.peak_level;
  });

  return {
    bins,
    threshold,
    unit,
    sweeps: total,
    findings: findings.slice(0, 8),
  };
}
