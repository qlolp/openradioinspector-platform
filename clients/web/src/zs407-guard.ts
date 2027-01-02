import { type Api, ApiError, ZS407_RECEIVE } from './api';
import type { Session, Sweep } from './types';
import { encodePathSegment, normalizeUTC } from './wire';
import { parseZs407Detail, type Zs407Detail } from './zs407-detail';

// Presentation model over the core's ZS407 journals. Every transition,
// severity and sound flag comes from the core (docs/api-v1.md).

export type Zs407Journal = 'smart' | 'guard';
export type Zs407Severity = 'info' | 'review' | 'alarm';

export interface Zs407Scope {
  sessionId: string;
  streamId: string;
  journal: Zs407Journal;
  priorityHz?: number;
}

export interface Zs407Change {
  key: string;
  episode: string;
  journal: Zs407Journal;
  sweepId: string;
  pass: number;
  window: number;
  sweepEndedAt: string;
  endedAt: string;
  sweepWindow: number;
  priorityScan: boolean;
  kind: string;
  hz: number;
  startHz: number;
  stopHz: number;
  levelDbm: number;
  referenceDbm: number;
  thresholdDbm: number;
  severity: Zs407Severity;
  sound: boolean;
  hits?: number;
  visits?: number;
  firstPass?: number;
  source?: string;
  reason?: string;
  rule?: string;
  detail?: Zs407Detail;
}

export interface Zs407Trace {
  frequenciesHz: number[];
  levels: number[];
  reference?: number[];
  thresholds?: number[];
  eventThreshold?: number;
  endedAt: string;
  window: number;
}

export interface Zs407PriorityCheck {
  targetHz: number;
  hz: number;
  levelDbm: number;
  thresholdDbm: number;
  exceeded: boolean;
  unstable: boolean;
  trace: Zs407Trace;
}

type Fields = Record<string, unknown>;
const fields = (v: unknown): Fields | undefined =>
  v && typeof v === 'object' && !Array.isArray(v) ? (v as Fields) : undefined;
const text = (v: unknown) => (typeof v === 'string' && v ? v : undefined);
const int = (v: unknown, low = 0, high = Number.MAX_SAFE_INTEGER): v is number =>
  typeof v === 'number' && Number.isSafeInteger(v) && v >= low && v <= high;
const num = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const stamp = (v: unknown) => {
  if (typeof v !== 'string') return undefined;
  try {
    return normalizeUTC(v);
  } catch {
    return undefined;
  }
};
const series = (v: unknown, length: number) =>
  Array.isArray(v) && v.length === length && v.every(num) ? (v as number[]) : undefined;

const SMART_KINDS = new Set([
  'new',
  'repeat',
  'confirmed',
  'persistent',
  'ended',
  'gone',
  'returned',
  'masked',
  'reception',
  'changed',
  'rule',
  'resolved',
]);
const GUARD_KINDS = new Set(['new', 'persistent', 'ended', 'gone', 'returned']);

export const ZS407_FULL_GRID = { startHz: 100_000, stopHz: 6_000_000_000, stepHz: 599_990 };
const FULL_POINTS = 10_001,
  FULL_WINDOWS = 35;

export function zs407PrioritySupported(form: { startHz: number; stopHz: number; stepHz: number }) {
  return (
    form.startHz === ZS407_FULL_GRID.startHz &&
    form.stopHz === ZS407_FULL_GRID.stopHz &&
    form.stepHz === ZS407_FULL_GRID.stepHz
  );
}

/** The core measures the grid point nearest to the requested frequency. */
export function zs407PriorityPoint(targetHz: number) {
  const { startHz, stepHz } = ZS407_FULL_GRID;
  return startHz + Math.floor((targetHz - startHz + stepHz / 2) / stepHz) * stepHz;
}

