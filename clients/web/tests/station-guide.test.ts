import { expect, it } from 'vitest';
import { stationSnapshot } from '../src/StationGuide';
import { archiveState } from '../src/station';
import type { GuardStatus, Health, WorkerStatus } from '../src/types';

const now = Date.parse('2026-01-01T10:01:00Z');
const measurement = {
  id: 'sweep',
  session_id: 's',
  stream_id: 'a',
  interval: { started_at: '2026-01-01T10:00:58Z', ended_at: '2026-01-01T10:00:59Z' },
};
const worker: WorkerStatus = {
  device: 'tinySA',
  adapter: 'tinysa-sim',
  current: {},
  stream_id: 'a',
  alive: true,
  state: 'running',
  measurements: 1,
  last_measurement_id: 'sweep',
  last_measurement_at: measurement.interval.ended_at,
};
const display = {
  measurement,
  paused: false,
  transport: 'Live · committed data',
};
const guard: GuardStatus = {
  active: true,
  receiver_busy: false,
  audio_configured: false,
  hardware_validation: 'synthetic',
  manual: [],
  workers: [worker],
  project: {
    id: 'selected',
    name: 'Test',
    site: 'Synthetic',
    state: 'armed',
    baseline_id: 'baseline',
    active_session_id: 's',
    analyzer_stream_id: 'a',
    receiver_stream_id: 'r',
  },
};
const desk = {
  guard,
  projectId: 'selected',
  connected: true,
  health: {} as Health,
  storage: { ready: true },
  preflight: {
    ready: true,
    baseline_ready: true,
    checks: [],
    hardware_validation: 'synthetic',
    baseline_collection: { elapsed_seconds: 120, minimum_seconds: 60, ready: true },
  },
  search: undefined,
};

it('reports archive readiness only on affirmative evidence, with failure taking precedence', () => {
  expect(archiveState()).toBe('unknown');
  expect(archiveState({})).toBe('unknown');
  expect(archiveState({ ready: true })).toBe('ready');
  for (const storage of [
    { ready: false },
    { ready: true, write_probe: false },
    { ready: true, capacity: { state: 'full' } },
  ]) {
    expect(stationSnapshot({ ...desk, storage }, display, now)).toMatchObject({
      archive: 'not ready',
      next: 'storage',
    });
  }
});

it('does not promote stale, unrelated, paused, or disconnected saved data to live', () => {
  expect(stationSnapshot(desk, display, now)).toMatchObject({
    guarding: 'armed',
    viewing: 'live',
    next: 'monitor',
  });
  expect(stationSnapshot(desk, display, now + 30000).viewing).toBe('saved');
  expect(stationSnapshot(desk, { ...display, transport: 'Connecting' }, now).viewing).toBe('saved');
  expect(
    stationSnapshot(desk, { ...display, measurement: { ...measurement, session_id: 'other' } }, now)
      .viewing,
  ).toBe('saved');
  expect(stationSnapshot(desk, { ...display, paused: true }, now)).toMatchObject({
    viewing: 'paused',
    next: 'paused',
  });
  for (const patch of [{ projectId: 'other' }, { health: undefined }, { connected: false }]) {
    expect(stationSnapshot({ ...desk, ...patch }, display, now)).toMatchObject({
      receive: 'unknown',
      archive: 'unknown',
      guarding: 'unknown',
      viewing: 'saved',
    });
  }
});

it('keeps the current primary live during a partial outage and rejects a stale session', () => {
  const live = { ...worker, session_id: 's' };
  const old = { ...worker, session_id: 'old' };
  const failed = { ...live, alive: false, state: 'error' };
  const snapshot = (...workers: WorkerStatus[]) =>
    stationSnapshot({ ...desk, guard: { ...guard, workers } }, display, now);
  expect(snapshot(old, worker, failed, { ...live, stream_id: 'r' })).toMatchObject({
    receive: 'partial',
    viewing: 'saved',
    next: 'interrupted',
  });
  expect(snapshot(old, live, { ...failed, stream_id: 'r' })).toMatchObject({
    receive: 'partial',
    viewing: 'live',
    next: 'interrupted',
  });
  expect(snapshot(old)).toMatchObject({ receive: 'idle', viewing: 'saved' });
  expect(snapshot({ ...live, stopping: true })).toMatchObject({
    receive: 'stopping',
    viewing: 'saved',
  });
  expect(snapshot({ ...live, state: 'degraded' })).toMatchObject({
    receive: 'interrupted',
    viewing: 'saved',
  });
  expect(snapshot({ ...live, state: 'connecting' })).toMatchObject({
    receive: 'connecting',
    viewing: 'saved',
  });
});

it('offers guard review only after checks and baseline and never for a waiting duty', () => {
  const stopped = { ...desk, guard: { ...guard, active: false } };
  expect(stationSnapshot(stopped, display, now)).toMatchObject({
    next: 'review',
    viewing: 'saved',
  });
  expect(stationSnapshot({ ...stopped, storage: undefined }, display, now).next).toBe('checks');
  expect(
    stationSnapshot(
      { ...stopped, preflight: { ...desk.preflight, baseline_ready: false } },
      display,
      now,
    ).next,
  ).toBe('baseline');
  const waiting = {
    ...guard,
    active: false,
    workers: [],
    project: { ...guard.project, duty: { enabled: true, status: 'waiting' } },
  } as GuardStatus;
  expect(stationSnapshot({ ...desk, guard: waiting }, display, now)).toMatchObject({
    next: 'scheduled',
    guarding: 'scheduled',
  });
});
