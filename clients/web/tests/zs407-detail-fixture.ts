// Synthetic sweeps shaped like the core's `adaptive_detail` serial test.
export const PROFILE = 'tinysa-ultra-plus-zs407-receive-v1';
export const TARGET = 100_000 + 159 * 599_990;

export const guardSession = {
  id: 'zs-detail',
  name: 'ZS407 synthetic overview',
  state: 'running',
  created_at: '2026-12-23T10:00:00Z',
  started_at: '2026-12-23T10:00:00Z',
  metadata: { receive_only: true, hardware_validation: 'not_run' },
  streams: [
    {
      id: 'zs-stream',
      session_id: 'zs-detail',
      device: 'tinySA ULTRA+ ZS407',
      role: 'spectrum_analyzer' as const,
      level_unit: 'dBm',
      port: 'COM9',
      capabilities: ['sweep', 'waterfall'],
      settings: {
        adapter: 'tinysa-serial',
        receive_profile: PROFILE,
        period_s: 0.05,
        zs407_survey: {
          start_hz: 100_000,
          stop_hz: 6_000_000_000,
          step_hz: 599_990,
          rbw_hz: 850_000,
          ultra: true,
          learn: 4,
          margin_db: 15,
        },
        zs407_monitor: {
          version: 1,
          site: 'Lab',
          reference: '0b6f4c1e-2d3a-4b5c-8d9e-0f1a2b3c4d5e',
          reuse: false,
          rules: [],
        },
      },
    },
  ],
};

const at = (n: number, s: number) =>
  new Date(Date.UTC(2026, 11, 23, 10, 0, n * 10 + s)).toISOString();

export function fineScan(n: number, eventId: string) {
  const start = TARGET - 2_400_000;
  return {
    version: 1,
    event_id: eventId,
    target_hz: TARGET,
    step_hz: 30_000,
    interval: { started_at: at(n, 3), ended_at: at(n, 5) },
    level_unit: 'dBm',
    frequencies_hz: Array.from({ length: 161 }, (_, i) => start + i * 30_000),
    levels: Array.from({ length: 161 }, (_, i) =>
      i === 82 ? -53 : i >= 80 && i <= 84 ? -58 : -100 + (i % 3),
    ),
    rbw_requested_hz: 30_000,
    rbw_applied_state: 'unknown',
    instrument_settings: {
      start_hz: start,
      stop_hz: start + 4_800_000,
      points: 161,
      rbw_hz: 30_000,
      ultra: true,
      lna: false,
      attenuation_db: 'auto',
      calculation: 'off',
    },
    measurement_qualification: {
      status: 'supported',
      reason: null,
      verified_through_hz: 800_000_000,
    },
  };
}

export function guardEvent(detail?: Record<string, unknown>) {
  return {
    id: 'w0-5-159',
    kind: 'new',
    hz: TARGET,
    start_hz: TARGET,
    stop_hz: TARGET,
    level_dbm: -60,
    reference_dbm: -100,
    threshold_dbm: -85,
    first_pass: 5,
    hits: 1,
    mask: 1,
    visits: 1,
    priority: 'info',
    sound: false,
    source: 'Возможно FM-вещание или беспроводное аудио',
    reason:
      'На частоте уточнённого пика возможны оба применения. По ширине участка их не различить.',
    rule: '',
    ...(detail ? { detail } : {}),
  };
}

export function guardSweep(n: number, events: unknown[] = [], extra: object = {}) {
  return {
    id: `sw-${n}`,
    session_id: 'zs-detail',
    stream_id: 'zs-stream',
    level_unit: 'dBm',
    interval: { started_at: at(n, 0), ended_at: at(n, 2) },
    frequencies_hz: Array.from({ length: 200 }, (_, i) => 100_000 + i * 599_990),
    levels: Array.from({ length: 200 }, (_, i) => (i === 159 && events.length ? -60 : -100)),
    settings: {
      adapter: 'tinysa-serial',
      simulated: false,
      receive_profile: PROFILE,
      rbw_requested_hz: 850_000,
      scan_pass: 5 + n,
      scan_index: n,
      scan_total: 35,
      field_guard: { version: 1, learn: 4, completed: 4, armed: true, events: [] },
      smart_guard: { version: 1, phase: 'armed', completed: 4, required: 4, events },
      ...extra,
    } as Record<string, unknown>,
  };
}

export function peakSweep(n: number) {
  const scan = fineScan(n, 'w0-5-159');
  const detail = {
    version: 1,
    status: 'peak',
    step_hz: 30_000,
    peak_hz: TARGET + 60_000,
    peak_dbm: -53,
    width_hz: 120_000,
    shape: 'compact',
    ended_at: scan.interval.ended_at,
  };
  return guardSweep(n, [guardEvent(detail)], { detail_scan: scan });
}
