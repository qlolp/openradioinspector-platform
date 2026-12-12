import { expect, it } from 'vitest';
import {
  estimatedBaselineSeconds,
  formatBytes,
  measuredRate,
  recoveryNotices,
  stationReception,
} from '../src/station';
import { gridPointCount } from '../src/scan-plan';
import { waterfallPixels } from '../src/spectrum-view';
import type { DisplaySweep, GuardStatus, WorkerStatus } from '../src/types';

it('uses the lifetime and committed measurement count of a live worker for its average', () => {
  const source = {
    alive: true,
    started_at: '2026-01-01T00:00:01Z',
    last_measurement_at: '2026-01-01T00:00:05Z',
    measurements: 8,
  } as WorkerStatus;
  expect(measuredRate(source)).toBe(2);
  expect(measuredRate({ ...source, alive: false })).toBeUndefined();
  expect(measuredRate({ ...source, started_at: source.last_measurement_at })).toBeUndefined();
  expect(measuredRate(undefined)).toBeUndefined();
  expect(formatBytes(1024 * 1024)).toContain('1');
  expect(formatBytes(undefined)).not.toMatch(/0/);
  expect(formatBytes(9_007_199_254_740_993n, true).replace(/[^0-9]/g, '')).toContain(
    '9007199254740993',
  );
});

it('distinguishes archive, paused coverage and unavailable USB roles', () => {
  const guard = {
    active: true,
    manual: [],
    receiver_busy: false,
    audio_configured: false,
    hardware_validation: 'not_run',
    project: {
      id: 'p',
      name: 'p',
      site: 'test',
      state: 'degraded',
      active_session_id: 's',
      baseline_id: null,
      coverage: 'wide',
      analyzer_stream_id: 'a',
      receiver_stream_id: 'r',
    },
    workers: [
      {
        stream_id: 'r',
        device: 'AR-DV1',
        current: {},
        measurements: 0,
        adapter: 'ardv1-serial',
        state: 'error',
        alive: false,
        last_error: 'port unplugged',
      },
    ],
  } as GuardStatus;
  expect(recoveryNotices(guard, { ready: false }).map((item) => item.kind)).toEqual([
    'archive',
    'receiver',
  ]);
  expect(
    recoveryNotices({ ...guard, project: { ...guard.project, coverage: 'narrow' } }, undefined).map(
      (item) => item.kind,
    ),
  ).toContain('pause');
});

it('counts inclusive grid points and preserves a narrow peak and unmeasured gaps on a band axis', () => {
  expect(gridPointCount('100000', '1300000000')).toBe(129991);
  expect(gridPointCount('100000', '131000')).toBeUndefined();
  expect(gridPointCount('100000', '100000')).toBeUndefined();
  const sweep = (index: number, frequency: number[], levels: number[]) =>
    ({
      scan_context: { plan_id: 'plan', band_id: 'band', window_index: index, window_count: 2 },
      frequencies_hz: frequency,
      levels,
      level_unit: 'dBm',
    }) as DisplaySweep;
  const recent = sweep(0, [0, 2, 3], [-60, -30, -70]);
  const pixels = waterfallPixels(recent, 10, { low: 0, high: 100 });
  expect(pixels[0]).toBeGreaterThan(0);
  expect(pixels[4]).toBe(0);
});

it('bounds a finite receiver segment and counts its inclusive last frequency', async () => {
  const { segmentPoints } = await import('../src/ReceiverSegment');
  expect(segmentPoints(100000000, 100100010, 25000)).toBe(6);
  expect(segmentPoints(100000, 110000, 10)).toBeUndefined();
  expect(segmentPoints(100000, 109990, 10)).toBe(1000);
  expect(segmentPoints(100005, 110005, 50)).toBeUndefined();
  expect(segmentPoints(100000, 110000, 0)).toBeUndefined();
});

it('prepares receiver readback only when requested for a serial session', async () => {
  const { receiveSession } = await import('../src/api');
  const form = {
    name: 'Receive',
    simulator: false,
    analyzerPort: 'A',
    receiverPort: 'R',
    startHz: 88000000,
    stopHz: 108000000,
    points: 201,
    rbwHz: 10000,
  };
  expect(receiveSession(form).streams[1].settings).not.toHaveProperty('monitoring_rx_readback');
  expect(receiveSession({ ...form, monitoringReadback: true }).streams[1].settings).toHaveProperty(
    'monitoring_rx_readback',
    true,
  );
  expect(
    receiveSession({ ...form, monitoringReadback: true, simulator: true }).streams[1].settings,
  ).not.toHaveProperty('monitoring_rx_readback');
});

