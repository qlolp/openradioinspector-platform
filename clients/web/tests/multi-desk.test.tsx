// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import { MultiDesk } from '../src/MultiDesk';
import {
  DeskController,
  DESK_READ_TIMEOUT_MS,
  deskKind,
  deskSessions,
  deskState,
  parseTune,
  receiverTrend,
  sweepSummary,
} from '../src/multi-desk';
import type { SensorDriver } from '../src/sensor-drivers';
import type { Observation, Session, Stream, Sweep } from '../src/types';

const driver = (id: string, role: string, kind: string, more: Partial<SensorDriver> = {}) =>
  ({
    id,
    title: id,
    description: '',
    role,
    unit: 'u',
    simulated: true,
    validation: 'synthetic',
    connection: { kind: 'internal' },
    channels: [{ id: 'temperature', title: 'Temperature', kind, unit: 'u' }],
    settings: [],
    additional_settings: false,
    capabilities: [],
    profiles: [],
    links: [],
    available: true,
    ...more,
  }) satisfies SensorDriver;
const drivers = [
  driver('sa', 'spectrum_analyzer', 'spectrum'),
  driver('rx', 'receiver', 'receiver_observation', { capabilities: ['tune'] }),
  driver('probe', 'sensor', 'scalar'),
];
const stream = (id: string, role: string, adapter: string): Stream => ({
  id,
  device: 'Dev ' + id,
  role,
  port: '',
  level_unit: 'dBm',
  settings: { adapter },
});
const interval = { started_at: '2026-11-11T00:00:00.000000Z', ended_at: '2026-11-11T00:00:01Z' };
const sweep: Sweep = {
  id: 'w',
  session_id: 's',
  stream_id: 'a',
  interval,
  frequencies_hz: [100, 200, 300],
  levels: [-90, -40, -80],
  level_unit: 'dBm',
  settings: {},
};
const observation = (level: number | null, frequency_hz = 1000): Observation => ({
  id: 'o' + level,
  session_id: 's',
  stream_id: 'r',
  interval,
  frequency_hz,
  mode: 'FM',
  level_unit: 's_meter_count',
  level,
  squelch_open: true,
});
const scalar = (sequence: number) => ({
  sequence,
  id: 'm' + sequence,
  session_id: 's',
  stream_id: 'p',
  channel: 'temperature',
  value: 20 + sequence,
  unit: '°C',
  quality: 'good',
  interval,
  adapter: 'probe',
  simulated: true,
});
const kit = (state = 'running', id = 's'): Session => ({
  id,
  name: 'Kit ' + id,
  state,
  streams: [stream('a', 'spectrum_analyzer', 'sa'), stream('r', 'receiver', 'rx')],
  metadata: {
    sensor_kit: { version: 1, sensors: ['k'], links: [{ kind: 'context', from: 'k', to: 'a' }] },
  },
});

