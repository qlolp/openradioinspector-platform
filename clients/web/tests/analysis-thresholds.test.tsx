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
    resolve(__dirname, '../../../contracts/fixtures/native-analysis/thresholds.json'),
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

async function mount(sweepId = 's1', features?: Record<string, unknown>) {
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

const editor = () => element.querySelector('textarea[name="mask"]') as HTMLTextAreaElement;
async function edit(value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(editor(), value);
    editor().dispatchEvent(new Event('input', { bubbles: true }));
  });
}
async function choose(content: BlobPart) {
  const picker = input('maskFile');
  Object.defineProperty(picker, 'files', {
    configurable: true,
    value: [new File([content], 'mask.json')],
  });
  await act(async () => {
    picker.dispatchEvent(new Event('change', { bubbles: true }));
  });
  await act(async () => new Promise((done) => setTimeout(done, 20)));
}
function captureDownloads() {
  const saved: { name: string; blob: Blob }[] = [];
  let blob: Blob;
  vi.spyOn(URL, 'createObjectURL').mockImplementation((value) => {
    blob = value as Blob;
    return 'blob:x';
  });
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
    this: HTMLAnchorElement,
  ) {
    saved.push({ name: this.download, blob });
  });
  return saved;
}
const alert = () => element.querySelector('[role="alert"]')?.textContent;

it('hides tabs the core lacks', async () => {
  await mount('s1', { adaptive_sweep_threshold: false, three_sweep_thresholds: true });
  expect(button('Adaptive threshold')).toBeUndefined();
  expect(button('Three thresholds')).toBeDefined();
});

it('computes the adaptive threshold over GET and exports it', async () => {
  const result = oracle('sweep_threshold/spectrum') as { region_count: number };
  request.mockResolvedValue(envelope(result));
  await mount('a b&c');
  await click('Adaptive threshold');
  await type('window', '9');
  await type('margin', '4,5');
  await submit();
  expect(request.mock.calls[0].slice(0, 2)).toEqual([
    '/api/v1/sessions/sess%2F1/sweep-threshold?sweep_id=a+b%26c&window_points=9&margin_db=4.5',
    undefined,
  ]);
  expect(element.querySelectorAll('polyline')).toHaveLength(3);
  expect(element.querySelectorAll('tbody tr')).toHaveLength(result.region_count);
  const saved = captureDownloads();
  await click('Export JSON');
  expect(saved[0].name).toBe('sweep-threshold.json');
  expect(JSON.parse(await saved[0].blob.text())).toEqual({
    format: 'openradioinspector-sweep-threshold',
    format_version: 1,
    data: result,
  });
  await type('margin', '5');
  expect(button('Export JSON')).toBeUndefined();
});

it('applies three lines in input order', async () => {
  request.mockResolvedValue(envelope(oracle('sweep_three_thresholds/equal-is-not-above')));
  await mount();
  await click('Three thresholds');
  await type('line1', '-80');
  await type('line2', '−70');
  await type('line3', '0');
  await submit();
  expect(request.mock.calls[0].slice(0, 2)).toEqual([
    '/api/v1/sessions/sess%2F1/sweep-three-thresholds',
    { sweep_id: 's1', levels_dbm: [-80, -70, 0] },
  ]);
  const lines = [
    ...element.querySelectorAll('[data-testid="sweep-three-thresholds-results"] section'),
  ].map((item) => item.textContent);
  expect(lines[0]).toContain('2 / 5');
  expect(lines[1]).toContain('No bin is above the threshold');
  expect(lines).toHaveLength(3);
});

it('builds, imports, applies and saves a mask', async () => {
  const result = oracle('sweep_mask_analysis/basic') as { mask: unknown };
  request.mockResolvedValueOnce(envelope({ frequencies_hz: [100, 200, 300] }));
  request.mockResolvedValueOnce(envelope(result));
  await mount();
  await click('Sweep mask');
  await submit();
  expect(alert()).toContain('Enter the mask JSON');
  await click('Example for this sweep');
  expect(request.mock.calls[0][0]).toBe('/api/v1/sessions/sess%2F1/sweeps/s1');
  expect(JSON.parse(editor().value).vertices).toEqual([
    { frequency_hz: 100, limit_dbm: -80 },
    { frequency_hz: 300, limit_dbm: -80 },
  ]);
  await choose('x'.repeat(65537));
  expect(alert()).toContain('65536');
  await choose(new Uint8Array([0xff]));
  expect(alert()).toContain('UTF-8');
  const raw = '{"a":1,"a":2}';
  await choose(raw);
  expect(editor().value).toBe(raw);
  await edit(raw + ' ');
  await submit();
  expect(request.mock.calls[1].slice(0, 2)).toEqual([
    '/api/v1/sessions/sess%2F1/sweep-mask-analysis',
    { sweep_id: 's1', mask_json: raw + ' ' },
  ]);
  expect(text()).toContain('Lab');
  const saved = captureDownloads();
  await click('Save mask');
  expect(saved[0].name).toBe('spectral-mask.json');
  expect(JSON.parse(await saved[0].blob.text())).toEqual(result.mask);
});

it('rejects invalid input locally and shows server errors', async () => {
  setLocale('ru');
  request.mockResolvedValue({
    error: { code: 'threshold_incompatible', message: 'Нужны хотя бы 3 точки' },
  });
  await mount();
  await click('Адаптивный порог');
  await type('window', '20');
  await submit();
  expect(alert()).toContain('нечётное');
  await type('window', '21');
  await type('margin', '121');
  await submit();
  expect(alert()).toContain('Запас');
  expect(request).not.toHaveBeenCalled();
  await type('margin', '6');
  await submit();
  expect(alert()).toBe('Нужны хотя бы 3 точки');
});

it('plots every bin when all of them share one frequency', async () => {
  const result = oracle('sweep_threshold/basic') as object;
  request.mockResolvedValue(envelope({ ...result, frequencies_hz: [100, 100, 100, 100] }));
  await mount();
  await click('Adaptive threshold');
  await submit();
  const points = element.querySelector('polyline')!.getAttribute('points')!.split(' ');
  expect(points.map((point) => point.split(',')[0])).toEqual(['0.0', '266.7', '533.3', '800.0']);
  expect(new Set(points.map((point) => point.split(',')[1])).size).toBe(4);
  expect(text()).toContain('Bin 4 of 4');
});