it('offers paired recipes only for matched tinySA and AR-DV1 profiles or their simulator pair', async () => {
  const { supportsPairedRechecks } = await import('../src/PairedRechecks');
  const desk = (a: string, r: string) =>
    ({
      capabilities: { features: { paired_event_rechecks: true } },
      sessions: [],
      project: {
        analyzer_stream_id: 'a',
        receiver_stream_id: 'r',
        profile: { analyzer: { settings: { adapter: a } }, receiver: { settings: { adapter: r } } },
      },
    }) as unknown as import('../src/useDesk').Desk;
  expect(supportsPairedRechecks(desk('tinysa-serial', 'ardv1-serial'))).toBe(true);
  expect(supportsPairedRechecks(desk('tinysa-sim', 'ardv1-sim'))).toBe(true);
  expect(supportsPairedRechecks(desk('rf-explorer-3g-serial', 'ardv1-serial'))).toBe(false);
  expect(supportsPairedRechecks(desk('tinysa-serial', 'ardv1-sim'))).toBe(false);
});

it('estimates remaining receiver or single-band baseline work from measured visits', () => {
  const progress = {
    ready: false,
    points: 21,
    passes: 5,
    minimum_passes: 20,
    elapsed_seconds: 40,
    minimum_seconds: 60,
  };
  expect(estimatedBaselineSeconds(progress, 21, 10)).toBe(32);
  expect(estimatedBaselineSeconds(progress, 21, undefined)).toBeUndefined();
  const band = {
    band_id: 'one',
    name: 'Bench',
    sweeps: 10,
    elapsed_seconds: 56,
    minimum_sweeps: 20,
    minimum_seconds: 60,
    window_count: 4,
    eligible_windows: 3,
    ready: false,
    baseline_id: null,
  };
  expect(estimatedBaselineSeconds({ ...progress, bands: [band] }, 4, 2)).toBe(20);
  expect(estimatedBaselineSeconds({ ...progress, bands: [band, band] }, 8, 2)).toBeUndefined();
});

it('binds interruptions to the active session and the primary role', () => {
  const primary = {
    session_id: 'live',
    stream_id: 'a',
    adapter: 'tinysa-serial',
    state: 'error',
    alive: false,
    current: { restart_required: true },
    last_error: 'deadline exceeded',
  };
  const secondary = {
    ...primary,
    stream_id: 'r',
    adapter: 'ardv1-serial',
    alive: true,
    state: 'connected',
    last_error: undefined,
    current: {},
  };
  const guard = {
    active: true,
    manual: [],
    project: {
      active_session_id: 'live',
      coverage: 'wide',
      analyzer_stream_id: 'a',
      receiver_stream_id: 'r',
    },
    workers: [
      { ...primary, session_id: 'old', alive: true, state: 'connected' },
      { ...primary, session_id: undefined, alive: true, state: 'connected' },
      primary,
      { ...secondary, session_id: 'old', alive: false, state: 'error' },
      secondary,
    ],
  } as unknown as GuardStatus;
  expect(stationReception(guard)).toMatchObject({
    receiveState: 'partial',
    primaryInterrupted: true,
    analyzerWorker: primary,
    receiverWorker: secondary,
  });
  expect(recoveryNotices(guard).map((notice) => notice.kind)).toEqual(['analyzer']);
  expect(recoveryNotices(guard)[0].detail).toContain('Restart the affected stream');
  const only = { ...guard, workers: [{ ...guard.workers[2], session_id: undefined }] };
  expect(stationReception(only).receiveState).toBe('interrupted');
  expect(
    stationReception({ ...guard, workers: [guard.workers[0], guard.workers[3]] }).receiveState,
  ).toBe('idle');
  expect(recoveryNotices({ ...guard, workers: [guard.workers[0], guard.workers[3]] })).toEqual([]);
  const held = {
    ...guard,
    manual: [{ role: 'analyzer', expired: false, returning: false, expires_seconds: 2 }],
  };
  expect(stationReception(held).primaryInterrupted).toBe(false);
  expect(recoveryNotices(held).map((notice) => notice.kind)).toEqual(['pause']);
  const secondaryFails = {
    ...guard,
    workers: [
      { ...guard.workers[4], stream_id: 'a' },
      { ...guard.workers[2], stream_id: 'r' },
    ],
  };
  expect(stationReception(secondaryFails)).toMatchObject({
    receiveState: 'partial',
    primaryInterrupted: false,
  });
  expect(
    stationReception({
      ...secondaryFails,
      project: { ...guard.project, primary_source_kind: 'ardv1' },
    }).primaryInterrupted,
  ).toBe(true);
  const stopped = {
    ...guard,
    active: false,
    workers: [{ ...guard.workers[2], state: 'disconnected', last_error: undefined }],
  };
  expect(stationReception(stopped).receiveState).toBe('idle');
  expect(recoveryNotices(stopped)).toEqual([]);
});
