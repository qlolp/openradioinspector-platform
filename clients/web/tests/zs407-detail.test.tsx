// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import type { DisplaySweep, Session, Sweep } from '../src/types';
import type { Desk } from '../src/useDesk';
import { extractZs407GuardStatus } from '../src/zs407';
import {
  extractZs407Details,
  mergeZs407Details,
  parseZs407Detail,
  parseZs407DetailScan,
  zs407DetailEligible,
} from '../src/zs407-detail';
import { Zs407DetailPanel } from '../src/Zs407Detail';
import { Zs407Receive } from '../src/Zs407Receive';
import {
  TARGET,
  fineScan,
  guardEvent,
  guardSession,
  guardSweep,
  peakSweep,
} from './zs407-detail-fixture';

vi.mock('../src/charts', () => ({
  Spectrum: ({ sweep }: { sweep: DisplaySweep }) => <output>{sweep.id}</output>,
  Waterfall: () => null,
}));

const base = { version: 1, step_hz: 30_000 };
const peak = { ...base, status: 'peak', peak_hz: TARGET + 60_000, peak_dbm: -53 };

it('reads the core hz field for smart and field guard events', () => {
  const smart = extractZs407GuardStatus(guardSweep(0, [guardEvent()]));
  expect(smart?.recentEvents[0]).toMatchObject({ frequencyHz: TARGET, levelDbm: -60 });
  const field = guardSweep(0, [], {
    smart_guard: undefined,
    field_guard: { armed: true, events: [{ kind: 'new', hz: 99_000_000, level_dbm: -50 }] },
  });
  expect(extractZs407GuardStatus(field)?.recentEvents[0].frequencyHz).toBe(99_000_000);
  const later = extractZs407GuardStatus(guardSweep(2), undefined, [field, guardSweep(1)]);
  expect(later?.recentEvents[0].frequencyHz).toBe(99_000_000);
});

it('accepts every v1 status and drops damaged evidence', () => {
  for (const status of ['not_seen', 'ambiguous', 'unavailable'])
    expect(parseZs407Detail({ ...base, status }, TARGET)?.status).toBe(status);
  expect(parseZs407Detail(peak, TARGET)).toMatchObject({ status: 'peak', peakDbm: -53 });
  for (const bad of [
    null,
    { ...peak, version: 2 },
    { ...peak, step_hz: 10_000 },
    { ...peak, status: 'other' },
    { ...peak, peak_hz: TARGET + 300_000 },
    { ...peak, peak_hz: TARGET + 0.5 },
    { ...peak, peak_dbm: undefined },
    { ...peak, width_hz: 120_000 },
    { ...peak, width_hz: 120_000, shape: 'broad' },
    { ...peak, ended_at: 'yesterday' },
    { ...base, status: 'not_seen', peak_hz: TARGET },
  ])
    expect(parseZs407Detail(bad, TARGET)).toBeUndefined();
});

it('links the raw trace only to its own event and grid', () => {
  const detail = parseZs407Detail(peak, TARGET)!;
  const scan = fineScan(0, 'e');
  expect(parseZs407DetailScan(scan, 'e', TARGET, detail)?.levels).toHaveLength(161);
  for (const bad of [
    { ...scan, event_id: 'other' },
    { ...scan, target_hz: TARGET + 1 },
    { ...scan, level_unit: 'dB' },
    { ...scan, levels: scan.levels.slice(1) },
    { ...scan, frequencies_hz: scan.frequencies_hz.map((f) => f + 1) },
    { ...scan, levels: scan.levels.map(() => -90) },
    {
      ...scan,
      interval: { started_at: scan.interval.ended_at, ended_at: scan.interval.started_at },
    },
  ])
    expect(parseZs407DetailScan(bad, 'e', TARGET, detail)).toBeUndefined();
  const gone = parseZs407Detail({ ...base, status: 'unavailable' }, TARGET)!;
  expect(parseZs407DetailScan(scan, 'e', TARGET, gone)).toBeUndefined();
});

