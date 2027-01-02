// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import {
  ArchiveBaselinePanel,
  BASELINE_ARTIFACT_FORMAT,
  BASELINE_MAX_ARTIFACT_BYTES,
  serializeBaselineArtifact,
  type ArchiveBaselineEnvelope,
} from '../src/ArchiveBaselinePanel';
import { setLocale } from '../src/i18n';
import {
  SessionArchiveExportCard,
  buildNdjsonExportHref,
  serializeArchiveSnapshotLossless,
} from '../src/SessionArchiveExportCard';
import {
  QUEUED_TASK_STATUS,
  TaskSchedulerPanel,
  type ScheduledTaskItem,
} from '../src/TaskSchedulerPanel';
import type { DisplaySweep, Session } from '../src/types';
import { responseValue } from '../src/wire';

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

afterEach(() => {
  setLocale('ru');
  vi.restoreAllMocks();
});

const SAMPLE_SESSIONS: Session[] = [
  {
    id: 'sess/1',
    name: 'Смена Кабинет',
    state: 'stopped',
    streams: [
      {
        id: 'spec:1',
        device: 'tinySA Ultra',
        role: 'spectrum_analyzer',
        port: 'sim://tinysa',
        level_unit: 'dBm',
        settings: { rbw_hz: 10_000 },
      },
      {
        id: 'rx:1',
        device: 'AR-DV1',
        role: 'receiver',
        port: 'sim://ardv1',
        level_unit: 's_meter_count',
        settings: { mode: 'FM' },
      },
    ],
  },
];

function makeBaselineEnvelope(): ArchiveBaselineEnvelope {
  const source = {
    session_id: 'sess/1',
    stream_id: 'spec:1',
    from: '2026-12-07T08:00:12.000000Z',
    until: null,
    baseline_from: null,
    baseline_until: '2026-12-07T08:00:12.000000Z',
    boundary: 30,
    sweeps: 18,
    baseline_sweeps: 12,
    record_sha256: 'a'.repeat(64),
    baseline_sha256: 'b'.repeat(64),
  };
  return {
    source,
    increase_db: 6,
    difference: {
      method: 'archive_baseline_difference',
      source,
      conditions: {
        session_id: 'sess/1',
        stream_id: 'spec:1',
        from: '2026-12-07T08:00:12.000000Z',
        until: null,
        started_at: '2026-12-07T08:00:12.000000Z',
        ended_at: '2026-12-07T08:00:29.500000Z',
        duration_seconds: 17.5,
        between_seconds: 0.5,
        sweeps: 18,
        boundary: 30,
        increase_db: 6,
        comparison: 'at_least',
        baseline: {
          from: null,
          until: '2026-12-07T08:00:12.000000Z',
          started_at: '2026-12-07T08:00:00.000000Z',
          ended_at: '2026-12-07T08:00:11.500000Z',
          duration_seconds: 11.5,
          sweeps: 12,
        },
      },
      runs: [
        {
          started_at: '2026-12-07T08:00:12.000000Z',
          ended_at: '2026-12-07T08:00:29.500000Z',
          duration_seconds: 17.5,
          first_sweep_id: 'sweep-012',
          last_sweep_id: 'sweep-029',
          min_hz: 100_000_000,
          max_hz: 100_200_000,
          points: 3,
          sweeps: 18,
          compared: true,
          baseline_sweeps: 12,
          settings_variants: 1,
          registered: {
            increase_db: 6,
            comparison: 'at_least',
            exceeding_samples: 6,
            samples: 54,
            bins_with_exceedance: 2,
          },
          baseline_levels: [-0, -91, -92],
          bins: [
            {
              offset: 0,
              frequency_hz: 100_000_000,
              baseline_dbm: -90,
              exceeding: 4,
              samples: 18,
              increase_db: 46,
              level_dbm: -44,
              sweep_id: 'sweep-015',
              first_at: '2026-12-07T08:00:14.000000Z',
              last_at: '2026-12-07T08:00:17.000000Z',
            },
            {
              offset: 1,
              frequency_hz: 100_100_000,
              baseline_dbm: -91,
              exceeding: 2,
              samples: 18,
              increase_db: 31,
              level_dbm: -60,
              sweep_id: 'sweep-020',
              first_at: '2026-12-07T08:00:20.000000Z',
              last_at: '2026-12-07T08:00:25.000000Z',
            },
          ],
        },
      ],
      registered: {
        increase_db: 6,
        comparison: 'at_least',
        exceeding_samples: 6,
        samples: 54,
        runs_compared: 1,
        runs_without_baseline: 0,
      },
      peak: {
        increase_db: 46,
        level_dbm: -44,
        baseline_dbm: -90,
        frequency_hz: 100_000_000,
        sweep_id: 'sweep-015',
        run: 1,
      },
      not_established: [
        {
          code: 'polluted',
          text: 'Эталон — медиана по свипам эталонного периода: сигнал в большинстве свипов входит в эталон.',
        },
        {
          code: 'stale',
          text: 'Эталон мог устареть к моменту наблюдения.',
        },
      ],
    },
  };
}

