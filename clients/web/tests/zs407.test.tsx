// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Api, receiveSession } from '../src/api';
import { setLocale } from '../src/i18n';
import { supportsPairedRechecks } from '../src/PairedRechecks';
import { isDutySession } from '../src/three-instrument';
import type { DisplaySweep, Session } from '../src/types';
import type { Desk } from '../src/useDesk';
import { Zs407Receive } from '../src/Zs407Receive';
import { isZs407Session, zs407Session } from '../src/zs407';

vi.mock('../src/charts', () => ({
  Spectrum: ({ sweep }: { sweep: DisplaySweep }) => (
    <output>
      {sweep.id} · {sweep.peak.level} {sweep.level_unit}
    </output>
  ),
}));
const form = {
  name: 'tinySA ULTRA+ ZS407',
  analyzerPort: 'COM5',
  startHz: 88000000,
  stopHz: 108000000,
  points: 201,
  rbwHz: 30000,
};
const request = zs407Session(form);
const session: Session = {
  ...request,
  id: 's/1',
  state: 'draft',
  streams: [{ ...request.streams[0], id: 'a/1' }],
};

it('builds an explicit physical receive-only window without plan or monitoring keys', () => {
  const extra = {
    ...form,
    simulator: true,
    checkEvents: true,
    receiverPort: 'COM8',
    tinyGrid: true,
    stepHz: 10000,
  };
  expect(zs407Session(extra)).toEqual({
    name: form.name,
    metadata: { receive_only: true, hardware_validation: 'not_run' },
    streams: [
      {
        device: form.name,
        role: 'spectrum_analyzer',
        level_unit: 'dBm',
        port: 'COM5',
        capabilities: ['sweep', 'waterfall'],
        settings: {
          adapter: 'tinysa-serial',
          receive_profile: 'tinysa-ultra-plus-zs407-receive-v1',
          start_hz: 88000000,
          stop_hz: 108000000,
          points: 201,
          rbw_hz: 30000,
          period_s: 0.05,
        },
      },
    ],
  });
  expect(
    receiveSession({ ...form, simulator: false, receiverPort: 'COM8' }).streams[0].settings
      .receive_profile,
  ).toBe('tinysa-ultra-zs405-receive-v1');
  for (const invalid of [
    { name: ' ' },
    { analyzerPort: 'sim://tinysa' },
    { analyzerPort: ' ' },
    { startHz: 99999 },
    { stopHz: 800000001 },
    { points: 291 },
    { points: 1 },
    { rbwHz: 5000 },
    { stopHz: form.startHz },
  ]) {
    expect(() => zs407Session({ ...form, ...invalid })).toThrow();
  }
});
it('keeps ZS407 out of duty and paired workflows even though both models use tinysa-serial', () => {
  const analyzer = session.streams[0];
  const receiver = {
    id: 'r',
    settings: { adapter: 'ardv1-serial' },
    role: 'receiver',
    level_unit: 's_meter_count',
  };
  const rf = {
    id: 'b',
    settings: { adapter: 'rf-explorer-3g-serial' },
    role: 'spectrum_analyzer',
    level_unit: 'dBm',
  };
  const triple = {
    ...session,
    metadata: { ...session.metadata, duty_plan: 'crosscheck' },
    streams: [analyzer, rf, receiver],
  } as Session;
  expect(isDutySession(triple)).toBe(false);
  expect(
    supportsPairedRechecks({
      capabilities: { features: { paired_event_rechecks: true } },
      sessions: [],
      project: {
        analyzer_stream_id: analyzer.id,
        receiver_stream_id: receiver.id,
        profile: { analyzer, receiver },
      },
    } as unknown as Desk),
  ).toBe(false);
  expect(isZs407Session(triple)).toBe(false);
  expect(isZs407Session(session)).toBe(true);
  for (const patch of [
    { adapter: 'tinysa-sim' },
    { receive_profile: undefined },
    { scan_plan: null },
    { monitoring_instrument_context: null },
  ]) {
    expect(
      isZs407Session({
        ...session,
        streams: [{ ...analyzer, settings: { ...analyzer.settings, ...patch } }],
      }),
    ).toBe(false);
  }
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

async function mount(flags = {}, draft = session, alive = false, sessions: Session[] = []) {
  const writes: { path: string; body: unknown }[] = [];
  const errors: string[] = [];
  const api = new Api({
    request: async (path, body) => {
      if (body) writes.push({ path, body });
      if (path.endsWith('/workers')) {
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: [
            {
              session_id: 's/1',
              stream_id: 'a/1',
              measurements: alive ? 4 : 0,
              state: alive ? 'running' : 'disconnected',
              alive,
            },
          ],
        };
      }
      if (path.includes('/sweep-summaries?')) {
        const query = new URLSearchParams(path.split('?')[1]);
        const next = query.get('after') === 'page+2';
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: {
            items: Array.from({ length: next ? 7 : 100 }, (_, i) => ({
              session_id: 's/1',
              stream_id: query.get('stream_id'),
              id: String(i + (next ? 100 : 0)),
            })),
            next_cursor: next ? null : 'page+2',
          },
        };
      }
      const data =
        path === '/api/v1/sessions'
          ? draft
          : path.endsWith('/stop')
            ? { session_id: 's/1', stream_id: 'a/1', alive }
            : path.endsWith('/serial-ports')
              ? { ports: ['COM5'] }
              : path.includes('/sweeps?')
                ? [
                    {
                      session_id: 's/1',
                      stream_id: 'a/1',
                      level_unit: 'dBm',
                      id: 'sw-1',
                      interval: {
                        started_at: '2026-12-10T12:00:00Z',
                        ended_at: '2026-12-10T12:00:01Z',
                      },
                      frequencies_hz: [88000000, 108000000],
                      levels: [-82, -85],
                      settings: {
                        adapter: 'tinysa-serial',
                        simulated: false,
                        receive_profile: sessions.length
                          ? request.streams[0].settings.receive_profile
                          : 'tinysa-ultra-zs405-receive-v1',
                      },
                    },
                  ]
                : [];
      return { contract: 'openradioinspector-platform', contract_version: 1, data };
    },
  });
  const desk = {
    api,
    capabilities: {
      features: {
        explicit_serial_adapters: true,
        tinysa_zs407_receive: true,
        graceful_device_stop: true,
        serial_port_candidates: true,
        ...flags,
      },
    },
    sessions,
    connected: true,
    busy: false,
    action: { state: 'Ready' },
    reloadSessions: vi.fn(async () => {}),
    run: async (_label: string, fn: () => Promise<void>) => {
      try {
        await fn();
      } catch (e) {
        errors.push((e as Error).message);
      }
    },
  } as unknown as Desk;
  await act(() => root.render(<Zs407Receive desk={desk} />));
  return { writes, errors };
}
async function openForm() {
  await act(() => host.querySelector('button')!.click());
  expect(host.querySelector('datalist option')?.getAttribute('value')).toBe('COM5');
  const submit = host.querySelector<HTMLButtonElement>('button[type=submit]')!;
  expect(submit.disabled).toBe(true);
  await act(() => {
    const input = host.querySelector('input[list]')!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, 'COM5');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  return submit;
}
async function stop() {
  const button = Array.from(host.querySelectorAll('button')).find(
    (b) => b.textContent === 'Stop ZS407 reception',
  )!;
  await act(() => button.click());
}
it('requires explicit support from the core and graceful stop before starting', async () => {
  for (const disabled of ['explicit_serial_adapters', 'tinysa_zs407_receive']) {
    await mount({ [disabled]: false });
    expect(host.querySelector('button')).toBeNull();
  }
  const { writes } = await mount({ graceful_device_stop: false });
  expect((await openForm()).disabled).toBe(true);
  expect(writes).toEqual([]);
});
it('starts only after explicit submission, rejects mismatched sweeps and stops the stream first', async () => {
  const { writes, errors } = await mount();
  const submit = await openForm();
  expect(writes).toEqual([]);
  expect(submit.disabled).toBe(false);
  await act(() => submit.click());
  expect(writes).toEqual([
    { path: '/api/v1/sessions', body: request },
    { path: '/api/v1/sessions/s%2F1/start', body: {} },
    { path: '/api/v1/sessions/s%2F1/streams/a%2F1/start', body: {} },
  ]);
  expect(host.querySelector('[role=alert]')?.textContent).toBe('Source evidence mismatch');
  await stop();
  expect(writes.slice(3)).toEqual([
    { path: '/api/v1/sessions/s%2F1/streams/a%2F1/stop', body: { mode: 'graceful' } },
    { path: '/api/v1/sessions/s%2F1/stop', body: {} },
  ]);
  expect(errors).toEqual([]);
});
it('counts all archived pages after restart even when worker measurements reset to zero', async () => {
  const { writes } = await mount({}, session, false, [{ ...session, state: 'stopped' }]);
  await act(() => host.querySelector('button')!.click());
  const select = host.querySelector('select')!;
  await act(() => {
    select.value = session.id;
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
  expect(host.textContent).toContain('Sweeps 107');
  expect(writes).toEqual([]);
});
it('reopens a live session in Russian and displays the matching archived sweep without writing to the core', async () => {
  setLocale('ru');
  const { writes } = await mount({}, session, true, [{ ...session, state: 'running' }]);
  for (let pass = 0; pass < 2; pass++) {
    const button = host.querySelector('button')!;
    expect(button.textContent).toBe('ZS407 · открытый сеанс');
    await act(() => button.click());
    expect(host.querySelector('form')).toBeNull();
    expect(host.textContent).toContain('Свипов 4');
    expect(host.querySelector('output')?.textContent).toBe('sw-1 · -82 dBm');
    const close = Array.from(host.querySelectorAll<HTMLButtonElement>('dialog button')).find(
      (b) => b.textContent === 'Закрыть',
    )!;
    await act(() => close.click());
    expect(host.querySelector('dialog')).toBeNull();
  }
  expect(writes).toEqual([]);
});
it('never starts a draft returned with a different source', async () => {
  const { writes, errors } = await mount(
    {},
    { ...session, streams: [{ ...session.streams[0], port: 'COM8' }] },
  );
  const submit = await openForm();
  await act(() => submit.click());
  expect(writes).toHaveLength(1);
  expect(errors).toEqual(['Source evidence mismatch']);
});
it('does not close the session if the stream is still alive', async () => {
  const { writes, errors } = await mount({}, session, true);
  const submit = await openForm();
  await act(() => submit.click());
  await stop();
  expect(writes).toHaveLength(4);
  expect(errors).toEqual(['Wait for the core to confirm that the stream has stopped.']);
});
