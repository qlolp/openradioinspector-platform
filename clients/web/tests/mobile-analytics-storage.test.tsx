// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { Waterfall } from '../src/charts';
import { setLocale } from '../src/i18n';
import { prepareSweep } from '../src/pipeline';
import { SessionAnalyticsPanel, StorageOptimizerCard } from '../src/SessionAnalyticsPanel';
import { computePinchRange, type FrequencyRange } from '../src/spectrum-view';
import type { Sweep } from '../src/types';

afterEach(() => {
  setLocale('ru');
});

function makeSweep(id: string): Sweep {
  return {
    id,
    session_id: 'sess-live-1',
    stream_id: 'tinysa:primary',
    interval: {
      started_at: '2026-12-19T12:00:00Z',
      ended_at: '2026-12-19T12:00:01Z',
    },
    frequencies_hz: [88_000_000, 93_000_000, 98_000_000, 103_000_000, 108_000_000],
    levels: [-96, -92, -61, -93, -95],
    level_unit: 'dBm',
    settings: { rbw_hz: 30_000 },
  };
}

function dispatchPointer(
  target: Element,
  type: 'pointerdown' | 'pointermove' | 'pointerup',
  init: { pointerId: number; clientX: number; clientY: number },
) {
  const evt = new PointerEvent(type, {
    bubbles: true,
    cancelable: true,
    button: 0,
    pointerId: init.pointerId,
    pointerType: 'touch',
    clientX: init.clientX,
    clientY: init.clientY,
  });
  target.dispatchEvent(evt);
}

describe('computePinchRange multi-touch zoom & midpoint pan', () => {
  const full: FrequencyRange = { low: 88_000_000, high: 108_000_000 };

  it('zooms in 2x around the finger midpoint when finger distance doubles', () => {
    const next = computePinchRange(full, full, 100, 200, 0.5, 0.5);
    expect(next.high - next.low).toBe(10_000_000);
    expect(next.low).toBe(93_000_000);
    expect(next.high).toBe(103_000_000);
  });

  it('preserves the anchor frequency under a moving two-finger midpoint', () => {
    const next = computePinchRange(full, full, 100, 200, 0.25, 0.5);
    expect(next.low).toBe(88_000_000);
    expect(next.high).toBe(98_000_000);
  });

  it('clamps zoom-out safely back to the full sweep band', () => {
    const zoomed: FrequencyRange = { low: 94_000_000, high: 102_000_000 };
    const next = computePinchRange(zoomed, full, 240, 40, 0.5, 0.5);
    expect(next).toEqual(full);
  });
});

describe('Waterfall multi-touch pinch gesture', () => {
  it('zooms via 2-finger pinch and suppresses accidental tap selection on finger lift', async () => {
    const prepared = prepareSweep(makeSweep('sw-1')).sweep!;
    const onViewChange = vi.fn();
    const onSelectCell = vi.fn();
    const element = document.createElement('div');
    document.body.appendChild(element);
    const root = createRoot(element);
    try {
      await act(async () => {
        root.render(
          <Waterfall
            rows={[prepared]}
            band={{ low: 88_000_000, high: 108_000_000 }}
            viewRange={{ low: 88_000_000, high: 108_000_000 }}
            onViewChange={onViewChange}
            onSelectCell={onSelectCell}
          />,
        );
      });
      const wf = element.querySelector('.waterfall') as HTMLDivElement;
      vi.spyOn(wf, 'getBoundingClientRect').mockReturnValue({
        x: 0,
        y: 0,
        left: 0,
        top: 0,
        right: 400,
        bottom: 200,
        width: 400,
        height: 200,
        toJSON: () => ({}),
      });

      await act(async () => {
        dispatchPointer(wf, 'pointerdown', { pointerId: 1, clientX: 150, clientY: 100 });
        dispatchPointer(wf, 'pointerdown', { pointerId: 2, clientX: 250, clientY: 100 });
        dispatchPointer(wf, 'pointermove', { pointerId: 2, clientX: 300, clientY: 100 });
        dispatchPointer(wf, 'pointermove', { pointerId: 1, clientX: 100, clientY: 100 });
      });

      expect(onViewChange).toHaveBeenCalled();
      const lastRange = onViewChange.mock.calls.at(-1)?.[0] as FrequencyRange;
      expect(lastRange.low).toBe(93_000_000);
      expect(lastRange.high).toBe(103_000_000);

      await act(async () => {
        dispatchPointer(wf, 'pointerup', { pointerId: 2, clientX: 300, clientY: 100 });
        dispatchPointer(wf, 'pointerup', { pointerId: 1, clientX: 100, clientY: 100 });
      });
      expect(onSelectCell).not.toHaveBeenCalled();
    } finally {
      await act(async () => root.unmount());
      element.remove();
    }
  });
});

