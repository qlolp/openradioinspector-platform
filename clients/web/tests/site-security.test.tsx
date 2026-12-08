// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { setLocale } from '../src/i18n';
import { ShiftJournal, WalkthroughTemplate } from '../src/SiteSecurity';
import { SignalHypotheses } from '../src/StationPanels';
import type { BandCoverage, MonitoringEvent } from '../src/types';
import type { Desk } from '../src/useDesk';

const sampleEvent: MonitoringEvent = {
  id: 'ev-harmonic',
  project_id: 'p-1',
  kind: 'broadband_change',
  state: 'open',
  first_seen: '2026-11-11T10:00:00.000000Z',
  last_seen: '2026-11-11T10:00:02.500000Z',
  center_frequency_hz: 200_000_000,
  start_frequency_hz: 199_990_000,
  end_frequency_hz: 200_010_000,
  peak_level: -60.25,
  source_count: 4,
  disposition: 'unreviewed',
  level_unit: 'dBm',
};

it('renders baseline comparison and advisory interference hypotheses in SignalHypotheses', async () => {
  setLocale('en');
  const request = vi.fn(async (path: string) => {
    if (path === '/api/v1/monitoring-projects/p-1/events/ev-harmonic/recognition') {
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: {
          id: 'ev-harmonic',
          baseline_comparison: {
            baseline_id: 'base-1',
            baseline_name: 'Quiet shift baseline',
            p50_dbm: -94.5,
            p95_dbm: -88.25,
            mad_db: 1.25,
            peak_excess_db: 28,
            duration_seconds: 2.5,
          },
          interference_hypotheses: [
            {
              kind: 'harmonic',
              label: '2nd harmonic of known signal',
              reason: 'Near 2×100000000 Hz ("Local beacon")',
              operator_verification_required: true,
            },
          ],
          recognition: {
            state: 'new',
            hypotheses: [],
            known_matches: [],
            band_matches: [
              {
                label: 'VHF band',
                start_hz: 174_000_000,
                end_hz: 230_000_000,
              },
            ],
          },
        },
      };
    }
    throw new Error('Unexpected path: ' + path);
  });

  const element = document.createElement('div');
  const root = createRoot(element);
  try {
    await act(async () =>
      root.render(
        <SignalHypotheses api={new Api({ request })} projectId="p-1" event={sampleEvent} />,
      ),
    );
    await act(async () => {});
    expect(element.textContent).toContain('Quiet shift baseline');
    expect(element.textContent).toContain('+28 dB');
    expect(element.textContent).toContain('2.5 s');
    expect(element.textContent).toContain('Interference hypotheses');
    expect(element.textContent).toContain('2nd harmonic of known signal');
    expect(element.textContent).toContain('Advisory hypothesis');

    await act(async () => setLocale('ru'));
    expect(element.textContent).toContain('Интерференционные гипотезы');
    expect(element.textContent).toContain('Сравнение с эталоном');
  } finally {
    setLocale('ru');
    await act(async () => root.unmount());
  }
});

it('renders coverage gaps in ShiftJournal and applies the 10 kHz walkthrough scan plan', async () => {
  setLocale('en');
  const coverage: BandCoverage[] = [
    {
      id: 'walk_uhf_433',
      name: 'UHF 433 walk',
      state: 'overdue',
      deadline_missed: true,
      age_seconds: 44,
      last_revisit_seconds: 44,
    },
  ];
  const command = vi.fn(async () => {});
  const desk = {
    busy: false,
    project: {
      id: 'p-1',
      name: 'Perimeter',
      site: 'North gate',
      state: 'draft',
      primary_source_kind: 'tinysa',
    },
    guard: { active: false },
    capabilities: {
      features: {
        monitoring_scan_plans: true,
        scan_plan_grid_10khz: true,
      },
    },
    command,
  } as unknown as Desk;

  const element = document.createElement('div');
  const root = createRoot(element);
  try {
    await act(async () =>
      root.render(
        <div>
          <ShiftJournal events={[sampleEvent]} coverage={coverage} project={desk.project} />
          <WalkthroughTemplate desk={desk} />
        </div>,
      ),
    );
    expect(element.textContent).toContain('Coverage gaps: UHF 433 walk');
    const applyButton = Array.from(element.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Apply 10 kHz walkthrough plan'),
    ) as HTMLButtonElement;
    expect(applyButton.disabled).toBe(false);
    await act(async () => applyButton.click());
    expect(command).toHaveBeenCalledTimes(1);
    expect(command).toHaveBeenCalledWith(
      'scan-plan',
      expect.objectContaining({
        name: 'Обход помещений · North gate',
        bands: expect.arrayContaining([
          expect.objectContaining({ id: 'walk_vhf', step_hz: 10_000, points: 801 }),
          expect.objectContaining({ id: 'walk_uhf_433', step_hz: 10_000, points: 1001 }),
          expect.objectContaining({ id: 'walk_srd_868', step_hz: 10_000, points: 701 }),
        ]),
      }),
      ['status', 'preflight'],
    );
  } finally {
    setLocale('ru');
    await act(async () => root.unmount());
  }
});