describe('ArchiveBaselinePanel & lossless baseline artifact serialization', () => {
  it('preserves -0.0 in serialized openradioinspector-baseline-difference v1 and enforces 2.1 MB limit', () => {
    const envelope = makeBaselineEnvelope();
    const jsonText = serializeBaselineArtifact(envelope);
    expect(jsonText.endsWith('\n')).toBe(true);
    expect(jsonText).toContain(`"format":"${BASELINE_ARTIFACT_FORMAT}"`);
    expect(jsonText).toContain('"format_version":1');
    expect(jsonText).toContain('"baseline_levels":[-0.0,-91,-92]');

    const huge = makeBaselineEnvelope();
    huge.difference.not_established.push({
      code: 'oversized',
      text: 'x'.repeat(BASELINE_MAX_ARTIFACT_BYTES + 64),
    });
    expect(() => serializeBaselineArtifact(huge)).toThrow('BASELINE_ARTIFACT_TOO_LARGE');
  });

  it('validates cutoff inputs, computes baseline difference, navigates to dossier/sweep, and exports JSON', async () => {
    setLocale('en');
    const envelope = makeBaselineEnvelope();
    const request = vi.fn(async (path: string, body?: unknown) => {
      expect(path).toBe('/api/v1/sessions/sess%2F1/archive-baseline');
      expect(body).toEqual({
        increase_db: 6,
        stream_id: 'spec:1',
        baseline_until: '2026-12-07T08:00:12.000000Z',
      });
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: envelope,
      };
    });

    const selectedSweep: DisplaySweep = {
      id: 'sweep-012',
      session_id: 'sess/1',
      stream_id: 'spec:1',
      interval: {
        started_at: '2026-12-07T08:00:12Z',
        ended_at: '2026-12-07T08:00:12.500Z',
      },
      frequencies_hz: [100_000_000, 100_100_000, 100_200_000],
      levels: [-90, -91, -92],
      source_indices: [0, 1, 2],
      level_unit: 'dBm',
      peak: { index: 0, frequency_hz: 100_000_000, level: -90 },
      display_only: true,
    };

    const onInspectFrequency = vi.fn();
    const onSelectSweepId = vi.fn();
    let exportedBlob: Blob | undefined;
    vi.spyOn(URL, 'createObjectURL').mockImplementation((obj: Blob | MediaSource) => {
      exportedBlob = obj as Blob;
      return 'blob:baseline-test';
    });
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});

    const element = document.createElement('div');
    document.body.appendChild(element);
    const root = createRoot(element);
    try {
      await act(async () => {
        root.render(
          <ArchiveBaselinePanel
            api={new Api({ request })}
            sessions={SAMPLE_SESSIONS}
            sessionId="sess/1"
            streamId="spec:1"
            selectedSweep={selectedSweep}
            supported
            onInspectFrequency={onInspectFrequency}
            onSelectSweepId={onSelectSweepId}
          />,
        );
      });

      // Submitting without cutoff shows client validation error without calling API
      const form = element.querySelector('form')!;
      await act(async () => {
        form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      });
      expect(request).not.toHaveBeenCalled();
      expect(element.querySelector('[role="alert"]')?.textContent).toContain('baseline_until');

      // Click "Set baseline end from selected sweep" and submit
      const buttons = Array.from(element.querySelectorAll('button'));
      const cutoffBtn = buttons.find((b) => b.textContent?.includes('selected sweep'))!;
      await act(async () => cutoffBtn.click());
      await act(async () => {
        form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      });

      expect(request).toHaveBeenCalledTimes(1);
      const rows = element.querySelectorAll('[data-testid="archive-baseline-bin-row"]');
      expect(rows.length).toBe(2);
      expect(rows[0].textContent).toContain('100,000,000 Hz');
      expect(rows[0].textContent).toContain('+46 dB');

      const rowButtons = Array.from(rows[0].querySelectorAll('button'));
      await act(async () => rowButtons[0].click());
      expect(onInspectFrequency).toHaveBeenCalledWith(100_000_000);
      await act(async () => rowButtons[1].click());
      expect(onSelectSweepId).toHaveBeenCalledWith('sweep-015');

      const exportBtn = element.querySelector(
        '[data-testid="archive-baseline-export-btn"]',
      ) as HTMLButtonElement;
      await act(async () => exportBtn.click());
      expect(exportedBlob).toBeDefined();
      const exportedText = await exportedBlob!.text();
      expect(exportedText).toContain(`"format":"${BASELINE_ARTIFACT_FORMAT}"`);
      expect(exportedText).toContain('"baseline_levels":[-0.0,-91,-92]');
    } finally {
      await act(async () => root.unmount());
      element.remove();
    }
  });
});

