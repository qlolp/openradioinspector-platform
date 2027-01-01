import { guardEvent, guardSession, guardSweep } from './zs407-detail-fixture';

// Synthetic full-grid sweeps and journal rows shaped like the core's output.
const STEP = 599_990;
export const PRIORITY_HZ = 433_900_000;
const PRIORITY_BIN = Math.round((PRIORITY_HZ - 100_000) / STEP);
export const PRIORITY_POINT = 100_000 + PRIORITY_BIN * STEP;

export const prioritySession = {
  ...guardSession,
  streams: [
    {
      ...guardSession.streams[0],
      settings: {
        ...guardSession.streams[0].settings,
        zs407_monitor: {
          ...guardSession.streams[0].settings.zs407_monitor,
          priority_hz: PRIORITY_HZ,
        },
      },
    },
  ],
};

export function gridWindow(index: number) {
  const offset = index * 285 + Math.min(index, 26);
  const count = 285 + (index < 26 ? 1 : 0);
  return Array.from({ length: count }, (_, i) => 100_000 + (offset + i) * STEP);
}
const noise = (i: number) => -102 + ((i * 37) % 11) * 0.5;
const bump = (i: number, at: number, top: number) => top - Math.abs(i - at) * 9;

export function alarmEvent(extra: Record<string, unknown> = {}) {
  return {
    ...guardEvent(),
    kind: 'rule',
    priority: 'alarm',
    sound: true,
    hits: 3,
    visits: 4,
    mask: 7,
    rule: 'FM control',
    source: '',
    reason: '',
    ...extra,
  };
}

export function priorityEvent(extra: Record<string, unknown> = {}) {
  return alarmEvent({
    id: 'w2-5-151',
    kind: 'confirmed',
    priority: 'review',
    rule: '',
    hz: PRIORITY_POINT,
    start_hz: PRIORITY_POINT,
    stop_hz: PRIORITY_POINT,
    level_dbm: -70,
    priority_scan: true,
    ...extra,
  });
}

export function fullSweep(n: number, events: unknown[] = [], withPriority = true) {
  const sweep = guardSweep(n);
  const f = gridWindow(0);
  const reference = f.map((_, i) => Math.max(noise(i), bump(i, 150, -72)));
  const levels = reference.map((v, i) => Math.max(v + (i % 3) * 0.5, bump(i, 159, -60)));
  const pf = gridWindow(2);
  const pbin = pf.indexOf(PRIORITY_POINT);
  const pref = pf.map((_, i) => noise(i));
  const start = Date.parse(sweep.interval.started_at);
  const interval = {
    started_at: new Date(start - 5000).toISOString(),
    ended_at: new Date(start - 2000).toISOString(),
  };
  return {
    ...sweep,
    frequencies_hz: f,
    levels,
    settings: {
      ...sweep.settings,
      scan_index: 0,
      scan_step_hz: STEP,
      field_guard: {
        version: 1,
        learn: 4,
        completed: 4,
        armed: true,
        events: [],
        thresholds_dbm: reference.map((v) => v + 15),
      },
      smart_guard: {
        version: 1,
        phase: 'armed',
        completed: 4,
        required: 4,
        reference_dbm: reference,
        events,
        ...(withPriority
          ? {
              priority: {
                hz: PRIORITY_POINT,
                level_dbm: -70,
                threshold_dbm: -85,
                exceeded: true,
                ended_at: interval.ended_at,
                window_unstable: false,
                reference_dbm: pref,
              },
            }
          : {}),
      },
      ...(withPriority
        ? {
            priority_scan: {
              index: 2,
              target_hz: PRIORITY_HZ,
              after_pass: 4 + n,
              interval,
              level_unit: 'dBm',
              frequencies_hz: pf,
              levels: pref.map((v, i) => Math.max(v, bump(i, pbin, -70))),
              instrument_settings: {},
            },
          }
        : {}),
    } as Record<string, unknown>,
  };
}

export function journalRow(
  sequence: number,
  sweep: ReturnType<typeof fullSweep>,
  events: unknown[],
  type = 'zs407.smart',
) {
  const scan = sweep.settings.priority_scan as { interval: { ended_at: string } } | undefined;
  return {
    sequence,
    event_type: type,
    occurred_at: sweep.interval.ended_at,
    session_id: sweep.session_id,
    payload: {
      stream_id: sweep.stream_id,
      sweep_id: sweep.id,
      ended_at: sweep.interval.ended_at,
      pass: sweep.settings.scan_pass,
      window: 1,
      site: 'Lab',
      phase: 'armed',
      ...(scan ? { priority_window: 3, priority_ended_at: scan.interval.ended_at } : {}),
      events,
    },
  };
}

export function historyPage<T extends { sequence: number }>(rows: T[], url: string) {
  const q = new URL(url, 'http://local').searchParams;
  return rows.filter((r) => r.sequence > Number(q.get('after'))).slice(0, Number(q.get('limit')));
}
