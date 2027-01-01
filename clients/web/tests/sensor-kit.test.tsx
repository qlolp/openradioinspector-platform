// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import type { DriverCatalog, DriverSetting, SensorDriver } from '../src/sensor-drivers';
import {
  addInstance,
  blocking,
  canAdd,
  checkKit,
  driverFields,
  duplicateInstance,
  emptyKit,
  kitFromSession,
  kitSession,
  parseField,
  removeInstance,
  startKit,
  type Kit,
} from '../src/sensor-kit';
import { SensorKitBuilder } from '../src/SensorKitBuilder';
import type { Session, WorkerStatus } from '../src/types';

const setting = (key: string, kind: string, more: Partial<DriverSetting> = {}): DriverSetting => ({
  key,
  title: key,
  kind,
  required: false,
  ...more,
});
const analyzer: SensorDriver = {
  id: 'future-analyzer',
  title: 'Future analyzer',
  description: '',
  role: 'spectrum_analyzer',
  unit: 'dBm',
  simulated: true,
  validation: 'synthetic',
  connection: { kind: 'internal' },
  channels: [{ id: 's', title: 'S', kind: 'spectrum', unit: 'dBm' }],
  settings: [
    setting('start_hz', 'integer', { min: 10, max: 1000, default_number: 100, unit: 'Hz' }),
    setting('gain', 'number', { min: -5 }),
    setting('fast', 'boolean', { default_boolean: false }),
    setting('plan', 'object'),
    setting('period_s', 'number', { min: 0, max: 3600, default_number: 0.5 }),
  ],
  additional_settings: true,
  capabilities: ['scan_plan'],
  profiles: [],
  links: [{ kind: 'context', title: 'Context', target_roles: ['sensor'], max_links: 1 }],
  available: true,
};
const probe: SensorDriver = {
  ...analyzer,
  id: 'probe',
  title: 'Probe',
  role: 'sensor',
  unit: 'Cel',
  simulated: false,
  validation: 'not_run',
  connection: { kind: 'serial', default_baud: 9600, allowed_baud: [9600, 19200] },
  channels: [{ id: 't', title: 'T', kind: 'scalar', unit: 'Cel' }],
  settings: [
    setting('mode', 'text', { required: true, text_choices: ['a', 'b'] }),
    setting('tags', 'list'),
  ],
  additional_settings: false,
  capabilities: [],
  links: [],
  max_instances: 2,
};
const catalog: DriverCatalog = { schema_version: 1, max_instances: 4, drivers: [analyzer, probe] };
const codes = (kit: Kit) => checkKit(catalog, kit).map((issue) => issue.code);

function sample(): Kit {
  let kit = addInstance({ ...emptyKit(), name: ' Kit ' }, analyzer);
  kit = addInstance(kit, probe);
  const [a, p] = kit.instances;
  p.endpoint = ' com3 ';
  p.values.mode = 'a';
  return { ...kit, links: [{ kind: 'context', from: a.id, to: p.id }] };
}

it('builds a session from the catalog and restores it as a draft', () => {
  const kit = sample();
  kit.instances[0].extra = '{"other": 1}';
  const body = kitSession(catalog, kit);
  expect(body.name).toBe('Kit');
  const [a, p] = body.streams;
  expect(a).toMatchObject({ role: 'spectrum_analyzer', level_unit: 'dBm' });
  expect(a).not.toHaveProperty('port');
  expect(a.settings).toEqual({
    adapter: 'future-analyzer',
    start_hz: 100,
    fast: false,
    period_s: 0.5,
    other: 1,
  });
  expect(p).toMatchObject({
    role: 'sensor',
    level_unit: 'Cel',
    port: 'com3',
    settings: { adapter: 'probe', mode: 'a', baud: 9600 },
  });
  expect(body.metadata.sensor_kit).toEqual({
    version: 1,
    start: 'parallel',
    links: [{ kind: 'context', from: a.id, to: p.id }],
  });
  const restored = kitFromSession(catalog, { ...body, id: 's', state: 'stopped' } as Session);
  const again = kitSession(catalog, restored);
  expect(again.streams[0].settings).toEqual(a.settings);
  expect(again.streams[0].id).not.toBe(a.id);
  expect(again.metadata.sensor_kit.links[0].to).toBe(again.streams[1].id);
});