describe('SessionArchiveExportCard & wire /archive/export lossless codec', () => {
  it('decodes and re-encodes raw dBm (-0.0, >2^53 settings) and s_meter_count observations losslessly', async () => {
    const rawHttpEnvelope =
      '{"contract":"openradioinspector-platform","contract_version":1,"data":{' +
      '"format":"openradioinspector-archive","format_version":1,' +
      '"sweeps":[{"id":"sw-1","session_id":"sess/1","stream_id":"spec:1",' +
      '"interval":{"started_at":"2026-12-07T08:00:00.000000Z","ended_at":"2026-12-07T08:00:00.500000Z"},' +
      '"frequencies_hz":[100000000,100100000],"levels":[-0.0,-82.5],"level_unit":"dBm",' +
      '"settings":{"adapter":"tinysa-sim","hardware_serial_u64":9007199254740993}}],' +
      '"observations":[{"id":"obs-1","session_id":"sess/1","stream_id":"rx:1",' +
      '"interval":{"started_at":"2026-12-07T08:00:01.000000Z","ended_at":"2026-12-07T08:00:01.100000Z"},' +
      '"frequency_hz":100000000,"mode":"FM","level_unit":"s_meter_count","level":42,"squelch_open":true}]}}';

    const decoded = responseValue('/api/v1/sessions/sess%2F1/archive/export', rawHttpEnvelope) as {
      contract: string;
      contract_version: number;
      data: Parameters<typeof serializeArchiveSnapshotLossless>[0];
    };
    const serialized = serializeArchiveSnapshotLossless(decoded.data);
    expect(serialized).toContain('"-0.0"'.slice(1, -1)); // exact -0.0 token
    expect(serialized).toContain('9007199254740993');
    expect(serialized).toContain('"level_unit":"s_meter_count"');
    expect(serialized).toContain('"level":42.0');

    expect(buildNdjsonExportHref('sess/1', 'spec:1')).toBe(
      '/api/v1/sessions/sess%2F1/archive/export.ndjson?stream_id=spec%3A1',
    );

    const request = vi.fn(async (path: string) => {
      expect(path).toBe('/api/v1/sessions/sess%2F1/archive/export?stream_id=spec%3A1');
      return decoded;
    });
    let downloadedBlob: Blob | undefined;
    vi.spyOn(URL, 'createObjectURL').mockImplementation((obj: Blob | MediaSource) => {
      downloadedBlob = obj as Blob;
      return 'blob:snapshot-test';
    });
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});

    const element = document.createElement('div');
    document.body.appendChild(element);
    const root = createRoot(element);
    try {
      // Browser mode shows both JSON button and streaming NDJSON link
      await act(async () => {
        root.render(
          <SessionArchiveExportCard
            api={new Api({ request })}
            sessions={SAMPLE_SESSIONS}
            native={false}
            ndjsonSupported
            defaultSessionId="sess/1"
            defaultStreamId="spec:1"
          />,
        );
      });
      const ndjsonLink = element.querySelector(
        '[data-testid="archive-export-ndjson-link"]',
      ) as HTMLAnchorElement;
      expect(ndjsonLink).not.toBeNull();
      expect(ndjsonLink.getAttribute('href')).toBe(
        '/api/v1/sessions/sess%2F1/archive/export.ndjson?stream_id=spec%3A1',
      );

      const jsonBtn = element.querySelector(
        '[data-testid="archive-export-json-btn"]',
      ) as HTMLButtonElement;
      await act(async () => jsonBtn.click());
      expect(downloadedBlob).toBeDefined();
      expect(await downloadedBlob!.text()).toContain('9007199254740993');
      expect(element.querySelector('[role="status"]')?.textContent).toContain('1');

      // Native Tauri mode hides direct NDJSON anchor while keeping JSON snapshot export active
      await act(async () => {
        root.render(
          <SessionArchiveExportCard
            api={new Api({ request })}
            sessions={SAMPLE_SESSIONS}
            native
            ndjsonSupported
            defaultSessionId="sess/1"
            defaultStreamId="spec:1"
          />,
        );
      });
      expect(element.querySelector('[data-testid="archive-export-ndjson-link"]')).toBeNull();
    } finally {
      await act(async () => root.unmount());
      element.remove();
    }
  });
});

