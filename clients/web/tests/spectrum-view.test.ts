import { expect, it } from 'vitest';
import {
  canvasSignalVertices,
  clampRange,
  panRange,
  peakPosition,
  sourceRange,
  traceVertices,
  waterfallPixels,
  zoomRange,
} from '../src/spectrum-view';
import { decimate } from '../src/pipeline';

it('anchors local zoom, clamps panning and keeps a one-Hz minimum without changing sources', () => {
  const full = { low: 100, high: 200 };
  const zoomed = zoomRange(full, full, 0.5, 0.25);
  expect(zoomed).toEqual({ low: 112.5, high: 162.5 });
  expect(panRange(zoomed, full, -1000)).toEqual({ low: 100, high: 150 });
  expect(panRange(zoomed, full, 1000)).toEqual({ low: 150, high: 200 });
  expect(zoomRange(zoomed, full, 1e-20).high - zoomRange(zoomed, full, 1e-20).low).toBe(1);
  expect(clampRange({ low: NaN, high: Infinity }, full)).toEqual(full);
});

it('projects one-Hz detail at high integer Hz before converting to float32', () => {
  const low = 9_007_199_254_740_989;
  const frequencies = [low, low + 1, low + 2],
    levels = [-100, -60, -80];
  const view = { low: low + 1, high: low + 2 };
  const vertices = traceVertices(frequencies, levels, view, { low: -130, high: 10 });
  expect(Array.from(vertices).filter((_, i) => i % 2 === 0)).toEqual([-1, 1]);
  expect(frequencies).toEqual([low, low + 1, low + 2]);
});

it('clips a segment at frequency boundaries and preserves the first peak and raw bits', () => {
  const raw = {
    id: 'source',
    session_id: 's',
    stream_id: 'a',
    interval: { started_at: '2026-11-11T00:00:00Z', ended_at: '2026-11-11T00:00:01Z' },
    frequencies_hz: [100, 110, 120, 130],
    levels: [-0, -80, -10, -10],
    level_unit: 'dBm',
    settings: {},
  };
  const source = decimate(raw);
  const before = structuredClone(raw);
  const view = { low: 105, high: 115 };
  const vertices = traceVertices(source.frequencies_hz, source.levels, view, {
    low: -130,
    high: 10,
  });
  expect(Array.from(vertices).filter((_, i) => i % 2 === 0)).toEqual([-1, 0, 1]);
  expect(peakPosition(source, view, { low: -130, high: 10 })).toBeUndefined();
  expect(source.peak).toEqual({ index: 0, frequency_hz: 100, level: -0 });
  expect(raw).toEqual(before);
  expect(Object.is(raw.levels[0], -0)).toBe(true);
});

it('bounds display vertices while retaining first maximum ties and finite extreme projections', () => {
  const frequencies = Array.from({ length: 10000 }, (_, i) => i),
    levels = frequencies.map(() => -100);
  levels[37] = -5;
  levels[75] = -5;
  const vertices = traceVertices(
    frequencies,
    levels,
    { low: 0, high: 9999 },
    { low: -130, high: 10 },
    32,
  );
  expect(vertices.length).toBeLessThanOrEqual(64);
  expect(Array.from(vertices).filter((_, i) => i % 2 === 0)).toContain(
    Math.fround((37 / 9999) * 2 - 1),
  );
  const extremes = [-Number.MAX_VALUE, Number.MAX_VALUE];
  expect(
    Array.from(
      traceVertices([0, 10], extremes, { low: 4, high: 6 }, { low: -130, high: 10 }),
    ).every(Number.isFinite),
  ).toBe(true);
  expect(extremes).toEqual([-Number.MAX_VALUE, Number.MAX_VALUE]);
  expect(sourceRange({ frequencies_hz: [0] })).toEqual({ low: 0, high: 1 });
});

