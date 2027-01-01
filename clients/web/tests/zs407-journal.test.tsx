// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Api, ApiError } from '../src/api';
import { setLocale } from '../src/i18n';
import type { Session, Sweep } from '../src/types';
import type { Desk } from '../src/useDesk';
import { useZs407Watch, type Zs407Watch } from '../src/useZs407Watch';
import { zs407GuardSession, type Zs407GuardForm } from '../src/zs407';
import {
  acknowledgeZs407,
  applyZs407Changes,
  followZs407,
  parseZs407Priority,
  readZs407Journal,
  zs407Evidence,
  zs407Pending,
  zs407Presented,
  zs407PriorityPoint,
  zs407Scope,
} from '../src/zs407-guard';
import { zs407Notice } from '../src/Zs407Guard';
import { Zs407Receive } from '../src/Zs407Receive';
import { guardEvent } from './zs407-detail-fixture';
import {
  PRIORITY_HZ,
  PRIORITY_POINT,
  alarmEvent,
  fullSweep,
  historyPage,
  journalRow,
  priorityEvent,
  prioritySession,
} from './zs407-journal-fixture';

vi.mock('../src/charts', () => ({ Spectrum: () => null, Waterfall: () => null }));

const session = prioritySession as unknown as Session;
const scope = zs407Scope(session);
type Row = ReturnType<typeof journalRow>;

function fakeApi(rows: Row[], sweeps: Sweep[] = [], top = () => rows.at(-1)?.sequence ?? 0) {
  return new Api({
    request: async (path) => {
      let data: unknown = [];
      if (path.endsWith('/health')) data = { last_event_id: top() };
      else if (path.includes('/events/history')) data = historyPage(rows, path);
      else if (path.includes('/sweeps?')) data = sweeps;
      else if (path.includes('/sweeps/')) data = sweeps.find((s) => path.endsWith('/' + s.id));
      return { contract: 'openradioinspector-platform', contract_version: 1, data };
    },
  });
}

it('sends priority_hz only when set and valid', () => {
  const form: Zs407GuardForm = {
    name: 'g',
    analyzerPort: 'COM3',
    startHz: 100_000,
    stopHz: 6_000_000_000,
    stepHz: 599_990,
    rbwHz: 850_000,
    ultra: true,
    learn: 12,
    marginDb: 15,
    siteEnabled: true,
    siteName: 'Lab',
    reference: '7b74b788-3771-43fe-8cb4-a04aa4e02f81',
    reuse: false,
    rules: [],
  };
  const monitor = (f: Zs407GuardForm) =>
    (zs407GuardSession(f).streams[0].settings as Record<string, unknown>).zs407_monitor;
  expect(monitor(form)).not.toHaveProperty('priority_hz');
  expect(monitor({ ...form, priorityHz: PRIORITY_HZ })).toHaveProperty('priority_hz', PRIORITY_HZ);
  expect(() => monitor({ ...form, priorityHz: 50 })).toThrow();
  expect(() =>
    monitor({ ...form, startHz: 88e6, stopHz: 108e6, stepHz: 1e5, priorityHz: 99e6 }),
  ).toThrow();
  expect(zs407PriorityPoint(PRIORITY_HZ)).toBe(PRIORITY_POINT);
});

it('reads only this session newest first and pages backwards', async () => {
  const sweep = fullSweep(1);
  const rows = [
    journalRow(1, sweep, [alarmEvent()]),
    { ...journalRow(900, sweep, [alarmEvent()]), session_id: 'other' },
    journalRow(950, sweep, [alarmEvent(), priorityEvent(), { kind: 'bogus' }]),
    journalRow(951, sweep, [guardEvent()], 'zs407.guard'),
  ];
  const api = fakeApi(rows);
  const page = await readZs407Journal(api, scope, 1000);
  expect(page.changes.map((c) => c.journal)).toEqual(['guard', 'smart', 'smart']);
  expect(page.changes[1]).toMatchObject({ priorityScan: true, window: 3, sweepWindow: 1 });
  expect(page.skipped).toBe(1);
  expect(page.older).toBeGreaterThan(0);
  const rest = await readZs407Journal(api, scope, page.older, undefined, 100);
  expect(rest).toMatchObject({ older: 0, changes: [{ kind: 'rule' }] });
  expect((await followZs407(api, scope, 0, 1000)).gap).toBe(true);
});

it('shrinks oversized history requests', async () => {
  const limits: number[] = [];
  const api = {
    get: async (path: string) => {
      const limit = Number(new URL(path, 'http://x').searchParams.get('limit'));
      limits.push(limit);
      if (limit > 8) throw new ApiError('response_budget', 'big');
      return [];
    },
  } as unknown as Api;
  await readZs407Journal(api, scope, 32);
  expect(limits).toEqual([32, 16, 8]);
});

it('pins escalations and acknowledges only what was seen', async () => {
  const rows = [
    journalRow(1, fullSweep(1), [guardEvent()]),
    journalRow(2, fullSweep(2), [alarmEvent()]),
    journalRow(3, fullSweep(3), [alarmEvent({ kind: 'resolved', priority: 'info', sound: false })]),
  ];
  const { changes } = await followZs407(fakeApi(rows), scope, 0, 3);
  const first = applyZs407Changes([], changes.slice(0, 2));
  expect(first.cues).toHaveLength(1);
  const later = applyZs407Changes(first.episodes, changes.slice(2));
  expect(later.cues).toHaveLength(0);
  expect(zs407Presented(later.episodes[0]).kind).toBe('rule');
  expect(zs407Pending(acknowledgeZs407(later.episodes, first.episodes)[0])).toBe(true);
  const done = acknowledgeZs407(later.episodes, later.episodes);
  expect(zs407Pending(done[0])).toBe(false);
  expect(zs407Presented(done[0]).kind).toBe('resolved');
  expect(JSON.stringify(zs407Notice(changes[1]))).not.toContain('FM control');
});