export function zs407Scope(session: Session): Zs407Scope {
  const stream = session.streams[0];
  const monitor = fields(stream.settings?.zs407_monitor);
  return {
    sessionId: session.id,
    streamId: stream.id,
    journal: monitor ? 'smart' : 'guard',
    priorityHz: int(monitor?.priority_hz) ? monitor.priority_hz : undefined,
  };
}

export function isZs407Sweep(s: Sweep | undefined, sessionId: string, streamId: string) {
  return (
    !!s &&
    s.session_id === sessionId &&
    s.stream_id === streamId &&
    s.level_unit === 'dBm' &&
    s.settings?.receive_profile === ZS407_RECEIVE &&
    s.settings.adapter === 'tinysa-serial' &&
    s.settings.simulated === false
  );
}

function parseChange(
  raw: unknown,
  journal: Zs407Journal,
  index: number,
  row: Pick<Zs407Change, 'sweepId' | 'pass' | 'sweepEndedAt' | 'sweepWindow'>,
  payload: Fields,
): Zs407Change | undefined {
  const e = fields(raw);
  if (!e) return undefined;
  const { kind, hz, level_dbm, reference_dbm, threshold_dbm } = e;
  if (
    typeof kind !== 'string' ||
    !(journal === 'smart' ? SMART_KINDS : GUARD_KINDS).has(kind) ||
    !int(hz, 1, ZS407_FULL_GRID.stopHz) ||
    !num(level_dbm) ||
    !num(reference_dbm) ||
    !num(threshold_dbm)
  )
    return undefined;
  const region =
    int(e.start_hz, 1, hz) && int(e.stop_hz, hz, ZS407_FULL_GRID.stopHz)
      ? { startHz: e.start_hz, stopHz: e.stop_hz }
      : { startHz: hz, stopHz: hz };
  const base = {
    ...region,
    ...row,
    key: `${row.sweepId}/${journal}/${index}`,
    journal,
    kind,
    hz,
    levelDbm: level_dbm,
    referenceDbm: reference_dbm,
    thresholdDbm: threshold_dbm,
    window: row.sweepWindow,
    endedAt: row.sweepEndedAt,
    priorityScan: false,
  };
  if (journal === 'guard') {
    // Same alerting rule as the original raw journal.
    const sound = kind === 'new' || kind === 'gone';
    return {
      ...base,
      episode: base.key,
      severity: sound ? 'review' : 'info',
      sound,
    };
  }
  const id = text(e.id);
  const severity = e.priority;
  if (
    !id ||
    (severity !== 'info' && severity !== 'review' && severity !== 'alarm') ||
    typeof e.sound !== 'boolean'
  )
    return undefined;
  const change: Zs407Change = {
    ...base,
    episode: id,
    severity,
    sound: e.sound,
    hits: int(e.hits, 0, 4) ? e.hits : undefined,
    visits: int(e.visits, 1, 4) ? e.visits : undefined,
    firstPass: int(e.first_pass, 1) ? e.first_pass : undefined,
    source: text(e.source),
    reason: text(e.reason),
    rule: text(e.rule),
    detail: e.detail === undefined ? undefined : parseZs407Detail(e.detail, hz),
  };
  if (e.priority_scan === true) {
    const endedAt = stamp(payload.priority_ended_at);
    if (!endedAt || !int(payload.priority_window, 1, FULL_WINDOWS)) return undefined;
    return { ...change, priorityScan: true, endedAt, window: payload.priority_window };
  }
  return change;
}

export interface Zs407Page {
  changes: Zs407Change[];
  skipped: number;
}