it('retains a narrow source peak when reducing a waterfall row and does not change raw samples', () => {
  const sweep = decimate({
    id: 'narrow-peak',
    session_id: 's',
    stream_id: 'a',
    interval: { started_at: '2026-11-11T00:00:00Z', ended_at: '2026-11-11T00:00:01Z' },
    frequencies_hz: [100, 101, 102, 103],
    levels: [-100, -20, -100, -100],
    level_unit: 'dBm',
    settings: {},
  });
  const before = structuredClone(sweep);
  expect(Array.from(waterfallPixels(sweep, 2)).slice(0, 4)).toEqual([255, 255, 50, 255]);
  expect(sweep).toEqual(before);
  expect(sweep.peak.index).toBe(1);
});

it('fills sub-bin waterfall texels inside a covered band without black gaps while keeping uncovered band regions dark', () => {
  const frequencies = Array.from({ length: 201 }, (_, i) => 88_000_000 + i * 100_000);
  const levels = frequencies.map((_, bin) => Math.max(-105, -32 - Math.abs(bin - 156) * 6));
  const sweep = decimate({
    id: 'band-covered-201',
    session_id: 's',
    stream_id: 'a',
    interval: { started_at: '2026-11-11T00:00:00Z', ended_at: '2026-11-11T00:00:01Z' },
    frequencies_hz: frequencies,
    levels,
    level_unit: 'dBm',
    settings: {},
  });
  const fullBand = { low: 88_000_000, high: 108_000_000 };
  const withBand = waterfallPixels(sweep, 1024, fullBand);
  const withoutBand = waterfallPixels(sweep, 1024);
  expect(Array.from(withBand)).toEqual(Array.from(withoutBand));
  for (const x of [796, 797, 798, 799, 800]) {
    expect(withBand[x * 4]).toBeGreaterThan(150);
  }
  const widerBand = waterfallPixels(sweep, 1024, { low: 80_000_000, high: 116_000_000 });
  expect(widerBand[10 * 4]).toBe(0);
  expect(widerBand[10 * 4 + 1]).toBe(0);
  expect(widerBand[10 * 4 + 2]).toBe(0);
  expect(widerBand[10 * 4 + 3]).toBe(255);
  expect(widerBand[1010 * 4 + 2]).toBe(0);
});

it('retains a visible first peak even when two clipped boundary vertices consume the minimum budget', () => {
  const points = traceVertices(
    [0, 2, 4, 6, 8, 10],
    [-100, -100, -10, -10, -100, -100],
    { low: 1, high: 9 },
    { low: -130, high: 10 },
    4,
  );
  expect(points.length).toBeLessThanOrEqual(8);
  expect(Array.from(points).filter((_, i) => i % 2 === 0)).toContain(-0.25);
});

it('keeps immutable scan provenance when preparing a display frame', () => {
  const raw = {
    id: 'a',
    session_id: 's',
    stream_id: 'r',
    interval: { started_at: '2026-11-14T00:00:00Z', ended_at: '2026-11-14T00:00:01Z' },
    frequencies_hz: [100000000, 100010000],
    levels: [-90, -40],
    level_unit: 'dBm',
    settings: { scan_plan_id: 'plan-1', scan_plan_revision: 1, scan_band_id: 'fm' },
  };
  expect(decimate(raw)).toMatchObject({ scan_context: { plan_id: 'plan-1', band_id: 'fm' } });
  expect(raw.settings).toEqual({
    scan_plan_id: 'plan-1',
    scan_plan_revision: 1,
    scan_band_id: 'fm',
  });
});

it('projects all 4096 f64 samples to identical f32 vertices without changing the first peak', () => {
  const low = 8_000_000_000_000_000;
  const hz = Float64Array.from({ length: 4096 }, (_, i) => low + i);
  const levels = Float64Array.from(hz, (_, i) => -105 + (i % 59) / 7);
  levels[777] = levels[4000] = -12.125;
  const expected = new Float32Array(8192);
  for (let i = 0; i < hz.length; i++) {
    expected[i * 2] = (i / 4095) * 2 - 1;
    expected[i * 2 + 1] = ((levels[i] + 130) / 140) * 2 - 1;
  }
  const result = traceVertices(hz, levels, { low, high: low + 4095 }, { low: -130, high: 10 });
  expect(result).toEqual(expected);
  expect(levels[777]).toBe(-12.125);
});