it('links raw transitions by region when the peak moves', async () => {
  const other = 100_000 + 160 * 599_990;
  const region = { stop_hz: other };
  const rows = [
    journalRow(1, fullSweep(1), [{ ...guardEvent(), ...region }], 'zs407.guard'),
    journalRow(
      2,
      fullSweep(2),
      [{ ...guardEvent(), ...region, kind: 'ended', hz: other }],
      'zs407.guard',
    ),
    journalRow(3, fullSweep(3), [{ ...guardEvent(), ...region, kind: 'gone' }], 'zs407.guard'),
  ];
  const { changes } = await followZs407(fakeApi(rows), scope, 0, 3);
  const { episodes } = applyZs407Changes([], changes);
  expect(episodes.map((e) => e.latest.kind).sort()).toEqual(['ended', 'gone']);
});

it('verifies priority checks and evidence', async () => {
  const sweep = fullSweep(1);
  expect(parseZs407Priority(sweep, PRIORITY_HZ)).toMatchObject({
    hz: PRIORITY_POINT,
    exceeded: true,
  });
  expect(parseZs407Priority(sweep, 100_000_000)).toBeUndefined();
  expect(parseZs407Priority(fullSweep(1, [], false))).toBeUndefined();
  const { changes } = await followZs407(
    fakeApi([journalRow(1, sweep, [alarmEvent(), priorityEvent()])]),
    scope,
    0,
    1,
  );
  expect(zs407Evidence(sweep, scope, changes[0])).toMatchObject({
    window: 1,
    eventThreshold: -85,
  });
  expect(zs407Evidence(sweep, scope, changes[1]).window).toBe(3);
  expect(() => zs407Evidence(fullSweep(2), scope, changes[0])).toThrow();
  expect(() => zs407Evidence(sweep, scope, { ...changes[0], levelDbm: -10 })).toThrow();
});

let root: Root, host: HTMLDivElement;
beforeEach(() => {
  setLocale('en');
  localStorage.clear();
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
const all = (id: string) => [...host.querySelectorAll(`[data-testid="${id}"]`)];
const button = (text: string, from: Element = host) =>
  [...from.querySelectorAll('button')].find((b) => b.textContent === text)!;
const settle = () => act(() => new Promise((r) => setTimeout(r, 10)));

it('shows alerts, priority check and journal evidence', async () => {
  const sweep = fullSweep(1, [alarmEvent()]);
  const api = fakeApi(
    [journalRow(1, sweep, [guardEvent()], 'zs407.guard'), journalRow(2, sweep, [alarmEvent()])],
    [sweep],
  );
  const desk = {
    api,
    capabilities: { features: { explicit_serial_adapters: true, tinysa_zs407_receive: true } },
    sessions: [session],
    connected: true,
    busy: false,
    action: { state: 'Ready' },
  } as unknown as Desk;
  await act(() => root.render(<Zs407Receive desk={desk} />));
  await settle();
  const opener = host.querySelector('button')!;
  expect(opener.textContent).toContain('unreviewed: 1');
  await act(() => opener.click());
  await settle();
  expect(all('zs407-priority-summary')[0].textContent).toContain('Above threshold');
  await act(() => button('Acknowledge').click());
  expect(all('zs407-alert')[0].textContent).toContain('Acknowledged');
  expect(opener.textContent).not.toContain('unreviewed');
  const journal = all('zs407-journal')[0];
  await act(() => button('Open sweep', journal).click());
  await settle();
  expect(journal.textContent).toContain('95,498,410 Hz · -60 dBm');
  const select = journal.querySelector('select')!;
  await act(() => {
    select.value = 'guard';
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
  expect(all('zs407-entry')[0].textContent).toContain('New signal');
});

it('notifies about new alerts only', async () => {
  vi.useFakeTimers();
  const shown: string[] = [];
  class FakeNotification {
    static permission = 'granted';
    static requestPermission = async () => 'granted';
    constructor(title: string, o: { body: string }) {
      shown.push(`${title} ${o.body}`);
    }
  }
  vi.stubGlobal('Notification', FakeNotification);
  vi.spyOn(document, 'hasFocus').mockReturnValue(false);
  const rows = [journalRow(1, fullSweep(1), [alarmEvent()])];
  const api = fakeApi(rows);
  let watch!: Zs407Watch;
  function Probe({ on = true }: { on?: boolean }) {
    watch = useZs407Watch(api, on ? session : undefined, undefined, zs407Notice);
    return null;
  }
  await act(() => root.render(<Probe />));
  await act(() => watch.setNotify(true));
  expect(watch.episodes).toHaveLength(1);
  expect(shown).toEqual([]);
  rows.push(journalRow(2, fullSweep(2), [priorityEvent()]));
  await act(() => vi.advanceTimersByTimeAsync(2100));
  expect(watch.episodes).toHaveLength(2);
  expect(shown).toHaveLength(1);
  expect(shown[0]).toContain('ZS407 guard Review');
  // An event archived just before the stop is still delivered.
  rows.push(journalRow(3, fullSweep(3), [alarmEvent({ id: 'last' })]));
  await act(() => root.render(<Probe on={false} />));
  await act(() => vi.advanceTimersByTimeAsync(10));
  expect(watch.live).toBe(false);
  expect(watch.episodes).toHaveLength(3);
  expect(shown).toHaveLength(2);
  expect(vi.getTimerCount()).toBe(0);
});
