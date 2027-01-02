// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import { Investigations } from '../src/Investigations';
import {
  POLICIES,
  candidateBody,
  defaultSession,
  orderInvestigations,
  parseHz,
  policyPatch,
  type Candidate,
  type Investigation,
} from '../src/investigation-queue';
import type { Session, Stream } from '../src/types';

const at = '2026-11-11T00:00:00.000Z';
const stream = (id: string, role: string, level_unit: string): Stream => ({
  id,
  device: id,
  role,
  level_unit,
  port: '',
  settings: {},
});
const session: Session = {
  id: 's',
  name: 'Bench',
  state: 'running',
  streams: [stream('sa', 'spectrum_analyzer', 'dBm'), stream('rx', 'receiver', 's_meter_count')],
};
const candidate = (id: string, extra: Partial<Candidate> = {}): Candidate => ({
  id,
  source_stream_id: 'rx',
  interval: { started_at: at, ended_at: at },
  center_frequency_hz: 100_000_000,
  peak_level: 120,
  level_unit: 's_meter_count',
  state: 'new',
  ...extra,
});
const job = (id: string, extra: Partial<Investigation> = {}): Investigation => ({
  id,
  candidate_id: 'c' + id,
  target_stream_id: 'rx',
  target_frequency_hz: 100_000_000,
  state: 'queued',
  priority: 1,
  created_at: at,
  ...extra,
});
const features = {
  manual_investigation_handoff: true,
  semi_automatic_handoff: true,
  automatic_handoff: true,
};

it('validates input and keeps the original unit', () => {
  expect(parseHz('100.5')).toBeUndefined();
  expect(parseHz('1e6')).toBeUndefined();
  const body = candidateBody(
    session.streams[1],
    { frequency: '100', bandwidth: '', level: '12,5' },
    new Date(at),
  );
  expect(body).toMatchObject({
    center_frequency_hz: 100,
    bandwidth_hz: null,
    peak_level: 12.5,
    level_unit: 's_meter_count',
    interval: { started_at: at, ended_at: at },
  });
  expect(
    policyPatch(POLICIES[1], {
      receiver_stream_id: '',
      minimum_priority: '3',
      max_consecutive_failures: '0',
    }),
  ).toEqual({
    patch: { receiver_stream_id: null, minimum_priority: 3 },
    invalid: ['max_consecutive_failures'],
  });
});

it('orders investigations and prefers an unguarded running session', () => {
  const ordered = orderInvestigations([
    job('a', { state: 'completed', ended_at: at }),
    job('b', { state: 'failed', ended_at: '2026-11-12T00:00:00Z' }),
    job('c'),
    job('d', { state: 'listening' }),
  ]);
  expect(ordered.map((item) => item.id)).toEqual(['d', 'c', 'b', 'a']);
  const other = { ...session, id: 'g' };
  expect(defaultSession([session, other], 'g')?.id).toBe('s');
  expect(defaultSession([other], 'g')?.id).toBe('g');
});

function core(candidates: Candidate[], jobs: Investigation[] = [], state = 'running') {
  const posts: [string, unknown][] = [];
  const reads: string[] = [];
  const policy = { enabled: false, minimum_priority: 0, receiver_stream_id: null };
  const options = { failTune: false, offline: false };
  const current = { ...session, state };
  const answer = (path: string, body?: Record<string, unknown>) => {
    if (options.offline) throw Error('offline');
    if (path === '/sessions') return [current];
    const route = path.replace('/sessions/s', '');
    if (route === '') return current;
    if (route.startsWith('/candidates?')) {
      const query = new URLSearchParams(route.split('?')[1]);
      const offset = Number(query.get('offset'));
      return candidates
        .filter((c) => !query.get('state') || c.state === query.get('state'))
        .slice(offset, offset + Number(query.get('limit')));
    }
    if (route === '/investigations') return structuredClone(jobs);
    if (route === '/investigations/next') return jobs[0] ?? null;
    if (route === '/automatic-handoff') {
      Object.assign(policy, body);
      return { policy: { ...policy }, runtime: { last_result: 'idle', last_error: null } };
    }
    if (route.endsWith('/complete')) throw Error('no observations');
    if (route.endsWith('/start'))
      return Object.assign(
        jobs[0],
        options.failTune ? { state: 'failed', error: 'tune refused' } : { state: 'listening' },
      );
    return {};
  };
  const request = async (url: string, body?: unknown) => {
    const path = url.replace('/api/v1', '');
    if (body === undefined) reads.push(path);
    else posts.push([path.replace('/sessions/s', ''), body]);
    const data = answer(path, body as Record<string, unknown> | undefined);
    return { contract: 'openradioinspector-platform', contract_version: 1, data };
  };
  return { api: new Api({ request }), posts, reads, options };
}