function collect(rows: unknown[], scope: Zs407Scope, page: Zs407Page) {
  for (const raw of rows) {
    const r = fields(raw);
    if (!r || r.session_id !== scope.sessionId) continue;
    const journal: Zs407Journal | undefined =
      r.event_type === 'zs407.smart'
        ? 'smart'
        : r.event_type === 'zs407.guard'
          ? 'guard'
          : undefined;
    if (!journal) continue;
    const p = fields(r.payload);
    if (p && typeof p.stream_id === 'string' && p.stream_id !== scope.streamId) continue;
    const sweepId = text(p?.sweep_id),
      sweepEndedAt = stamp(p?.ended_at);
    if (
      !p ||
      p.stream_id !== scope.streamId ||
      !sweepId ||
      !sweepEndedAt ||
      !int(p.pass, 1) ||
      !int(p.window, 1) ||
      !Array.isArray(p.events)
    ) {
      page.skipped++;
      continue;
    }
    const row = { sweepId, pass: p.pass, sweepEndedAt, sweepWindow: p.window };
    p.events.forEach((event, i) => {
      const change = parseChange(event, journal, i, row, p);
      if (change) page.changes.push(change);
      else page.skipped++;
    });
  }
}

const BATCH = 32;
const tooLarge = (e: unknown) =>
  e instanceof ApiError
    ? e.code === 'archive_query_budget' || e.code === 'response_budget'
    : e instanceof Error && /exceeds client limit|too large/i.test(e.message);

/** Read global history in (after, through], oldest first. */
async function readRange(
  api: Api,
  scope: Zs407Scope,
  after: number,
  through: number,
  signal?: AbortSignal,
): Promise<Zs407Page> {
  const page: Zs407Page = { changes: [], skipped: 0 };
  let cursor = after,
    batch = BATCH;
  while (cursor < through) {
    const limit = Math.min(batch, through - cursor);
    let rows: unknown;
    try {
      rows = await api.get(`/events/history?after=${cursor}&limit=${limit}`, signal);
    } catch (e) {
      if (limit > 1 && tooLarge(e) && !signal?.aborted) {
        batch = Math.max(1, Math.floor(limit / 2));
        continue;
      }
      throw e;
    }
    if (!Array.isArray(rows)) throw Error('Expected an API array');
    const kept: unknown[] = [];
    for (const row of rows) {
      const sequence = fields(row)?.sequence;
      if (!int(sequence) || sequence <= cursor) throw Error('Unexpected event history order');
      if (sequence > through) break;
      cursor = sequence;
      kept.push(row);
    }
    collect(kept, scope, page);
    if (!kept.length) break;
  }
  return page;
}

export async function zs407Watermark(api: Api, signal?: AbortSignal) {
  const health = await api.get<{ last_event_id?: unknown }>('/health', signal);
  if (!int(health?.last_event_id)) throw Error('Event history position is unavailable');
  return health.last_event_id;
}

export interface Zs407JournalPage extends Zs407Page {
  /** Upper bound for the next, older page; 0 at the start of the archive. */
  older: number;
}

/** /events/history is global and ascending, so walk it backwards in bounded steps. */
export async function readZs407Journal(
  api: Api,
  scope: Zs407Scope,
  through: number,
  signal?: AbortSignal,
  steps = 12,
): Promise<Zs407JournalPage> {
  const out: Zs407JournalPage = { changes: [], skipped: 0, older: through };
  for (let i = 0; i < steps && out.older > 0; i++) {
    const lower = Math.max(0, out.older - BATCH);
    const page = await readRange(api, scope, lower, out.older, signal);
    out.changes.push(...page.changes.reverse());
    out.skipped += page.skipped;
    out.older = lower;
    if (out.changes.filter((c) => c.journal === scope.journal).length >= 20) break;
  }
  return out;
}

const MAX_CATCH_UP = 256;
export async function followZs407(
  api: Api,
  scope: Zs407Scope,
  after: number,
  through: number,
  signal?: AbortSignal,
): Promise<Zs407Page & { gap: boolean }> {
  const from = Math.max(after, through - MAX_CATCH_UP);
  const page = await readRange(api, scope, from, through, signal);
  return { ...page, gap: from > after };
}

// ---- Episodes -------------------------------------------------------------