function core(state = 'running', catalog = drivers) {
  const calls: string[] = [];
  const faults = new Map<string, 'fail' | 'hang'>();
  let session = kit(state);
  const workers = new Map(
    ['a', 'r', 'p'].map((id) => [
      id,
      { stream_id: id, state: 'disconnected', alive: false, measurements: 0 } as Record<
        string,
        unknown
      >,
    ]),
  );
  const sensor = () => ({
    id: 'p',
    session_id: 's',
    role: 'sensor',
    device: 'Probe',
    adapter: 'probe',
    unit: '°C',
    simulated: true,
    created_at: interval.started_at,
    worker: workers.get('p'),
  });
  const handle = (path: string, body: unknown): unknown => {
    const [kind, id] =
      /\/(?:streams|sensor-streams)\/(\w+)\/(start|stop|tune)$/.exec(path)?.slice().reverse() ?? [];
    if (id && kind) {
      if (kind === 'start' && faults.has('start:' + id))
        workers.set(id, { ...workers.get(id), state: 'error', last_error: 'port busy' });
      else if (kind !== 'tune')
        workers.set(id, {
          stream_id: id,
          state: kind === 'start' ? 'running' : 'stopped',
          alive: kind === 'start',
          measurements: 1,
        });
      return id === 'p' ? sensor() : workers.get(id);
    }
    if (path === '/sensor-drivers')
      return { schema_version: 1, max_instances: 32, drivers: catalog };
    if (path === '/sessions/s') return session;
    if (path === '/sessions/s/start' && body) return (session = { ...session, state: 'running' });
    if (path === '/sessions/s/workers') return [workers.get('a'), workers.get('r')];
    if (path.startsWith('/sensor-streams?')) return { schema_version: 1, items: [sensor()] };
    if (path === '/sensor-streams/p') return sensor();
    if (path.includes('/sweeps?')) return [sweep];
    if (path.includes('/observations?')) return [observation(10), observation(12)];
    if (path.endsWith('/latest')) return { items: [scalar(2)] };
    if (path.includes('/measurements?')) return { items: [scalar(2), scalar(1)] };
    throw Error('unexpected ' + path);
  };
  const api = new Api({
    async request(full, body) {
      const path = full.slice('/api/v1'.length);
      if (body !== undefined) calls.push(path);
      for (const [part, fault] of faults) {
        if (!path.includes(part)) continue;
        if (fault === 'hang') await new Promise(() => undefined);
        throw Error('broken ' + part);
      }
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: structuredClone(handle(path, body)),
      };
    },
  });
  return { api, calls, faults, workers, session: () => session };
}

let cleanup: (() => Promise<void>) | undefined;
beforeEach(() => {
  vi.useFakeTimers();
  setLocale('en');
});
afterEach(async () => {
  await cleanup?.();
  cleanup = undefined;
  vi.useRealTimers();
  setLocale('ru');
});
const wait = (ms = 10) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
async function click(element: Element, label: string) {
  const button = [...element.querySelectorAll('button')].find((b) => b.textContent === label);
  expect(button, label).toBeDefined();
  await act(async () => button!.click());
  await wait();
}
async function mount(api: Api, sessions: Session[], readOnly = false) {
  const element = document.createElement('div');
  document.body.append(element);
  const root = createRoot(element);
  const changed = vi.fn(async () => undefined);
  cleanup = () => act(async () => root.unmount());
  await act(async () =>
    root.render(
      <MultiDesk api={api} sessions={sessions} sensors readOnly={readOnly} onChanged={changed} />,
    ),
  );
  await click(element, 'Open stream desk');
  const tile = (id: string) => element.querySelector(`[data-stream="${id}"]`)!;
  return { element, tile, changed };
}

it('runs instruments and sensors side by side with independent controls', async () => {
  const c = core('draft');
  const { element, tile, changed } = await mount(c.api, [c.session()]);
  await click(element, 'Start idle streams');
  expect(c.calls.filter((call) => call === '/sessions/s/start')).toHaveLength(1);
  expect(changed).toHaveBeenCalledOnce();
  expect(element.textContent).toContain('Active: 3 / 3');
  expect(tile('a').textContent).toContain('-40 dBm');
  expect(tile('a').textContent).toContain('Linked to: Probe');
  expect(tile('r').textContent).toContain('12 s_meter_count');
  expect(tile('p').textContent).toContain('Temperature');
  expect(tile('p').textContent).toContain('22 °C');
  expect(element.querySelectorAll('polyline')).toHaveLength(3);

  await click(tile('r'), 'Stop');
  expect(tile('r').textContent).toContain('Stopped');
  expect(tile('a').textContent).toContain('Running');
  await click(tile('p'), 'Restart');
  expect(c.calls.slice(-2)).toEqual(['/sensor-streams/p/stop', '/sensor-streams/p/start']);
  await click(element, 'Stop all streams');
  expect(element.textContent).toContain('Active: 0 / 3');
});

it('keeps failures inside their own tile', async () => {
  const c = core();
  c.faults.set('start:a', 'fail');
  c.faults.set('/observations?', 'fail');
  const { element, tile } = await mount(c.api, [c.session()]);
  await click(element, 'Start idle streams');
  expect(tile('a').textContent).toContain('port busy');
  expect(tile('r').textContent).toContain('Could not load readings');
  expect(tile('p').textContent).toContain('22 °C');
  expect(element.textContent).toContain('Failed: 1');

  const filter = element.querySelectorAll('select')[1];
  await act(async () => {
    filter.value = 'problems';
    filter.dispatchEvent(new Event('change', { bubbles: true }));
  });
  expect(element.querySelectorAll('article')).toHaveLength(2);

  c.faults.clear();
  await click(tile('a'), 'Start again');
  await click(tile('r'), 'Refresh');
  expect(element.textContent).toContain('No streams match the filter.');
});