let host: HTMLElement;
let unmount: () => void;
const settle = () => act(async () => void (await new Promise((r) => setTimeout(r, 10))));
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  setLocale('en');
});
afterEach(async () => {
  await act(async () => unmount?.());
  document.body.replaceChildren();
  setLocale('ru');
});
async function mount(api: Api, flags: Record<string, unknown> = features) {
  host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  unmount = () => root.unmount();
  await act(async () => root.render(<Investigations api={api} features={flags} />));
}
const button = (text: string) =>
  [...host.querySelectorAll('button')].find((b) => b.textContent === text);
async function click(text: string) {
  expect(button(text), text).toBeDefined();
  await act(async () => button(text)!.click());
  await settle();
}
async function type(name: string, value: string) {
  const field = [...host.querySelectorAll('label')]
    .find((l) => l.textContent!.startsWith(name))!
    .querySelector('input')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  });
}
const alert = () => host.querySelector('[role=alert]')?.textContent;

it('loads on demand, queues and confirms the suggested investigation', async () => {
  const { api, posts, reads } = core([candidate('c1')]);
  await mount(api);
  expect(reads).toEqual([]);
  await click('Open queue');
  expect(host.textContent).toContain('120 s_meter_count');
  await click('Suggest next');
  expect(host.textContent).toContain('The queue is empty.');
  await click('Queue');
  await type('Priority', '-1');
  await click('Queue');
  expect(alert()).toContain('whole priority');
  await type('Priority', '4');
  await type('Mode', 'FM');
  await click('Queue');
  await click('Dismiss');
  expect(posts).toHaveLength(1);
  await click('Confirm dismissal');
  expect(posts).toEqual([
    [
      '/candidates/c1/investigations',
      { target_stream_id: 'rx', target_frequency_hz: 100_000_000, priority: 4, mode: 'FM' },
    ],
    ['/candidates/c1/dismiss', {}],
  ]);
});

it('runs lifecycle actions and reports core errors', async () => {
  const { api, posts } = core([candidate('c1', { state: 'queued' })], [job('1'), job('2')]);
  await mount(api);
  await click('Open queue');
  expect(button('Queue')).toBeUndefined();
  await click('Suggest next');
  expect(posts).toEqual([]);
  await click('Confirm and tune');
  expect(posts[0]).toEqual([
    '/investigations/start-next',
    { investigation_id: '1', confirm: true },
  ]);
  await click('Start');
  expect(button('Start')!.disabled).toBe(true);
  await click('Complete');
  expect(alert()).toBe('no observations');
  await click('Mark failed');
  await type('Failure reason', ' lost ');
  await act(async () => host.querySelector<HTMLButtonElement>('button[type=submit]')!.click());
  await settle();
  expect(posts.at(-1)).toEqual(['/investigations/1/fail', { error: 'lost' }]);
});

it('reports a failed tune returned by a successful request', async () => {
  const { api, options } = core([], [job('1')]);
  options.failTune = true;
  await mount(api);
  await click('Open queue');
  await click('Start');
  expect(alert()).toBe('Investigation failed: tune refused');
});

it('confirms automatic handoff and sends only edited fields', async () => {
  const { api, posts } = core([]);
  await mount(api);
  await click('Open queue');
  expect(host.querySelectorAll('article')).toHaveLength(1);
  await type('Minimum priority', 'x');
  expect(button('Enable')!.disabled).toBe(true);
  await type('Minimum priority', '9');
  await click('Enable');
  expect(posts).toEqual([]);
  await click('Confirm enabling');
  await type('Minimum priority', '10');
  await click('Disable');
  await click('Apply settings');
  expect(posts.map(([, body]) => body)).toEqual([
    { minimum_priority: 9, enabled: true },
    { enabled: false },
    { minimum_priority: 10 },
  ]);
});

it('pages candidates and respects ended sessions and capabilities', async () => {
  const { api, reads } = core(
    Array.from({ length: 26 }, (_, i) => candidate('c' + i)),
    [job('x')],
    'stopped',
  );
  await mount(api, {});
  await click('Open queue');
  expect(host.textContent).toContain('The session has ended.');
  for (const hidden of ['Add candidate', 'Queue', 'Suggest next', 'Start'])
    expect(button(hidden)).toBeUndefined();
  await click('Later page');
  expect(reads.at(-2)).toContain('offset=25');
  expect(host.querySelectorAll('[data-candidate-id]')).toHaveLength(1);
});

it('shows a load error and recovers', async () => {
  const { api, options } = core([]);
  options.offline = true;
  await mount(api);
  await click('Open queue');
  expect(alert()).toContain('offline');
  options.offline = false;
  await click('Reload sessions');
  expect(host.textContent).toContain('No candidates.');
});