export interface Zs407Episode {
  id: string;
  latest: Zs407Change;
  peak: Zs407Change;
  accepted: boolean;
}

export function zs407Rank(c: Zs407Change) {
  if (c.severity === 'alarm') return 3;
  if (c.sound) return 2;
  return c.severity === 'review' ? 1 : 0;
}

/** An unreviewed escalation stays visible even if the condition has cleared. */
export const zs407Presented = (e: Zs407Episode) =>
  !e.accepted && zs407Rank(e.peak) > zs407Rank(e.latest) ? e.peak : e.latest;
export const zs407Pending = (e: Zs407Episode) => !e.accepted && zs407Rank(e.peak) > 0;

function ordered(list: Zs407Episode[]) {
  const weight = (e: Zs407Episode) => (e.accepted ? -1 : zs407Rank(e.peak));
  return list
    .sort((a, b) => weight(b) - weight(a) || b.latest.endedAt.localeCompare(a.latest.endedAt))
    .slice(0, 48);
}

const rising = (c: Zs407Change) => c.kind !== 'gone' && c.kind !== 'returned';

/** Raw changes carry no id and their peak may move, so match overlapping regions. */
function findEpisode(map: Map<string, Zs407Episode>, c: Zs407Change) {
  if (c.journal === 'smart') return map.get(c.episode);
  let found: Zs407Episode | undefined;
  for (const e of map.values()) {
    const o = e.latest;
    if (o.key === c.key) return e;
    if (
      o.journal === 'guard' &&
      o.window === c.window &&
      o.sweepId !== c.sweepId &&
      rising(o) === rising(c) &&
      o.startHz <= c.stopHz &&
      c.startHz <= o.stopHz &&
      (!found || o.endedAt > found.latest.endedAt)
    )
      found = e;
  }
  return found;
}

/** Apply changes oldest first. Returns the transitions that deserve a cue. */
export function applyZs407Changes(episodes: Zs407Episode[], changes: Zs407Change[]) {
  const map = new Map(episodes.map((e) => [e.id, e]));
  const cues: Zs407Change[] = [];
  for (const c of changes) {
    const old = findEpisode(map, c);
    if (!old) {
      map.set(c.episode, { id: c.episode, latest: c, peak: c, accepted: false });
      if (c.sound) cues.push(c);
    } else if (old.latest.key === c.key) {
      continue;
    } else if (c.journal === 'guard' && c.sound) {
      // Raw changes have no episode id: each fresh alarm reopens the card.
      map.set(old.id, { ...old, latest: c, peak: c, accepted: false });
      cues.push(c);
    } else if (zs407Rank(c) > zs407Rank(old.peak)) {
      map.set(old.id, { ...old, latest: c, peak: c, accepted: false });
      if (c.sound) cues.push(c);
    } else {
      map.set(old.id, { ...old, latest: c });
    }
  }
  return { episodes: ordered([...map.values()]), cues };
}

/** Only the transition the operator actually saw can be acknowledged. */
export function acknowledgeZs407(episodes: Zs407Episode[], seen: Zs407Episode[]) {
  const keys = new Map(seen.map((e) => [e.id, e.latest.key]));
  return ordered(
    episodes.map((e) => (keys.get(e.id) === e.latest.key ? { ...e, accepted: true } : e)),
  );
}

// ---- Measurements ---------------------------------------------------------