it('validates fields by schema and defers advisory ranges to the driver', () => {
  const [hz, gain, fast, plan, period] = analyzer.settings;
  expect(parseField(analyzer, hz, '1.5')).toEqual({ issue: 'integer' });
  expect(parseField(analyzer, hz, '5000')).toEqual({ value: 5000, issue: 'range', advisory: true });
  expect(parseField(probe, hz, '5000')).toEqual({ issue: 'range' });
  expect(parseField(analyzer, period, '4000')).toEqual({ issue: 'range' });
  expect(parseField(analyzer, gain, '-1,5')).toEqual({ value: -1.5 });
  expect(parseField(analyzer, gain, '0x10')).toEqual({ issue: 'number' });
  expect(parseField(analyzer, fast, 'true')).toEqual({ value: true });
  expect(parseField(analyzer, plan, '[]')).toEqual({ issue: 'object' });
  expect(parseField(analyzer, plan, '{')).toEqual({ issue: 'json' });
  expect(parseField(probe, probe.settings[0], 'c')).toEqual({ issue: 'choice' });
  expect(parseField(probe, probe.settings[0], '')).toEqual({ issue: 'required' });
  expect(parseField(probe, probe.settings[1], '{}')).toEqual({ issue: 'list' });
  expect(parseField(probe, setting('x', 'future'), '')).toEqual({});
  expect(parseField(probe, setting('x', 'future', { required: true }), '')).toEqual({
    issue: 'unsupported',
  });
  expect(driverFields(probe).at(-1)?.key).toBe('baud');

  const kit = sample();
  kit.instances[0].values.plan = '{"a":1}';
  expect(kitSession(catalog, kit).streams[0].settings).not.toHaveProperty('period_s');
  kit.instances[0].extra = '{"adapter":"x"}';
  expect(codes(kit)).toEqual(['reserved']);
  expect(() => kitSession(catalog, kit)).toThrow();
});

it('enforces limits, unique endpoints and declared links', () => {
  expect(codes(emptyKit())).toEqual(['nameRequired', 'empty']);
  let kit = sample();
  const [a, p] = kit.instances;
  kit = duplicateInstance(kit, p.id);
  expect(canAdd(catalog, kit, probe)).toBe(false);
  expect(codes(kit)).toEqual(['endpointRequired']);
  kit.instances[2].endpoint = 'COM3';
  expect(codes(kit)).toEqual(['endpointTwice']);
  kit.instances[2].endpoint = 'COM4';
  const third = kit.instances[2];
  expect(
    codes({ ...kit, links: [...kit.links, { kind: 'context', from: a.id, to: third.id }] }),
  ).toEqual(['link']);
  expect(codes({ ...kit, links: [{ kind: 'context', from: p.id, to: a.id }] })).toEqual(['link']);
  expect(removeInstance(kit, p.id).links).toEqual([]);
  kit = addInstance(addInstance(kit, analyzer), analyzer);
  expect(blocking(checkKit(catalog, kit))[0].code).toBe('tooMany');
  const gone = { ...catalog, drivers: [{ ...analyzer, available: false }] };
  expect(checkKit(gone, sample()).map((i) => i.code)).toEqual([
    'unavailable',
    'unknownDriver',
    'link',
  ]);
});

const envelope = (data: unknown) => ({
  contract: 'openradioinspector-platform',
  contract_version: 1,
  data,
});
const status = (stream_id: string, more: Partial<WorkerStatus> = {}): WorkerStatus => ({
  stream_id,
  device: stream_id,
  adapter: 'x',
  state: 'running',
  alive: true,
  measurements: 3,
  current: {},
  ...more,
});
const connect = (request: (path: string, body?: unknown) => Promise<unknown>) =>
  new Api({ request } as ConstructorParameters<typeof Api>[0]);

it('requests idle streams concurrently and isolates failures', async () => {
  const session = {
    id: 's',
    name: 'S',
    state: 'running',
    streams: ['a', 'b', 'c'].map((id) => ({ id, device: id, settings: {} })),
  } as unknown as Session;
  const calls: string[] = [];
  let release!: () => void;
  const gate = new Promise<void>((resolve) => (release = resolve));
  const api = connect(async (path) => {
    calls.push(path);
    await gate;
    return path.includes('/b/')
      ? { error: { code: 'x', message: 'port busy' } }
      : envelope(status('c'));
  });
  const started = startKit(api, session, [status('a')], () => {});
  expect(calls).toHaveLength(2);
  release();
  const [b, c] = await started;
  expect(b).toMatchObject({ stream_id: 'b', state: 'error', last_error: 'port busy' });
  expect(c.alive).toBe(true);
});

