import { expect, test } from 'vitest';
import { fixture, fullBand, peakPixel, trialRows } from '../src/renderer-lab/fixture';
import { waterfallPixels, zoomRange, panRange } from '../src/spectrum-view';

test('one raw bin on one row survives both the full band and affine navigation', () => {
  const rows = trialRows();
  const peaked = rows.filter((row) => row.peak.level === -20);
  expect(peaked.map((row) => row.id)).toEqual(['trial-17']);
  for (const range of [fullBand, panRange(zoomRange(fullBand, fullBand, 0.5), fullBand, 120000)]) {
    const x = peakPixel(range);
    expect([...waterfallPixels(fixture(17), 1024, range).slice(x * 4, x * 4 + 4)]).toEqual([
      255, 255, 50, 255,
    ]);
    expect(waterfallPixels(fixture(18), 1024, range)[x * 4]).toBe(0);
  }
});