describe('TaskSchedulerPanel ControlTask management', () => {
  it('shows software-only honesty badge, toggles scheduler, creates UTC tasks without status/outcome, and cancels only queued tasks', async () => {
    let enabled = false;
    let items: ScheduledTaskItem[] = [
      {
        name: 'cancel/me',
        status: QUEUED_TASK_STATUS,
        outcome: null as string | null,
        start_at: '2026-11-07T12:00:00Z',
        duration_s: 15,
        equipment: 'tinySA Ultra',
      },
      {
        name: 'active-run',
        status: 'Выполняется',
        outcome: null as string | null,
        start_at: '2026-11-07T12:05:00Z',
        duration_s: 30,
        equipment: 'AR-DV1',
      },
    ];

    const calls: { path: string; body?: unknown }[] = [];
    const request = vi.fn(async (path: string, body?: unknown) => {
      calls.push({ path, body });
      if (path === '/api/v1/task-scheduler' && body === undefined) {
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: {
            enabled,
            scheduler_alive: enabled,
            execution_available: false,
            restart_requires_opt_in: true,
            tasks: { total: items.length, completed: 0 },
          },
        };
      }
      if (path === '/api/v1/task-scheduler' && body !== undefined) {
        expect(body).toEqual({ enabled: true });
        enabled = true;
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: {
            enabled: true,
            scheduler_alive: true,
            execution_available: false,
            restart_requires_opt_in: true,
            tasks: { total: items.length, completed: 0 },
          },
        };
      }
      if (path === '/api/v1/task-scheduler/tasks' && body === undefined) {
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: { count: items.length, items },
        };
      }
      if (path === '/api/v1/task-scheduler/tasks' && body !== undefined) {
        const payload = body as Record<string, unknown>;
        expect(payload).not.toHaveProperty('status');
        expect(payload).not.toHaveProperty('outcome');
        expect(payload.start_at).toBe('2026-11-07T12:00:00.000000Z');
        const created = {
          name: String(payload.name),
          status: QUEUED_TASK_STATUS,
          outcome: null,
          start_at: '2026-11-07T12:00:00Z',
          duration_s: Number(payload.duration_s),
          equipment: payload.equipment ? String(payload.equipment) : undefined,
        };
        items = [...items, created];
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: created,
        };
      }
      if (path === '/api/v1/task-scheduler/tasks/cancel%2Fme/cancel') {
        items = items.map((item) =>
          item.name === 'cancel/me'
            ? {
                ...item,
                status: 'Снято с выполнения',
                outcome: 'принудительно завершено оператором',
              }
            : item,
        );
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: items[0],
        };
      }
      throw Error('Unexpected path: ' + path);
    });

    const element = document.createElement('div');
    document.body.appendChild(element);
    const root = createRoot(element);
    try {
      await act(async () => {
        root.render(
          <TaskSchedulerPanel
            api={new Api({ request })}
            features={{
              control_task_scheduler: true,
              control_task_scheduler_task_list: true,
              control_task_scheduler_task_create: true,
              control_task_scheduler_task_cancel: true,
            }}
          />,
        );
      });

      expect(element.textContent).toContain('Программная книга');
      // Only 1 cancel button (queued 'cancel/me'; running 'active-run' has none)
      const cancelButtons = element.querySelectorAll('[data-testid="task-cancel-btn"]');
      expect(cancelButtons.length).toBe(1);

      // Enable scheduler
      const toggleBtn = element.querySelector(
        '[data-testid="task-scheduler-toggle-btn"]',
      ) as HTMLButtonElement;
      await act(async () => toggleBtn.click());
      expect(enabled).toBe(true);

      // Cancel queued task with slash in name
      await act(async () => (cancelButtons[0] as HTMLButtonElement).click());
      expect(calls.some((c) => c.path === '/api/v1/task-scheduler/tasks/cancel%2Fme/cancel')).toBe(
        true,
      );
      expect(element.querySelectorAll('[data-testid="task-cancel-btn"]').length).toBe(0);

      // Create new task with timezone offset -> normalized to UTC
      const form = element.querySelector('[data-testid="task-create-form"]')!;
      const inputs = form.querySelectorAll('input');
      const setInput = (input: HTMLInputElement, value: string) => {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
        setter.call(input, value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
      };
      await act(async () => {
        setInput(inputs[0], 'shift-scan');
        setInput(inputs[1], '/var/lib/ori/scan.json');
        setInput(inputs[2], '2026-11-07T14:00:00+02:00');
        setInput(inputs[3], '45');
        setInput(inputs[4], 'tinySA Ultra');
      });
      await act(async () => {
        form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      });
      expect(element.querySelectorAll('[data-testid="task-book-row"]').length).toBe(3);
    } finally {
      await act(async () => root.unmount());
      element.remove();
    }
  });
});
