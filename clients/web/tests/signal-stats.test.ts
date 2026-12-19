import { describe, expect, it } from 'vitest';
import { prepareSweep } from '../src/pipeline';
import {
  classifyDossierPattern,
  computeOccupancyTrack,
  estimateNoiseThreshold,
  type CandidateDossier,
} from '../src/signal-stats';
import type { DisplaySweep } from '../src/types';

function buildSweep(
  id: string,
  secOffset: number,
  levels: number[],
  unit: 'dBm' | 's_meter_count' = 'dBm',
): DisplaySweep {
  const freqs = levels.map((_, i) => 100_000_000 + i * 50_000);
  const startIso = new Date(Date.UTC(2026, 11, 19, 12, 0, secOffset)).toISOString();
  const endIso = new Date(Date.UTC(2026, 11, 19, 12, 0, secOffset + 1)).toISOString();
  const prepared = prepareSweep({
    id,
    session_id: 'sess-1',
    stream_id: 'str-1',
    level_unit: unit,
    frequencies_hz: freqs,
    levels,
    interval: { started_at: startIso, ended_at: endIso },
    settings: {},
  });
  if (!prepared.sweep) throw new Error('Failed to prepare synthetic sweep');
  return prepared.sweep;
}

describe('signal-stats occupancy & pattern analysis', () => {
  it('detects continuous carrier and periodic beacon with bandwidth and period', () => {
    const rows: DisplaySweep[] = [];
    for (let s = 0; s < 12; s++) {
      const levels = Array.from({ length: 41 }, () => -105);
      // Continuous 2-bin carrier at 100.500-100.550 MHz (indices 10, 11)
      levels[10] = -65;
      levels[11] = -68;
      // Periodic beacon every 3 sweeps (6 seconds) at 101.500 MHz (index 30)
      if (s % 3 === 0) {
        levels[30] = -72;
      }
      rows.push(buildSweep(`sw-${s}`, s * 2, levels));
    }
    const track = computeOccupancyTrack(rows, { low: 100_000_000, high: 102_000_000 }, 40);
    expect(track.sweeps).toBe(12);
    expect(track.bins.length).toBe(40);
    const continuous = track.findings.find((f) => f.frequency_hz === 100_500_000);
    expect(continuous).toBeDefined();
    expect(continuous?.occupancy_pct).toBe(100);
    expect(continuous?.pattern).toBe('continuous');
    expect(continuous?.bandwidth_hz).toBeGreaterThanOrEqual(100_000);

    const periodic = track.findings.find((f) => f.frequency_hz === 101_500_000);
    expect(periodic).toBeDefined();
    expect(periodic?.occupancy_pct).toBe(33);
    expect(periodic?.episodes).toBe(4);
    expect(periodic?.pattern).toBe('periodic');
    expect(periodic?.median_period_s).toBe(6);
  });

  it('supports inverted s_meter_count scale without converting raw units', () => {
    const rows: DisplaySweep[] = [];
    for (let s = 0; s < 6; s++) {
      const levels = Array.from({ length: 21 }, () => 180);
      // Lower count = stronger signal on AR-DV1
      levels[8] = 95;
      rows.push(buildSweep(`ar-${s}`, s * 2, levels, 's_meter_count'));
    }
    expect(estimateNoiseThreshold(rows[0])).toBe(170);
    const track = computeOccupancyTrack(rows, { low: 100_000_000, high: 101_000_000 }, 20);
    expect(track.unit).toBe('s_meter_count');
    expect(track.findings[0]?.frequency_hz).toBe(100_400_000);
    expect(track.findings[0]?.occupancy_pct).toBe(100);
    expect(track.findings[0]?.peak_level).toBe(95);
  });

  it('classifies archive CandidateDossier schedules accurately', () => {
    const base: CandidateDossier = {
      method: 'archive_candidate_dossier',
      source: {
        session_id: 's',
        stream_id: 'st',
        from: null,
        until: null,
        boundary: 10,
        sweeps: 10,
        frequency_hz: 103_300_000,
        record_sha256: 'abc',
      },
      conditions: {
        session_id: 's',
        stream_id: 'st',
        from: null,
        until: null,
        started_at: '2026-12-19T12:00:00Z',
        ended_at: '2026-12-19T12:01:00Z',
        duration_seconds: 60,
        sweeps: 20,
        covering_sweeps: 20,
        frequency_hz: 103_300_000,
        threshold_dbm: -90,
        median_cycle_seconds: 3,
        breaks: 0,
      },
      levels: {
        exceeding_sweeps: 5,
        min: -88,
        median: -80,
        max: -72,
        max_sweep_id: 'sw-5',
      },
      episodes: {
        count: 4,
        total_seconds: 15,
        single_sweep: 2,
        kept: 4,
        list: [],
        share: 0.25,
      },
      schedule: {
        intervals: 3,
        min_seconds: 14.8,
        median_seconds: 15.0,
        max_seconds: 15.2,
        irregular: 0,
        tolerance_percent: 10,
      },
      not_established: [],
    };
    expect(classifyDossierPattern(base)).toEqual({
      kind: 'periodic',
      periodSeconds: 15.0,
    });
    expect(
      classifyDossierPattern({
        ...base,
        episodes: { ...base.episodes, share: 0.95 },
      }).kind,
    ).toBe('continuous');
    expect(
      classifyDossierPattern({
        ...base,
        levels: null,
        episodes: { ...base.episodes, count: 0, share: 0 },
      }).kind,
    ).toBe('below_threshold');
  });
});
