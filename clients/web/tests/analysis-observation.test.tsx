// @vitest-environment happy-dom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { analysisTabs } from '../src/analyses/registry';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import { SessionAnalyticsPanel } from '../src/SessionAnalyticsPanel';

const fixture = JSON.parse(
  readFileSync(
    resolve(__dirname, '../../../contracts/fixtures/native-analysis/observation.json'),
    'utf8',
  ),
) as { cases: { name: string; expected: { result: unknown } }[] };
const oracle = (name: string) => fixture.cases.find((item) => item.name === name)!.expected.result;
const envelope = (data: unknown) => ({
  contract: 'openradioinspector-platform',
  contract_version: 1,
  data,
});

let element: HTMLDivElement;
let root: Root;
const request = vi.fn<(path: string, body?: unknown) => Promise<unknown>>();

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  setLocale('en');
  request.mockReset();
  element = document.createElement('div');
  root = createRoot(element);
});
afterEach(async () => {
  await act(async () => root.unmount());
  vi.restoreAllMocks();
  setLocale('ru');
});

async function mount(sweepId = 's2', features?: Record<string, unknown>) {
  await act(async () =>
    root.render(
      <SessionAnalyticsPanel
        api={new Api({ request })}
        sessionId="sess/1"
        streamId="spectrum"
        sweepId={sweepId}
        features={features}
      />,
    ),
  );
}
const button = (text: string) =>
  [...element.querySelectorAll('button')].find((item) => item.textContent === text);
const click = (text: string) => act(async () => button(text)!.click());
const input = (name: string) => element.querySelector(`input[name="${name}"]`) as HTMLInputElement;
async function type(name: string, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(input(name), value);
    input(name).dispatchEvent(new Event('input', { bubbles: true }));
  });
}
const submit = () =>
  act(async () => {
    element
      .querySelector('form')!
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
const text = () => element.textContent ?? '';

it('registers unique tabs and hides those the core lacks', async () => {
  expect(new Set(analysisTabs.map((tab) => tab.id)).size).toBe(analysisTabs.length);
  await mount('s2', { sweep_intercept: false, observation_conclusion: true });
  expect(button('Intercept bounds')).toBeUndefined();
  expect(button('Window conclusion')).toBeDefined();
});

it('computes intercept bounds for the selected sweep and exports the artifact', async () => {
  request.mockResolvedValue(envelope(oracle('sweep_intercept/incomplete')));
  await mount();
  await click('Intercept bounds');
  expect(input('sweep').value).toBe('s2');
  await type('before', '5');
  await submit();
  expect(request.mock.calls[0].slice(0, 2)).toEqual([
    '/api/v1/sessions/sess%2F1/sweep-intercept',
    { sweep_id: 's2', before: 5, after: 4, durations_seconds: [1, 5, 30] },
  ]);
  expect(text()).toContain('3 sweeps missing before');
  const cells = [...element.querySelectorAll('tbody tr:first-child td')].map((c) => c.textContent);
  expect(cells).toEqual(['0.3 s', '0.83 %', '15 %', '44.17 %']);

  const blobs: Blob[] = [];
  vi.spyOn(URL, 'createObjectURL').mockImplementation((blob) => {
    blobs.push(blob as Blob);
    return 'blob:x';
  });
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
  await click('Export JSON');
  expect(JSON.parse(await blobs[0].text())).toEqual({
    format: 'openradioinspector-sweep-intercept',
    format_version: 1,
    data: JSON.parse(JSON.stringify(oracle('sweep_intercept/incomplete'))),
  });

  await mount('s3');
  expect(input('sweep').value).toBe('s3');
  expect(button('Export JSON')).toBeUndefined();
});

it('builds a conclusion with and without a threshold', async () => {
  request.mockResolvedValueOnce(envelope(oracle('threshold-1')));
  request.mockResolvedValueOnce(envelope(oracle('observation_conclusion/single')));
  await mount();
  await click('Window conclusion');
  await type('threshold', '-80.5');
  await submit();
  expect(request.mock.calls[0][1]).toMatchObject({ threshold_dbm: -80.5 });
  expect(text()).toContain('6 / 20');
  expect(text()).toContain('does not identify a source');
  await type('threshold', '');
  await submit();
  expect(request.mock.calls[1][1]).not.toHaveProperty('threshold_dbm');
  expect(text()).toContain('No threshold was set');
  expect(text()).toContain('one sweep and no scan cycles');
});

it('rejects invalid input locally and shows server errors', async () => {
  setLocale('ru');
  request.mockResolvedValue({ error: { code: 'sweep_not_found', message: 'Свип не найден' } });
  await mount();
  await click('Границы перехвата');
  await type('durations', '1, 1');
  await submit();
  expect(request).not.toHaveBeenCalled();
  expect(element.querySelector('[role="alert"]')?.textContent).toContain('различных');
  await type('durations', '2');
  await submit();
  expect(element.querySelector('[role="alert"]')?.textContent).toBe('Свип не найден');
});
