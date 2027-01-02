// @vitest-environment happy-dom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { tabs } from '../src/analyses/compare';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';

interface Source {
  id: string;
  stream_id: string;
  interval: { started_at: string; ended_at: string };
  level_unit: string;
  frequencies_hz: number[];
}
const fixture = JSON.parse(
  readFileSync(
    resolve(__dirname, '../../../contracts/fixtures/native-analysis/compare.json'),
    'utf8',
  ),
) as {
  cases: { name: string; session_id: string; sweeps: Source[]; expected: { result: unknown } }[];
};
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

const session = fixture.cases[0].session_id;
const base = `/api/v1/sessions/${encodeURIComponent(session)}/`;
const find = (name: string) => fixture.cases.find((item) => item.name === name)!;
const summary = (s: Source) => ({
  ...s,
  point_count: s.frequencies_hz.length,
  min_frequency_hz: s.frequencies_hz[0],
  max_frequency_hz: s.frequencies_hz.at(-1),
});
const saved = (name: string, sweep_id: string) => ({
  id: `ref-${name}`,
  name,
  sweep_id,
  interval: find('compare_sweeps/pair').sweeps[0].interval,
});

function serve(name: string, options: { saved?: unknown; answer?: unknown; cursor?: string } = {}) {
  const item = find(name);
  const items = item.sweeps.map(summary).reverse();
  request.mockImplementation(async (path, body) => {
    const route = path.slice(base.length);
    if (route.startsWith('sweep-summaries'))
      return envelope(
        route.includes('after=')
          ? { items: [summary({ ...item.sweeps[0], id: 'older' })], next_cursor: null }
          : { items, next_cursor: options.cursor ?? null },
      );
    if (route.startsWith('sweeps/')) return envelope({ ...item.sweeps[0], id: 'outside' });
    if (route.startsWith('sweep-references')) {
      if (body) {
        const { name, sweep_id } = body as { name: string; sweep_id: string };
        return envelope(saved(name, sweep_id));
      }
      return options.saved ?? envelope({ items: [saved('Quiet', 'archived')] });
    }
    return options.answer ?? envelope(item.expected.result);
  });
}
async function mount(id: string, sweepId?: string) {
  const { Component } = tabs.find((tab) => tab.id === id)!;
  await act(async () =>
    root.render(
      <Component
        api={new Api({ request })}
        sessionId={session}
        streamId="spectrum"
        sweepId={sweepId}
      />,
    ),
  );
}
const select = (name: string) =>
  element.querySelector(`select[name="${name}"]`) as HTMLSelectElement;
const choose = (name: string, value: string) =>
  act(async () => {
    select(name).value = value;
    select(name).dispatchEvent(new Event('change', { bubbles: true }));
  });
const alert = () => element.querySelector('[role="alert"]')?.textContent;
const boxes = () => [...element.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
const last = () => request.mock.calls.at(-1)!;

it('compares two sweeps, exports the result and pages older sweeps', async () => {
  serve('compare_sweeps/pair', { cursor: 'next' });
  await mount('sweep-comparison', 't');
  expect(request.mock.calls[0][0]).toBe(`${base}sweep-summaries?limit=100&stream_id=spectrum`);
  expect(select('reference').value).toBe('r');
  expect(text()).toContain('Quiet');
  await submit();
  expect(last()[0]).toBe(`${base}sweep-comparison?reference_id=r&target_id=t`);
  expect(text()).toContain('+5 dB');
  expect(text()).toContain('-5 dB');
  const blobs: Blob[] = [];
  vi.spyOn(URL, 'createObjectURL').mockImplementation((blob) => {
    blobs.push(blob as Blob);
    return 'blob:x';
  });
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
  await click('Export JSON');
  expect(JSON.parse(await blobs[0].text())).toEqual({
    format: 'openradioinspector-sweep-comparison',
    format_version: 1,
    data: oracle('compare_sweeps/pair'),
  });
  await click('Load older sweeps');
  expect(text()).toContain('older');
  await choose('reference', 'archived');
  expect(button('Export JSON')).toBeUndefined();
  await submit();
  expect(alert()).toContain('other sweeps');
});

it('saves a named reference', async () => {
  serve('compare_sweeps/pair');
  await mount('sweep-comparison', 't');
  const save = () =>
    act(async () => {
      element
        .querySelectorAll('form')[1]
        .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    });
  await save();
  expect(alert()).toContain('1–80');
  await type('reference-name', ' Morning ');
  await save();
  expect(last().slice(0, 2)).toEqual([
    `${base}sweep-references`,
    { name: 'Morning', sweep_id: 'r' },
  ]);
  expect(element.querySelector('[role="status"]')?.textContent).toContain('Morning');
  expect(select('reference').value).toBe('r');
  expect(select('reference').selectedOptions[0].textContent).toContain('Morning');
});

it('keeps comparing without a catalog and loads a sweep outside the page', async () => {
  serve('compare_sweeps/pair', { saved: { error: { code: 'x', message: 'no catalog' } } });
  await mount('sweep-comparison', 'outside');
  expect(select('target').value).toBe('outside');
  expect(text()).toContain('no catalog');
  expect(button('Save reference')).toBeUndefined();
});

it('averages the chosen references', async () => {
  serve('sweep_average_comparison/average');
  await mount('sweep-average-comparison', 't');
  expect(boxes().map((box) => box.checked)).toEqual([true, true, true]);
  await click('Clear selection');
  await submit();
  expect(alert()).toContain('2–16');
  for (const box of boxes().reverse()) await act(async () => box.click());
  await submit();
  expect(last().slice(0, 2)).toEqual([
    `${base}sweep-average-comparison`,
    { reference_ids: ['a', 'b', 'c'], target_id: 't' },
  ]);
  expect(text()).toContain('Mean power of 3 sweeps');
});

it('detects change regions', async () => {
  serve('sweep_average_change_detection/regions');
  await mount('sweep-average-change-detection');
  for (const box of boxes().reverse()) await act(async () => box.click());
  for (const box of boxes().reverse()) await act(async () => box.click());
  await type('threshold', '121');
  await submit();
  expect(alert()).toContain('0 to 120');
  await type('threshold', '6');
  await submit();
  expect(last()[1]).toEqual({
    reference_ids: ['a', 'b', 'c'],
    target_id: 't',
    minimum_increase_db: 6,
    minimum_bins: 2,
  });
  expect(element.querySelectorAll('tbody tr')).toHaveLength(2);
  expect(element.querySelectorAll('rect')).toHaveLength(2);
});

it('shows server errors and an empty session', async () => {
  setLocale('ru');
  serve('sweep_average_comparison/average', {
    answer: { error: { code: 'average_reference_incompatible', message: 'Несовместимо' } },
  });
  await mount('sweep-average-comparison');
  await submit();
  expect(alert()).toBe('Несовместимо');
  await act(async () => root.render(null));
  request.mockResolvedValue(envelope({ items: [], next_cursor: null }));
  await mount('sweep-comparison');
  expect(text()).toContain('нет архивных свипов');
});

it('keeps the selection behind a result when older sweeps load', async () => {
  serve('sweep_average_comparison/average', { cursor: 'next' });
  await mount('sweep-average-comparison', 't');
  await submit();
  await click('Load older sweeps');
  expect(boxes()).toHaveLength(4);
  expect(boxes().filter((box) => box.checked)).toHaveLength(3);
  expect(button('Export JSON')).toBeDefined();
});
