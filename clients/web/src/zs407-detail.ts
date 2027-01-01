import type { Interval, Sweep } from './types';
import { normalizeUTC } from './wire';

// Mirrors the v1 contract of `settings.detail_scan` and `event.detail`
// (docs/api-v1.md). The client only validates; analysis stays in the core.
const MIN_HZ = 100_000;
const MAX_HZ = 6_000_000_000;
const OVERVIEW_STEP_HZ = 599_990;
const HALF_CELL_HZ = OVERVIEW_STEP_HZ / 2;
const STEP_HZ = 30_000;
const POINTS = 161;
const SPAN_HZ = (POINTS - 1) * STEP_HZ;
export const ZS407_DETAIL_LIMIT = 6;

export type Zs407DetailShape = 'compact' | 'band' | 'broad';
type Base = { stepHz: number; endedAt?: string };
export type Zs407Detail =
  | (Base & {
      status: 'peak';
      peakHz: number;
      peakDbm: number;
      span?: { widthHz: number; shape: Zs407DetailShape };
    })
  | (Base & { status: 'not_seen' | 'ambiguous' | 'unavailable' });

export interface Zs407DetailScan {
  interval: Interval;
  targetHz: number;
  frequenciesHz: number[];
  levels: number[];
  levelUnit: 'dBm';
  rbwRequestedHz: number;
  qualification: unknown;
}

export interface Zs407DetailRecord {
  key: string;
  pass?: number;
  event: {
    kind: string;
    hz: number;
    levelDbm?: number;
    endedAt: string;
    rule?: string;
    source?: string;
    reason?: string;
  };
  detail: Zs407Detail;
  scan?: Zs407DetailScan;
}

type Fields = Record<string, unknown>;
const fields = (v: unknown): Fields | undefined =>
  v && typeof v === 'object' && !Array.isArray(v) ? (v as Fields) : undefined;
const text = (v: unknown) => (typeof v === 'string' && v ? v : undefined);
const integer = (v: unknown, low: number, high: number): v is number =>
  typeof v === 'number' && Number.isSafeInteger(v) && v >= low && v <= high;
const level = (v: unknown): v is number =>
  typeof v === 'number' && Number.isFinite(v) && v >= -400 && v <= 200;
const stamp = (v: unknown) => {
  if (typeof v !== 'string') return undefined;
  try {
    return normalizeUTC(v);
  } catch {
    return undefined;
  }
};
const shapeFor = (width: number): Zs407DetailShape =>
  width <= 180_000 ? 'compact' : width < 1_000_000 ? 'band' : 'broad';

/** The core refines peaks only on the standard full-band grid with a site profile. */
export function zs407DetailEligible(form: {
  startHz: number;
  stopHz: number;
  stepHz: number;
  rbwHz: number;
  ultra: boolean;
  siteEnabled: boolean;
}) {
  return (
    form.siteEnabled &&
    form.ultra &&
    form.startHz === MIN_HZ &&
    form.stopHz === MAX_HZ &&
    form.stepHz === OVERVIEW_STEP_HZ &&
    form.rbwHz === 850_000
  );
}

/** Unknown or damaged evidence is dropped without affecting the original event. */
export function parseZs407Detail(raw: unknown, targetHz: number): Zs407Detail | undefined {
  const d = fields(raw);
  if (!d || d.version !== 1 || d.step_hz !== STEP_HZ) return undefined;
  const endedAt = text(d.ended_at);
  if (d.ended_at !== undefined && !stamp(endedAt)) return undefined;
  const base: Base = { stepHz: STEP_HZ, ...(endedAt ? { endedAt } : {}) };
  const hasSpan = d.width_hz !== undefined || d.shape !== undefined;
  if (d.status === 'peak') {
    if (
      !integer(d.peak_hz, MIN_HZ, MAX_HZ) ||
      Math.abs(d.peak_hz - targetHz) > HALF_CELL_HZ ||
      !level(d.peak_dbm)
    )
      return undefined;
    const peak = { ...base, status: 'peak' as const, peakHz: d.peak_hz, peakDbm: d.peak_dbm };
    if (!hasSpan) return peak;
    const width = d.width_hz;
    if (!integer(width, 2 * STEP_HZ, SPAN_HZ - 1) || width % STEP_HZ !== 0) return undefined;
    const shape = shapeFor(width);
    return d.shape === shape ? { ...peak, span: { widthHz: width, shape } } : undefined;
  }
  if (hasSpan || d.peak_hz !== undefined || d.peak_dbm !== undefined) return undefined;
  if (d.status === 'not_seen' || d.status === 'ambiguous' || d.status === 'unavailable')
    return { ...base, status: d.status };
  return undefined;
}

