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
const worker = {
  stream_id: 'a',
  alive: true,
  state: 'running',
  measurements: 1,
  last_measurement_id: 'sweep',
  last_measurement_at: measurement.interval.ended_at,
} as WorkerStatus;
const display = {
  measurement,
  analyzer: worker,
  paused: false,
  transport: 'Live · committed data',
};
const guard = { active: true, project: { id: 'selected', active_session_id: 's' } } as GuardStatus;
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
    active: false,
    project: { ...guard.project, duty: { enabled: true, status: 'waiting' } },
  } as GuardStatus;
  expect(stationSnapshot({ ...desk, guard: waiting }, display, now)).toMatchObject({
    next: 'scheduled',
    guarding: 'scheduled',
  });
});