it('keeps corners, plateau edges and one-Hz detail on exactly straight Canvas runs', () => {
  const hz = Float64Array.from(
    [0, 1, 3, 4, 6, 7, 9, 10, 11],
    (x) => Number.MAX_SAFE_INTEGER - 11 + x,
  );
  const levels = Float64Array.of(-90, -89.875, -89.625, -89.5, -89.5, -89.5, -90, -90.25, -90.5);
  const source = { frequencies_hz: hz, levels, level_unit: 'dBm' };
  const before = structuredClone(source);
  const view = { low: hz[0], high: hz.at(-1)! },
    bounds = { low: -130, high: 10 };
  const raw = traceVertices(hz, levels, view, bounds);
  expect(raw.length).toBe(18);
  const projected = canvasSignalVertices(source, view, bounds);
  expect(Array.from(projected)).toEqual([0, 3, 5, 8].flatMap((i) => [raw[2 * i], raw[2 * i + 1]]));
  expect(source).toEqual(before);
});

it('retains ambiguous Canvas geometry without an epsilon, resampling or rounding the source', () => {
  const bounds = { low: -130, high: 10 };
  for (const [frequencies_hz, levels] of [
    [
      [100, 101, 102],
      [-90, -80 + 2 ** -46, -70],
    ], // a real bend hidden by float32
    [
      [100, 100, 102],
      [-85, -85, -85],
    ], // a vertical or repeated sample
    [
      [100, 101, 102],
      [-160, -140, -120],
    ], // out of scale
    [
      [100, 101, 102],
      [-90, -80, -90],
    ], // isolated peak
    [
      [0, 2 ** 40, 2 ** 41],
      [-100, -80, -60],
    ], // unsafe cross-products
    [
      [0, 1, 2, 2 ** 40],
      [-90, -80, -70, -60],
    ], // indistinguishable projected X
  ]) {
    const view = { low: frequencies_hz[0], high: frequencies_hz.at(-1)! };
    expect(
      canvasSignalVertices({ frequencies_hz, levels, level_unit: 'dBm' }, view, bounds),
    ).toEqual(traceVertices(frequencies_hz, levels, view, bounds));
  }
});

it('keeps the normal trace for clipped views, non-dBm sources and over-budget data', () => {
  const bounds = { low: -130, high: 10 };
  for (const [n, unit, inset] of [
    [8, 'dBm', 0.5],
    [8, 'raw', 0],
    [4097, 'dBm', 0],
  ] as const) {
    const frequencies_hz = Array.from({ length: n }, (_, i) => 100 + i);
    const levels = frequencies_hz.map(() => -70);
    const view = { low: 100 + inset, high: frequencies_hz.at(-1)! };
    expect(
      canvasSignalVertices({ frequencies_hz, levels, level_unit: unit }, view, bounds),
    ).toEqual(traceVertices(frequencies_hz, levels, view, bounds));
  }
});

it('compacts a full display vector but keeps every turn and leaves noise unchanged', () => {
  const frequencies_hz = Float64Array.from({ length: 2048 }, (_, i) => 90000000 + i * 37);
  const view = { low: frequencies_hz[0], high: frequencies_hz.at(-1)! };
  const bounds = { low: -130, high: 10 };
  const steps = Float64Array.from(frequencies_hz, (_, i) => -95 + (i % 32) / 4);
  const noise = Float64Array.from(frequencies_hz, (_, i) => -80 + Math.sin(i));
  const project = (levels: Float64Array<ArrayBuffer>) =>
    canvasSignalVertices({ frequencies_hz, levels, level_unit: 'dBm' }, view, bounds);
  const ordinary = (levels: Float64Array<ArrayBuffer>) =>
    traceVertices(frequencies_hz, levels, view, bounds);
  const raw = ordinary(steps);
  const corners = Array.from(raw).filter((_, j) => [0, 31].includes(Math.floor(j / 2) % 32));
  expect(Array.from(project(steps))).toEqual(corners);
  expect(project(noise)).toEqual(ordinary(noise));
});
