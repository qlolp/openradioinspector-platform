// @vitest-environment happy-dom
import { act, useCallback, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import { ScalarSensors } from '../src/ScalarSensors';
import {
  SENSOR_CAPABILITY,
  parseScalars,
  scalarSensors,
  sensorState,
  startableDrivers,
  trendPoints,
  type ScalarMeasurement,
} from '../src/scalar-sensors';
import type { SensorDriver } from '../src/sensor-drivers';
import type { Session, WorkerStatus } from '../src/types';

const driver: SensorDriver = {
  id: 'scalar-sim',
  title: 'Scalar sensor simulator',
  description: '',
  role: 'sensor',
  unit: '°C',
  simulated: true,
  validation: 'synthetic',
  connection: { kind: 'internal' },
  channels: [{ id: 'temperature', title: 'Temperature', kind: 'scalar', unit: '°C' }],
  settings: [],
  additional_settings: false,
  capabilities: ['scalar'],
  profiles: [],
  links: [],
  available: true,
};
const reading = (sequence: number, extra: Partial<ScalarMeasurement> = {}): ScalarMeasurement => ({
  sequence,
  id: 'm' + sequence,
  session_id: 's',
  stream_id: 'p',
  channel: 'temperature',
  value: 20 + sequence / 2,
  unit: '°C',
  quality: 'good',
  interval: { started_at: '2026-11-11T00:00:00.000000Z', ended_at: '2026-11-11T00:00:01.250000Z' },
  adapter: 'scalar-sim',
  simulated: true,
  ...extra,
});
const envelope = (data: unknown) => ({
  contract: 'openradioinspector-platform',
  contract_version: 1,
  data,
});

function core(options: { failStart?: boolean; failCatalog?: boolean; bad?: boolean } = {}) {
  const calls: string[] = [];
  let session: Session | undefined;
  const request = async (url: string, body?: unknown) => {
    const path = url.replace('/api/v1', '');
    if (body !== undefined) calls.push(path);
    if (path === '/sensor-drivers') {
      if (options.failCatalog) throw Error('offline');
      return envelope({ schema_version: 1, max_instances: 8, drivers: [driver] });
    }
    if (path === '/sessions' && body) {
      const draft = body as Session;
      session = { ...draft, id: 's', state: 'draft', streams: [
          {
            ...draft.streams[0],
            id: 'p',
            role: 'simulator',
            capabilities: ['scalar', SENSOR_CAPABILITY],
          } as Session['streams'][number],
        ],
      };
      return envelope(session);
    }
    if (path === '/sessions') return envelope(session ? [session] : []);
    if (path === '/sessions/s') return envelope(session);
    if (path === '/sessions/s/start') session = { ...session!, state: 'running' };
    if (path === '/sessions/s/stop') session = { ...session!, state: 'stopped' };
    if (path === '/sessions/s/streams/p/start' && options.failStart) throw Error('busy port');
    const alive = session?.state === 'running';
    if (path.endsWith('/workers'))
      return envelope([{ stream_id: 'p', alive, state: alive ? 'running' : 'stopped' }]);
    const items = [reading(2, { quality: 'degraded' }), reading(1)];
    if (path.endsWith('/latest'))
      return envelope({ items: options.bad ? [{ value: 'x' }] : items.slice(0, 1) });
    if (path.includes('/scalar-measurements?')) return envelope({ items });
    return envelope(session);
  };
  return { api: new Api({ request } as ConstructorParameters<typeof Api>[0]), calls, options };
}

function Host({ api, canStart }: { api: Api; canStart: boolean }) {
  const [sessions, setSessions] = useState<Session[]>([]);
  const reload = useCallback(async () => setSessions(await api.get<Session[]>('/sessions')), [api]);
  return <ScalarSensors api={api} sessions={sessions} canStart={canStart} onChanged={reload} />;
}

let cleanup: (() => Promise<void>) | undefined;
afterEach(async () => {
  await cleanup?.();
  cleanup = undefined;
  setLocale('ru');
});
const settle = () => act(async () => new Promise((resolve) => setTimeout(resolve, 10)));
async function mount(api: Api, canStart = true) {
  const element = document.createElement('div');
  const root = createRoot(element);
  cleanup = () => act(async () => root.unmount());
  await act(async () => root.render(<Host api={api} canStart={canStart} />));
  await settle();
  return element;
}
async function click(element: Element, label: string) {
  const button = [...element.querySelectorAll('button')].find((b) => b.textContent === label)!;
  await act(async () => button.click());
  await settle();
}

it('starts a sensor, shows readings and stops it', async () => {
  setLocale('ru');
  const { api, calls } = core();
  const element = await mount(api);
  expect(element.textContent).toContain('Сеансов с датчиками пока нет.');
  await click(element, 'Запустить датчик');
  expect(calls).toEqual(['/sessions', '/sessions/s/start', '/sessions/s/streams/p/start']);
  for (const part of ['Температура', '21 °C', 'Снижено', 'Синтетические данные', 'Работает'])
    expect(element.textContent).toContain(part);
  expect(element.textContent).toContain('2026-11-11 00:00:01.250 UTC');
  expect(element.querySelector('polyline')).not.toBeNull();
  expect(element.querySelectorAll('tbody tr')).toHaveLength(2);
  await click(element, 'Остановить датчик');
  expect(calls.at(-1)).toBe('/sessions/s/stop');
  expect(element.textContent).toContain('Остановлен');
  await act(async () => setLocale('en'));
  expect(element.textContent).toContain('Stopped');
});

it('cleans up after a failed start and reports bad data', async () => {
  setLocale('en');
  const { api, calls, options } = core({ failStart: true, failCatalog: true, bad: true });
  const element = await mount(api);
  expect(element.textContent).toContain('Could not load sensor drivers.');
  options.failCatalog = false;
  await click(element, 'Retry');
  await click(element, 'Start sensor');
  expect(calls.at(-1)).toBe('/sessions/s/stop');
  expect(element.textContent).toContain('busy port');
  expect(element.textContent).toContain('Could not load measurements.');
});

it('offers no start without a driver registry', async () => {
  setLocale('en');
  const element = await mount(core().api, false);
  expect(element.querySelector('button')).toBeNull();
});

it('validates and derives sensor data', () => {
  const session = (
    id: string,
    state: string,
    role = 'simulator',
    capabilities = [SENSOR_CAPABILITY],
  ) => ({ id, name: id, state, streams: [{ id: 'p', role, capabilities }] }) as unknown as Session;
  const sensors = scalarSensors([
    session('s', 'running'),
    session('t', 'stopped'),
    session('u', 'running', 'receiver'),
    session('v', 'running', 'simulator', []),
  ]);
  expect(sensors.map((s) => s.session.id)).toEqual(['s', 't']);
  expect(parseScalars({ items: [reading(1)] }, sensors[0])).toHaveLength(1);
  expect(() => parseScalars({ items: [reading(1)] }, sensors[1])).toThrow();
  expect(
    startableDrivers([
      driver,
      { ...driver, available: false },
      { ...driver, connection: { kind: 'serial' } },
      { ...driver, settings: [{ key: 'k', title: 'K', kind: 'text', required: true }] },
    ]),
  ).toEqual([driver]);
  expect(trendPoints([1], 10, 10)).toBe('');
  expect(trendPoints([1, 3], 10, 10)).toBe('0.0,10.0 10.0,0.0');
  expect(trendPoints([2, 2], 10, 10)).toBe('0.0,5.0 10.0,5.0');
  const state = (worker: Partial<WorkerStatus>) =>
    sensorState({
      session: session('s', 'running'),
      worker: worker as WorkerStatus,
      latest: [],
      recent: [],
    });
  expect(state({ state: 'error', alive: false })).toBe('error');
  expect(state({ state: 'degraded', alive: true })).toBe('failing');
  expect(state({ state: 'connecting', alive: true })).toBe('starting');
});