let cleanup: (() => Promise<void>) | undefined;
afterEach(async () => {
  await cleanup?.();
  cleanup = undefined;
  setLocale('ru');
});
async function mount(request: (path: string, body?: unknown) => Promise<unknown>) {
  const element = document.createElement('div');
  document.body.append(element);
  const root = createRoot(element);
  cleanup = async () => {
    await act(async () => root.unmount());
    element.remove();
  };
  const api = connect(request);
  await act(async () =>
    root.render(<SensorKitBuilder api={api} sessions={[]} reload={async () => {}} />),
  );
  return element;
}
const find = <T extends HTMLElement>(element: Element, name: string) =>
  element.querySelector(`[name="${name}"]`) as T;
const click = (target: Element) => act(async () => (target as HTMLElement).click());
const enter = (element: Element, name: string, value: string) =>
  act(async () => {
    const input = find<HTMLInputElement>(element, name);
    const proto = Object.getPrototypeOf(input);
    Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(input, value);
    input.dispatchEvent(
      new Event(input.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }),
    );
  });

it('assembles, starts and stops a combination in the panel', async () => {
  setLocale('en');
  let session!: Session;
  let workers: WorkerStatus[] = [];
  const request = vi.fn(async (path: string, body?: unknown) => {
    const route = path.replace('/api/v1', '');
    if (route === '/sensor-drivers') return envelope(catalog);
    if (route === '/sessions') {
      session = { ...(body as Session), id: 's1', state: 'draft' };
      workers = session.streams.map((s) =>
        status(s.id, { alive: false, state: 'disconnected', measurements: 0 }),
      );
      return envelope(session);
    }
    if (route === '/sessions/s1/start')
      return envelope((session = { ...session, state: 'running' }));
    if (route === '/sessions/s1/stop')
      return envelope((session = { ...session, state: 'stopped' }));
    if (route === '/sessions/s1/workers/start') {
      workers = [status(workers[0].stream_id), workers[1]];
      return envelope([
        workers[0],
        { ...workers[1], state: 'error', last_error: 'probe is silent' },
      ]);
    }
    if (route === '/sessions/s1/workers/stop')
      workers = workers.map((w) => ({ ...w, alive: false, state: 'disconnected' }));
    return envelope(workers);
  });
  const element = await mount(request);
  expect(request).not.toHaveBeenCalled();
  await click(element.querySelector('button')!);
  await click(find(element, 'save'));
  expect(element.querySelector('[role=alert]')?.textContent).toContain('Enter a combination name.');
  await enter(element, 'kit-name', 'Bench');
  await click(find(element, 'add'));
  await enter(element, 'driver', 'probe');
  await click(find(element, 'add'));
  await enter(element, 'endpoint', '/dev/ttyUSB0');
  await enter(element, 'mode', 'b');
  await enter(element, 'start_hz', '5000');
  expect(element.textContent).toContain('The driver will check this value at start.');
  await click(element.querySelector('.kit-links input')!);
  expect(find<HTMLButtonElement>(element, 'launch').disabled).toBe(true);
  await click(find(element, 'confirm'));
  await click(find(element, 'launch'));
  expect(session.streams).toHaveLength(2);
  expect(element.textContent).toContain('Active streams: 1 / 2');
  expect(element.textContent).toContain('probe is silent');
  expect(element.textContent).toContain('Context → Probe');
  await click(find(element, 'stop-all'));
  expect(element.textContent).toContain('Active streams: 0 / 2');
  await click(find(element, 'finish'));
  expect(element.textContent).toContain('This session is finished.');
  await click(find(element, 'copy'));
  expect(find<HTMLInputElement>(element, 'start_hz').value).toBe('5000');
  await act(async () => setLocale('ru'));
  expect(element.textContent).toContain('Конструктор комбинаций');
});

it('retries a failed catalog load', async () => {
  setLocale('en');
  const request = vi
    .fn()
    .mockRejectedValueOnce(Error('offline'))
    .mockResolvedValue(envelope(catalog));
  const element = await mount(request);
  await click(element.querySelector('button')!);
  await click(element.querySelector('[role=alert] button')!);
  expect(find(element, 'kit-name')).not.toBeNull();
});