it('asks for confirmation before starting unknown hardware and honours read-only', async () => {
  const c = core('running', drivers.slice(1));
  const { element, tile } = await mount(c.api, [c.session()]);
  expect(tile('a').querySelector('button')!.disabled).toBe(true);
  expect(tile('p').querySelector('button')!.disabled).toBe(false);
  await act(async () => element.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
  expect(tile('a').querySelector('button')!.disabled).toBe(false);
  await cleanup!();
  const view = await mount(c.api, [c.session()], true);
  expect(view.tile('a').querySelector('button')).toBeNull();
});

it('shows empty and finished states and recovers the sensor list', async () => {
  const c = core('stopped');
  const none = await mount(c.api, []);
  expect(none.element.textContent).toContain('No combinations yet.');
  await cleanup!();
  c.faults.set('/sensor-streams?', 'fail');
  const { element, tile } = await mount(c.api, [c.session()]);
  expect(element.textContent).toContain('The combination is finished.');
  expect(tile('a').textContent).toContain('-40 dBm');
  expect(tile('p')).toBeNull();
  c.faults.clear();
  await click(element, 'Retry');
  expect(tile('p').textContent).toContain('22 °C');
});

it('times out a hung read and does not block other commands', async () => {
  const c = core();
  c.faults.set('/sweeps?', 'hang');
  c.faults.set('/streams/r/start', 'hang');
  const desk = new DeskController(c.api, c.session(), drivers, true);
  await desk.open();
  await vi.advanceTimersByTimeAsync(1);
  void desk.runAll('start');
  await vi.advanceTimersByTimeAsync(DESK_READ_TIMEOUT_MS + 10);
  const [a, r, p] = desk.get().tiles;
  expect(a.readingError).toBe('timeout');
  expect(deskState(r)).toBe('starting');
  expect(deskState(p)).toBe('running');
  await desk.run('p', 'stop');
  expect(deskState(desk.get().tiles[2])).toBe('stopped');
  desk.close();
});

it('tunes a receiver with whole hertz', async () => {
  const c = core();
  const { tile } = await mount(c.api, [c.session()]);
  await click(tile('r'), 'Start');
  const form = tile('r').querySelector('form')!;
  await act(async () => void form.dispatchEvent(new Event('submit', { bubbles: true })));
  expect(tile('r').textContent).toContain('Enter a whole number of hertz.');
  const desk = new DeskController(c.api, c.session(), drivers, false);
  await desk.open();
  await desk.run('r', 'tune', 145_500_000);
  expect(c.calls.at(-1)).toBe('/sessions/s/streams/r/tune');
  desk.close();
});

it('derives desk data', () => {
  expect(parseTune('145 500 000')).toBe(145_500_000);
  for (const bad of ['', '0', '1.5', '-3', '99999999999999999'])
    expect(parseTune(bad)).toBeUndefined();
  const other = { ...kit(), id: 'x', metadata: {} };
  expect(deskSessions([kit('stopped', '1'), other, kit('running', '2')]).map((s) => s.id)).toEqual([
    '2',
    '1',
  ]);
  expect(deskKind(stream('r', 'receiver', '?'))).toBe('receiver');
  const wide = Array.from({ length: 5000 }, (_, i) => (i === 1234 ? 5 : 0));
  const sum = sweepSummary({ ...sweep, levels: wide, frequencies_hz: wide.map((_, i) => i) });
  expect(sum.frequency).toBe(1234);
  expect(Math.max(...sum.trace)).toBe(5);
  expect(sum.trace.length).toBeLessThanOrEqual(160);
  expect(receiverTrend([observation(1, 5), observation(null), observation(3)])).toEqual([3]);
});