it('keeps a bounded, newest-first list across polls', () => {
  const first = extractZs407Details([peakSweep(0), guardSweep(1), peakSweep(2)]);
  expect(first.map((r) => r.key)).toEqual(['sw-2/w0-5-159', 'sw-0/w0-5-159']);
  expect(mergeZs407Details(first, first)).toBe(first);
  const many = extractZs407Details([3, 4, 5, 6, 7].map(peakSweep));
  const merged = mergeZs407Details(first, many);
  expect(merged).toHaveLength(6);
  expect(merged[0].key).toBe('sw-7/w0-5-159');
});

it('offers refinement only for the full grid with a site profile', () => {
  const form = {
    startHz: 100_000,
    stopHz: 6_000_000_000,
    stepHz: 599_990,
    rbwHz: 850_000,
    ultra: true,
    siteEnabled: true,
  };
  expect(zs407DetailEligible(form)).toBe(true);
  expect(zs407DetailEligible({ ...form, siteEnabled: false })).toBe(false);
  expect(zs407DetailEligible({ ...form, stepHz: 1_000_000 })).toBe(false);
});

let root: Root, host: HTMLDivElement;
beforeEach(() => {
  setLocale('en');
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(() => root.unmount());
  host.remove();
});
const find = (id: string) => host.querySelector(`[data-testid="${id}"]`);

it('shows the newest sweep, the event frequency and the fine scan', async () => {
  const api = new Api({
    request: async (path) => ({
      contract: 'openradioinspector-platform',
      contract_version: 1,
      data: path.includes('/sweeps?') ? [peakSweep(0), guardSweep(1)] : [],
    }),
  });
  const desk = {
    api,
    capabilities: {
      features: { explicit_serial_adapters: true, tinysa_zs407_receive: true },
    },
    sessions: [guardSession as Session],
    connected: true,
    busy: false,
    action: { state: 'Ready' },
  } as unknown as Desk;
  await act(() => root.render(<Zs407Receive desk={desk} />));
  await act(() => host.querySelector('button')!.click());
  expect(host.querySelector('output')?.textContent).toBe('sw-1');
  expect(find('zs407-guard-hud')?.textContent).toContain('@ 95,498,410 Hz');
  expect(find('zs407-detail-summary')?.textContent).toBe(
    'Peak on recheck · 95.55841 MHz · -53 dBm',
  );
  expect(find('zs407-detail')?.textContent).toContain('Narrow peak · visible width ≈ 120 kHz');
  expect(find('zs407-detail-sample')?.textContent).toBe('95,558,410 Hz · -53 dBm');
});

it('retains evidence and renders each status in Russian', async () => {
  setLocale('ru');
  const render = (sweeps: Sweep[]) => act(() => root.render(<Zs407DetailPanel sweeps={sweeps} />));
  await render([guardSweep(0, [guardEvent()])]);
  expect(find('zs407-detail')).toBeNull();
  await render([guardSweep(1, [guardEvent({ ...base, status: 'unavailable' })])]);
  expect(find('zs407-detail-summary')?.textContent).toBe('Повторный замер недоступен');
  expect(host.querySelector('svg')).toBeNull();
  await render([guardSweep(2, [guardEvent({ ...base, status: 'ambiguous' })])]);
  expect(find('zs407-detail')?.textContent).toContain('не прошла проверку');
  const scan = fineScan(3, 'w0-5-159');
  await render([
    guardSweep(3, [guardEvent({ ...base, status: 'not_seen' })], { detail_scan: scan }),
  ]);
  await render([guardSweep(40)]);
  expect(find('zs407-detail-summary')?.textContent).toBe('При повторной проверке пик не виден');
  expect(host.querySelectorAll('option')).toHaveLength(3);
  expect(host.querySelector('polyline')).not.toBeNull();
});