describe('StorageOptimizerCard & SessionAnalyticsPanel', () => {
  it('loads storage telemetry and reclaims WAL bytes on optimize', async () => {
    setLocale('en');
    const request = vi.fn(async (path: string, body?: unknown) => {
      if (path === '/api/v1/archive/storage-telemetry') {
        expect(body).toBeUndefined();
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: {
            database_bytes: 1_048_576,
            wal_bytes: 4_194_304,
            total_disk_bytes: 5_242_880,
            max_database_bytes: null,
            sweeps_total: 420,
            events_total: 18,
            compaction_estimate: {
              sampled_sweeps: 64,
              unique_grids: 1,
              unique_settings: 1,
              raw_json_bytes: 820_000,
              compact_binary_bytes: 78_000,
              compression_ratio: 10.51,
            },
          },
        };
      }
      expect(path).toBe('/api/v1/archive/optimize');
      expect(body).toEqual({});
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: {
          database_bytes: 1_200_000,
          wal_bytes: 0,
          total_disk_bytes: 1_200_000,
          max_database_bytes: null,
          sweeps_total: 420,
          events_total: 18,
          wal_bytes_before: 4_194_304,
          wal_bytes_after: 0,
          reclaimed_wal_bytes: 4_194_304,
          compaction_estimate: {
            sampled_sweeps: 64,
            unique_grids: 1,
            unique_settings: 1,
            raw_json_bytes: 820_000,
            compact_binary_bytes: 78_000,
            compression_ratio: 10.51,
          },
        },
      };
    });

    const element = document.createElement('div');
    const root = createRoot(element);
    try {
      await act(async () => {
        root.render(<StorageOptimizerCard api={new Api({ request })} autoLoad />);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(element.textContent).toContain('10.51×');

      const btn = element.querySelector(
        '[data-testid="optimize-storage-btn"]',
      ) as HTMLButtonElement;
      await act(async () => {
        btn.click();
        await Promise.resolve();
        await Promise.resolve();
      });
      const notice = element.querySelector('[data-testid="optimize-storage-notice"]');
      expect(notice?.textContent).toContain('4 MB');
    } finally {
      await act(async () => root.unmount());
    }
  });

  it('computes session continuity journal and period observation conclusion', async () => {
    setLocale('en');
    const request = vi.fn(async (path: string) => {
      if (path === '/api/v1/sessions/sess-1/session-journal') {
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: {
            source: {
              session_id: 'sess-1',
              stream_id: 'tinysa:primary',
              sweeps: 120,
              events: 124,
              record_sha256: 'abc123record',
              journal_sha256: 'def456journal',
            },
            max_gap_seconds: null,
            journal: {
              conditions: {
                duration_seconds: 180,
                sweeps: 120,
                median_cycle_seconds: 1.48,
                break_threshold_seconds: 4.44,
                events: 124,
              },
              breaks: {
                count: 1,
                total_seconds: 8.2,
                share: 0.045,
                largest: [
                  {
                    from: '2026-12-19T12:01:00Z',
                    until: '2026-12-19T12:01:08Z',
                    seconds: 8.2,
                  },
                ],
              },
            },
          },
        };
      }
      if (path === '/api/v1/sessions/sess-1/relative-period') {
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: {
            source: {
              session_id: 'sess-1',
              stream_id: 'tinysa:primary',
              sweeps: 120,
              record_sha256: 'abc123record',
            },
            window_points: 21,
            margin_db: 6,
            relative: {
              method: 'archive_relative_threshold_period',
              registered: { exceeding_samples: 12, samples: 360 },
              conditions: { sweeps: 120, runs: 1 },
            },
          },
        };
      }
      if (path === '/api/v1/sessions/sess-1/mask-period') {
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: {
            source: {
              session_id: 'sess-1',
              stream_id: 'tinysa:primary',
              sweeps: 120,
              record_sha256: 'abc123record',
              mask_sha256: 'maskhash',
            },
            mask: { name: 'Lab' },
            period: {
              method: 'archive_spectral_mask_period',
              registered: { exceeding_samples: 4, samples: 360 },
              conditions: { sweeps: 120, runs: 1 },
            },
          },
        };
      }
      expect(path).toBe('/api/v1/sessions/sess-1/period-conclusion');
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: {
          source: {
            session_id: 'sess-1',
            stream_id: 'tinysa:primary',
            sweeps: 120,
            record_sha256: 'abc123record',
          },
          threshold_dbm: -85,
          durations_seconds: [1, 5, 30],
          conclusion: {
            conditions: {
              started_at: '2026-12-19T12:00:00Z',
              ended_at: '2026-12-19T12:03:00Z',
              duration_seconds: 180,
              sweeps: 120,
              runs: 2,
            },
            registered: {
              threshold_dbm: -85,
              exceeding_samples: 37,
              samples: 12_000,
              runs_with_exceedance: 1,
            },
            peak: {
              level: -54.2,
              frequency_hz: 101_900_000,
              sweep_id: 'sw-042',
              run: 0,
            },
            between_sweeps: {
              count: 119,
              total_seconds: 14.5,
            },
          },
        },
      };
    });

    const element = document.createElement('div');
    const root = createRoot(element);
    try {
      await act(async () => {
        root.render(
          <SessionAnalyticsPanel
            api={new Api({ request })}
            sessionId="sess-1"
            streamId="tinysa:primary"
          />,
        );
      });

      const journalBtn = element.querySelector(
        '[data-testid="compute-journal-btn"]',
      ) as HTMLButtonElement;
      await act(async () => journalBtn.click());
      expect(element.querySelector('[data-testid="journal-results"]')?.textContent).toContain(
        'def456journal',
      );

      const tabs = [...element.querySelectorAll('.analytics-tabs button')] as HTMLButtonElement[];
      const periodTab = tabs.find((b) => b.textContent?.includes('Period conclusion'))!;
      await act(async () => periodTab.click());

      const periodBtn = element.querySelector(
        '[data-testid="compute-period-btn"]',
      ) as HTMLButtonElement;
      await act(async () => periodBtn.click());
      expect(element.querySelector('[data-testid="period-results"]')?.textContent).toContain(
        '37 / 12000',
      );

      const relativeTab = tabs.find((b) => b.textContent?.includes('Relative threshold'))!;
      await act(async () => relativeTab.click());
      const relativeBtn = element.querySelector(
        '[data-testid="compute-relative-btn"]',
      ) as HTMLButtonElement;
      await act(async () => relativeBtn.click());
      expect(element.querySelector('[data-testid="relative-results"]')?.textContent).toContain(
        '12 / 360',
      );
      const downloads: Blob[] = [];
      const createObjectURL = vi.spyOn(URL, 'createObjectURL').mockImplementation((blob) => {
        downloads.push(blob as Blob);
        return 'blob:analytics';
      });
      const revokeObjectURL = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
      const relativeExport = [...element.querySelectorAll('button')].find(
        (button) => button.textContent === 'Export JSON',
      ) as HTMLButtonElement;
      await act(async () => relativeExport.click());
      const relativeArtifact = JSON.parse(await (downloads[0] as Blob).text());
      expect(relativeArtifact).toMatchObject({
        format: 'openradioinspector-relative-threshold',
        format_version: 1,
        data: { window_points: 21, margin_db: 6 },
      });

      const maskTab = tabs.find((b) => b.textContent?.includes('Spectral mask'))!;
      await act(async () => maskTab.click());
      const maskBtn = element.querySelector(
        '[data-testid="compute-mask-btn"]',
      ) as HTMLButtonElement;
      await act(async () => maskBtn.click());
      expect(element.querySelector('[data-testid="mask-results"]')?.textContent).toContain(
        '4 / 360',
      );
      const maskExport = [...element.querySelectorAll('button')].find(
        (button) => button.textContent === 'Export JSON',
      ) as HTMLButtonElement;
      await act(async () => maskExport.click());
      const maskArtifact = JSON.parse(await (downloads[1] as Blob).text());
      expect(maskArtifact).toMatchObject({
        format: 'openradioinspector-mask-period',
        format_version: 1,
        data: { mask: { name: 'Lab' } },
      });
      createObjectURL.mockRestore();
      revokeObjectURL.mockRestore();
    } finally {
      await act(async () => root.unmount());
    }
  });
});
