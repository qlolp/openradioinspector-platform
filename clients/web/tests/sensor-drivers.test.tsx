// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import { SensorDriverCatalog } from '../src/SensorDriverCatalog';
import {
  filterDrivers,
  parseDriverCatalog,
  settingDefault,
  settingRange,
  type SensorDriver,
} from '../src/sensor-drivers';

const simulator: SensorDriver = {
  id: 'tinysa-sim',
  title: 'tinySA simulator',
  description: 'Repeatable synthetic spectrum with configurable emitters.',
  role: 'spectrum_analyzer',
  unit: 'dBm',
  simulated: true,
  validation: 'synthetic',
  connection: { kind: 'internal' },
  channels: [{ id: 'spectrum', title: 'Spectrum', kind: 'spectrum', unit: 'dBm' }],
  settings: [
    {
      key: 'points',
      title: 'Points',
      kind: 'integer',
      required: false,
      min: 2,
      max: 4096,
      default_number: 201,
    },
  ],
  additional_settings: true,
  capabilities: ['scan_plan'],
  profiles: [],
  links: [],
  available: true,
};
const climate: SensorDriver = {
  ...simulator,
  id: 'climate',
  title: 'Climate probe',
  description: '',
  role: 'sensor',
  unit: 'Cel',
  simulated: false,
  validation: 'not_run',
  connection: { kind: 'serial', default_baud: 9600, allowed_baud: [9600] },
  channels: [{ id: 't', title: 'Temperature', kind: 'scalar', unit: 'Cel' }],
  settings: [],
  capabilities: ['future_capability'],
  links: [{ kind: 'peer', title: 'Peer', target_roles: ['receiver'], max_links: 1 }],
  available: false,
  unavailable_reason: 'serial_disabled',
};
const catalog = { schema_version: 1, max_instances: 32, drivers: [simulator, climate] };
const envelope = (data: unknown) => ({
  contract: 'openradioinspector-platform',
  contract_version: 1,
  data,
});

let cleanup: (() => Promise<void>) | undefined;
afterEach(async () => {
  await cleanup?.();
  cleanup = undefined;
  setLocale('ru');
});

async function mount(request: (path: string, body?: unknown) => Promise<unknown>) {
  const element = document.createElement('div');
  const root = createRoot(element);
  cleanup = () => act(async () => root.unmount());
  const api = new Api({ request } as ConstructorParameters<typeof Api>[0]);
  await act(async () => root.render(<SensorDriverCatalog api={api} />));
  return element;
}
const click = (element: Element, selector = 'button') =>
  act(async () => (element.querySelector(selector) as HTMLButtonElement).click());
const choose = (element: Element, value: string) =>
  act(async () => {
    const select = element.querySelector('select')!;
    select.value = value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });

it('loads the catalog on demand and renders built-in and new drivers', async () => {
  setLocale('ru');
  const request = vi.fn(async () => envelope(catalog));
  const element = await mount(request);
  expect(request).not.toHaveBeenCalled();
  await click(element);
  expect(request.mock.calls[0]).toMatchObject({ 0: '/api/v1/sensor-drivers', 1: undefined });
  const content = element.textContent;
  expect(content).toContain('Симулятор tinySA');
  expect(content).toContain('Climate probe');
  expect(content).toContain('Скалярное значение');
  expect(content).toContain('9600 бод');
  expect(content).toContain('Доступ к последовательным портам на этом узле выключен');
  expect(content).toContain('future_capability');
  expect(content).toContain('2 – 4096');
  await choose(element, 'available');
  expect(element.querySelectorAll('.driver-card')).toHaveLength(1);
  await act(async () => setLocale('en'));
  expect(element.textContent).toContain('tinySA simulator');
  await click(element);
  expect(element.querySelector('.driver-card')).toBeNull();
});

it('recovers from a failed or malformed response and shows an empty filter', async () => {
  setLocale('en');
  const request = vi
    .fn()
    .mockRejectedValueOnce(Error('offline'))
    .mockResolvedValueOnce(envelope({ schema_version: 1, max_instances: 4, drivers: [{}] }))
    .mockResolvedValue(envelope({ ...catalog, drivers: [simulator] }));
  const element = await mount(request);
  await click(element);
  expect(element.querySelector('[role=alert]')).not.toBeNull();
  await click(element, '[role=alert] button');
  expect(element.querySelector('[role=alert]')).not.toBeNull();
  await click(element, '[role=alert] button');
  expect(element.querySelector('[role=alert]')).toBeNull();
  await choose(element, 'hardware');
  expect(element.textContent).toContain('No drivers match this filter.');
});

it('validates, filters and formats catalog data', () => {
  expect(parseDriverCatalog(catalog).drivers).toHaveLength(2);
  expect(() => parseDriverCatalog({ ...catalog, schema_version: 2 })).toThrow();
  expect(filterDrivers(catalog.drivers, 'hardware')).toEqual([climate]);
  expect(filterDrivers(catalog.drivers, 'simulated')).toEqual([simulator]);
  const base = { key: 'k', title: 'K', kind: 'number', required: false };
  expect(settingRange({ ...base, min: 0, unit: 'dB' })).toBe('≥ 0 dB');
  expect(settingRange({ ...base, max: 5 })).toBe('≤ 5');
  expect(settingRange({ ...base, integer_choices: [10, 30], unit: 'Hz' })).toBe('10, 30 Hz');
  expect(settingRange(base)).toBeUndefined();
  expect(settingDefault({ ...base, default_number: 0, unit: 's' })).toBe('0 s');
  expect(settingDefault(base)).toBeUndefined();
});