export function parseZs407Priority(
  sweep: Sweep,
  expectedHz?: number,
): Zs407PriorityCheck | undefined {
  const s = sweep.settings ?? {};
  const scan = fields(s.priority_scan),
    summary = fields(fields(s.smart_guard)?.priority);
  if (
    !scan ||
    !summary ||
    s.scan_step_hz !== ZS407_FULL_GRID.stepHz ||
    s.scan_total !== FULL_WINDOWS ||
    scan.level_unit !== 'dBm'
  )
    return undefined;
  const { index, target_hz } = scan;
  const { startHz, stopHz, stepHz } = ZS407_FULL_GRID;
  if (
    !int(index, 0, FULL_WINDOWS - 1) ||
    index === s.scan_index ||
    !int(target_hz, startHz, stopHz) ||
    (expectedHz !== undefined && target_hz !== expectedHz)
  )
    return undefined;
  const size = Math.floor(FULL_POINTS / FULL_WINDOWS),
    extra = FULL_POINTS % FULL_WINDOWS;
  const offset = index * size + Math.min(index, extra),
    count = size + (index < extra ? 1 : 0);
  const f = series(scan.frequencies_hz, count),
    levels = series(scan.levels, count);
  if (!f || !levels || !f.every((v, i) => v === startHz + (offset + i) * stepHz)) return undefined;
  const interval = fields(scan.interval);
  const start = stamp(interval?.started_at),
    end = stamp(interval?.ended_at),
    next = stamp(sweep.interval.started_at);
  if (!start || !end || !next || end < start || end > next || stamp(summary.ended_at) !== end)
    return undefined;
  const hz = zs407PriorityPoint(target_hz);
  const bin = f.indexOf(hz);
  const { level_dbm, threshold_dbm, exceeded } = summary;
  if (
    bin < 0 ||
    summary.hz !== hz ||
    !num(level_dbm) ||
    Math.abs(levels[bin] - level_dbm) > 1e-4 ||
    !num(threshold_dbm) ||
    typeof exceeded !== 'boolean'
  )
    return undefined;
  return {
    targetHz: target_hz,
    hz,
    levelDbm: level_dbm,
    thresholdDbm: threshold_dbm,
    exceeded,
    unstable: summary.window_unstable === true,
    trace: {
      frequenciesHz: f,
      levels,
      reference: series(summary.reference_dbm, count),
      endedAt: end,
      window: index + 1,
    },
  };
}

/** Resolve the measurement a change refers to, refusing mismatched evidence. */
export function zs407Evidence(sweep: Sweep, scope: Zs407Scope, c: Zs407Change): Zs407Trace {
  const mismatch = () => Error('Source evidence mismatch');
  if (
    !isZs407Sweep(sweep, scope.sessionId, scope.streamId) ||
    sweep.id !== c.sweepId ||
    stamp(sweep.interval.ended_at) !== c.sweepEndedAt ||
    sweep.settings.scan_pass !== c.pass ||
    sweep.settings.scan_index !== c.sweepWindow - 1
  )
    throw mismatch();
  let trace: Zs407Trace;
  if (c.priorityScan) {
    const check = parseZs407Priority(sweep, scope.priorityHz);
    if (!check || check.trace.window !== c.window || check.trace.endedAt !== c.endedAt)
      throw mismatch();
    trace = check.trace;
  } else {
    const n = sweep.levels.length;
    const f = series(sweep.frequencies_hz, n),
      levels = series(sweep.levels, n);
    if (!f || !levels || n < 2) throw mismatch();
    const smart = fields(sweep.settings.smart_guard);
    trace = {
      frequenciesHz: f,
      levels,
      reference: series(smart?.reference_dbm, n),
      // field_guard holds only the background rise curve.
      thresholds:
        smart?.window_unstable === true
          ? undefined
          : series(fields(sweep.settings.field_guard)?.thresholds_dbm, n),
      endedAt: c.sweepEndedAt,
      window: c.sweepWindow,
    };
  }
  const i = trace.frequenciesHz.indexOf(c.hz);
  if (i < 0 || (c.journal === 'smart' && Math.abs(trace.levels[i] - c.levelDbm) > 1e-4))
    throw mismatch();
  return { ...trace, eventThreshold: c.thresholdDbm };
}

export const zs407SweepPath = (scope: Zs407Scope, sweepId: string) =>
  `/sessions/${encodePathSegment(scope.sessionId)}/sweeps/${encodePathSegment(sweepId)}`;
