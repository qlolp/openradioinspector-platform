import { expect, it } from 'vitest';
import { decimate } from '../src/pipeline';
import { detectSignalChanges, nearestSample } from '../src/signal-changes';
import type { Comparison, DisplaySweep } from '../src/types';

function makeSweep(
  id: string,
  levels: number[],
  unit = 'dBm',
  startHz = 100_000_000,
): DisplaySweep {
  return decimate({
    id,
    session_id: 's',
    stream_id: 'a',
    interval: { started_at: '2026-12-19T00:00:00Z', ended_at: '2026-12-19T00:00:01Z' },
    frequencies_hz: levels.map((_, i) => startHz + i * 10_000),
    levels,
    level_unit: unit,
    settings: {},
  });
}

it('detects new and missing signals against a compatible baseline comparison without mutating raw data', () => {
  const levels = [-95, -95, -95, -60, -95, -95, -95, -95, -95, -95];
  const sweep = makeSweep('cur', levels);
  const before = structuredClone(sweep);
  const comparison: Comparison = {
    compatible: true,
    baseline_id: 'b1',
    sweep_id: 'cur',
    items: levels.map((cur, i) => {
      const freq = 100_000_000 + i * 10_000;
      const p50 = i === 7 ? -65 : -95;
      const p95 = i === 7 ? -62 : -92;
      return {
        frequency_hz: freq,
        current_dbm: cur,
        baseline_p50_dbm: p50,
        baseline_p95_dbm: p95,
        delta_db: cur - p50,
      };
    }),
  };

  const result = detectSignalChanges(sweep, { comparison, threshold: 6 });
  expect(result.source).toBe('comparison');
  expect(result.newCount).toBe(1);
  expect(result.missingCount).toBe(1);
  expect(result.changes.map((c) => [c.kind, c.frequency_hz])).toEqual([
    ['new', 100_030_000],
    ['missing', 100_070_000],
  ]);
  expect(sweep).toEqual(before);
});

it('detects new and missing signals from rolling display history when no baseline is armed', () => {
  const historyRows = Array.from({ length: 6 }, (_, idx) =>
    makeSweep(`h-${idx}`, [-95, -95, -95, -95, -95, -65, -95, -95, -95, -95]),
  );
  // Signal at index 2 appeared; signal at index 5 disappeared.
  const current = makeSweep('cur', [-95, -95, -62, -95, -95, -95, -95, -95, -95, -95]);
  const result = detectSignalChanges(current, { historyRows, threshold: 6 });

  expect(result.source).toBe('history');
  expect(result.newCount).toBe(1);
  expect(result.missingCount).toBe(1);
  expect(result.changes.find((c) => c.kind === 'new')?.frequency_hz).toBe(100_020_000);
  expect(result.changes.find((c) => c.kind === 'missing')?.frequency_hz).toBe(100_050_000);
});

it('respects inverted s_meter_count orientation where lower counts mean stronger signals', () => {
  const historyRows = Array.from({ length: 6 }, (_, idx) =>
    makeSweep(`s-${idx}`, [90, 90, 90, 40, 90, 90], 's_meter_count'),
  );
  // Index 1 drops to 30 (new strong signal); index 3 rises to 90 (missing signal).
  const current = makeSweep('s-cur', [90, 30, 90, 90, 90, 90], 's_meter_count');
  const result = detectSignalChanges(current, { historyRows, threshold: 15 });

  expect(result.source).toBe('history');
  expect(result.unit).toBe('s_meter_count');
  expect(result.changes.find((c) => c.kind === 'new')?.frequency_hz).toBe(100_010_000);
  expect(result.changes.find((c) => c.kind === 'missing')?.frequency_hz).toBe(100_030_000);
});

it('clusters adjacent changed bins into a single strongest marker', () => {
  const base = Array.from({ length: 120 }, () => -95);
  const historyRows = Array.from({ length: 6 }, (_, idx) => makeSweep(`c-${idx}`, base));
  const curLevels = base.slice();
  // Adjacent peak cluster around bin 40
  curLevels[40] = -70;
  curLevels[41] = -55;
  curLevels[42] = -72;
  const current = makeSweep('c-cur', curLevels);

  const result = detectSignalChanges(current, { historyRows, threshold: 6 });
  expect(result.newCount).toBe(1);
  expect(result.changes[0].index).toBe(41);
  expect(result.changes[0].level).toBe(-55);
});

it('returns empty changes when fewer than 3 compatible history rows exist', () => {
  const historyRows = [makeSweep('h-0', [-95, -95, -95]), makeSweep('h-1', [-95, -95, -95])];
  const current = makeSweep('cur', [-95, -50, -95]);
  const result = detectSignalChanges(current, { historyRows });
  expect(result.source).toBe('none');
  expect(result.changes).toEqual([]);
});

it('finds nearest sample accurately via binary search even at high integer Hz', () => {
  const baseHz = 9_007_199_254_700_000;
  const sweep = makeSweep('high', [-100, -70, -90, -60], 'dBm', baseHz);
  expect(nearestSample(sweep, baseHz + 9_000)).toEqual({
    index: 1,
    frequency_hz: baseHz + 10_000,
    level: -70,
    unit: 'dBm',
  });
  expect(nearestSample(sweep, baseHz - 5_000)?.index).toBe(0);
  expect(nearestSample(sweep, baseHz + 999_999)?.index).toBe(3);
  expect(nearestSample(undefined, baseHz)).toBeUndefined();
});
