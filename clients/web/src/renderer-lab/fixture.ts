import type { DisplaySweep } from '../types';
import type { FrequencyRange } from '../spectrum-view';

export const fullBand = { low: 100_000_000, high: 104_095_000 };
const frequencies = Float64Array.from({ length: 4096 }, (_, i) => fullBand.low + i * 1000);
const indices = Uint32Array.from({ length: 4096 }, (_, i) => i);
const peakBin = 2347;
export const height = 256;
export function peakPixel(band: FrequencyRange, width = 1024) {
  return Math.floor(((frequencies[peakBin] - band.low) / (band.high - band.low)) * width);
}
export function fixture(index: number): DisplaySweep {
  const levels = Float64Array.from(frequencies, (_, i) => -113 + ((i * 7 + index * 3) % 29));
  if (index === 17) levels[peakBin] = -20;
  const strongest = levels.indexOf(index === 17 ? -20 : -85);
  const utc = new Date(Date.UTC(2026, 0, 1) + index * 100).toISOString();
  return {
    id: 'trial-' + index,
    session_id: 'synthetic',
    stream_id: 'fixture',
    interval: { started_at: utc, ended_at: utc },
    frequencies_hz: frequencies,
    levels,
    level_unit: 'dBm',
    display_only: true,
    source_indices: indices,
    original_point_count: 4096,
    peak: { index: strongest, frequency_hz: frequencies[strongest], level: levels[strongest] },
  };
}
export function trialRows() {
  return Array.from({ length: 72 }, (_, i) => fixture(i));
}