export function parseZs407DetailScan(
  raw: unknown,
  eventId: string,
  targetHz: number,
  detail: Zs407Detail,
): Zs407DetailScan | undefined {
  const s = fields(raw);
  if (
    !s ||
    detail.status === 'unavailable' ||
    s.version !== 1 ||
    s.event_id !== eventId ||
    s.target_hz !== targetHz ||
    s.step_hz !== STEP_HZ ||
    s.level_unit !== 'dBm' ||
    !integer(s.rbw_requested_hz, 1, MAX_HZ)
  )
    return undefined;
  const interval = fields(s.interval);
  const start = stamp(interval?.started_at),
    end = stamp(interval?.ended_at);
  if (!start || !end || end < start) return undefined;
  if (detail.endedAt && stamp(detail.endedAt) !== end) return undefined;
  const hz = s.frequencies_hz,
    levels = s.levels;
  if (!Array.isArray(hz) || !Array.isArray(levels)) return undefined;
  if (hz.length !== POINTS || levels.length !== POINTS) return undefined;
  const first = Math.min(Math.max(targetHz - SPAN_HZ / 2, MIN_HZ), MAX_HZ - SPAN_HZ);
  if (!hz.every((f, i) => f === first + i * STEP_HZ) || !levels.every(level)) return undefined;
  if (detail.status === 'peak') {
    const i = hz.indexOf(detail.peakHz);
    if (i < 0 || levels[i] !== detail.peakDbm) return undefined;
  }
  return {
    interval: { started_at: start, ended_at: end },
    targetHz,
    frequenciesHz: hz as number[],
    levels: levels as number[],
    levelUnit: 'dBm',
    rbwRequestedHz: s.rbw_requested_hz,
    qualification: s.measurement_qualification,
  };
}

/** Evidence found in chronologically ordered sweeps, newest first. */
export function extractZs407Details(sweeps: Sweep[]): Zs407DetailRecord[] {
  const out: Zs407DetailRecord[] = [];
  for (let i = sweeps.length - 1; i >= 0; i--) {
    const sweep = sweeps[i];
    const events = fields(sweep.settings?.smart_guard)?.events;
    if (!Array.isArray(events)) continue;
    for (const raw of events) {
      const ev = fields(raw);
      const id = text(ev?.id);
      if (!ev || !id || ev.detail === undefined || !integer(ev.hz, MIN_HZ, MAX_HZ)) continue;
      const detail = parseZs407Detail(ev.detail, ev.hz);
      if (!detail) continue;
      const priority =
        ev.priority_scan === true
          ? text(fields(fields(sweep.settings.priority_scan)?.interval)?.ended_at)
          : undefined;
      const pass = sweep.settings.scan_pass;
      out.push({
        // Episode ids repeat across passes, so the sweep is part of the key.
        key: `${sweep.id}/${id}`,
        pass: typeof pass === 'number' ? pass : undefined,
        event: {
          kind: text(ev.kind) ?? 'exceedance',
          hz: ev.hz,
          levelDbm: level(ev.level_dbm) ? ev.level_dbm : undefined,
          endedAt: priority ?? sweep.interval.ended_at,
          rule: text(ev.rule),
          source: text(ev.source),
          reason: text(ev.reason),
        },
        detail,
        scan: parseZs407DetailScan(sweep.settings.detail_scan, id, ev.hz, detail),
      });
    }
  }
  return out.slice(0, ZS407_DETAIL_LIMIT);
}

/** Keep evidence on screen after its sweep leaves the polled window. */
export function mergeZs407Details(
  kept: Zs407DetailRecord[],
  fresh: Zs407DetailRecord[],
): Zs407DetailRecord[] {
  const known = new Set(kept.map((r) => r.key));
  const added = fresh.filter((r) => !known.has(r.key));
  return added.length ? [...added, ...kept].slice(0, ZS407_DETAIL_LIMIT) : kept;
}
