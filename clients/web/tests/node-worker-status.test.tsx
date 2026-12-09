// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import { NodeWorkerStatus } from '../src/NodeWorkerStatus';

it('reads node worker summary on demand and falls back to /api/v1/workers/counts on 413 overflow', async () => {
  setLocale('en');
  const request = vi.fn(async (path: string) => {
    if (path === '/api/v1/workers') {
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        error: {
          code: 'worker_summary_limit_exceeded',
          message:
            'Global worker summary exceeded 1000 sessions; use /api/v1/sessions/{id}/workers',
        },
      };
    }
    if (path === '/api/v1/workers/counts') {
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: {
          sessions: 1001,
          workers: 2,
          alive: 1,
          states: { running: 1, stopped: 1 },
        },
      };
    }
    throw new Error('Unexpected path: ' + path);
  });

  const element = document.createElement('div');
  const root = createRoot(element);
  try {
    await act(async () => root.render(<NodeWorkerStatus api={new Api({ request })} />));
    expect(request).not.toHaveBeenCalled();

    await act(async () => (element.querySelector('button') as HTMLButtonElement).click());
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[0]).toMatchObject({ 0: '/api/v1/workers', 1: undefined });
    expect(request.mock.calls[1]).toMatchObject({ 0: '/api/v1/workers/counts', 1: undefined });
    expect(element.textContent).toContain(
      'Showing bounded node aggregate (>1000 archived sessions)',
    );
    expect(element.textContent).toContain('1 / 2');
    expect(element.textContent).toContain('1001');
    expect(element.textContent).toContain('Running 1 · Stopped 1');

    await act(async () => setLocale('ru'));
    expect(element.textContent).toContain('Показан агрегат узла (в архиве более 1000 сеансов)');
    expect(element.textContent).toContain('Работает 1 · Остановлено 1');
  } finally {
    setLocale('ru');
    await act(async () => root.unmount());
  }
});

it('renders direct worker list within the 1000-session bound and fails closed on 503 overload', async () => {
  setLocale('en');
  let failQueue = false;
  const request = vi.fn(async (path: string) => {
    if (path !== '/api/v1/workers') throw new Error('Fallback must not run: ' + path);
    if (failQueue) {
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        error: { code: 'device_queue_full', message: 'Maximum live workers reached' },
      };
    }
    return {
      contract: 'openradioinspector-platform',
      contract_version: 1,
      data: [
        {
          session_id: 's-1',
          stream_id: 'st-1',
          device: 'tinySA Ultra',
          state: 'running',
          alive: true,
          adapter: 'tinysa-sim',
          measurements: 42,
          current: {},
        },
      ],
    };
  });

  const element = document.createElement('div');
  const root = createRoot(element);
  try {
    await act(async () => root.render(<NodeWorkerStatus api={new Api({ request })} />));
    await act(async () => (element.querySelector('button') as HTMLButtonElement).click());
    expect(request).toHaveBeenCalledTimes(1);
    expect(element.textContent).toContain('1 / 1');
    expect(element.textContent).toContain('Running 1');
    expect(element.textContent).not.toContain('Showing bounded node aggregate');

    failQueue = true;
    const buttons = element.querySelectorAll('button');
    await act(async () => (buttons[1] as HTMLButtonElement).click());
    expect(request).toHaveBeenCalledTimes(2);
    expect(element.textContent).toContain('Maximum live workers reached');
  } finally {
    setLocale('ru');
    await act(async () => root.unmount());
  }
});
