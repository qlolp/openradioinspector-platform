// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { setLocale } from '../src/i18n';
import { decimate } from '../src/pipeline';
import { Spectrum } from '../src/spectrum';
import type { DrawnSpectrum } from '../src/spectrum-renderer';
import { sourceLevels, sourceRange } from '../src/spectrum-view';
import type { DisplaySweep } from '../src/types';

const renderer = vi.hoisted(() => ({ draw: (_snapshot: DrawnSpectrum) => {} }));
vi.mock('../src/spectrum-renderer', async (original) => ({
  ...(await original<typeof import('../src/spectrum-renderer')>()),
  SpectrumRenderer: class {
    presentationStatus = { coalescedSources: 0 };
    constructor(
      _canvas: unknown,
      _fallback: unknown,
      mode: (value: string) => void,
      draw: (snapshot: DrawnSpectrum) => void,
    ) {
      mode('Canvas 2D');
      renderer.draw = draw;
    }
    update() {}
    resize() {}
    view() {}
    theme() {}
    dispose() {}
  },
}));

function makeSweep(index: number, peak = false): DisplaySweep {
  return decimate({
    id: `s${index}`,
    session_id: 's',
    stream_id: 'a',
    interval: { started_at: '2026-12-19T00:00:00Z', ended_at: '2026-12-19T00:00:01Z' },
    frequencies_hz: Array.from({ length: 40 }, (_, i) => 100_000_000 + i * 10_000),
    levels: Array.from({ length: 40 }, (_, i) => (peak && i === 20 ? -50 : -100)),
    level_unit: 'dBm',
    settings: {},
  });
}

let root: Root, host: HTMLDivElement;
const epoch = {};
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  setLocale('en');
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

const publish = (rows: DisplaySweep[]) =>
  act(() =>
    root.render(
      <Spectrum
        sweep={rows.at(-1)}
        liveSources={{ rows, presentation: { epoch, total: BigInt(rows.length) } }}
      />,
    ),
  );
const draw = (sweep: DisplaySweep) =>
  act(() =>
    renderer.draw({ sweep, range: sourceRange(sweep), levels: sourceLevels(), webgl: false }),
  );
const changes = () => host.querySelector('.toggle-changes-btn')?.textContent;
const occupancy = () => host.querySelector('.occupancy-strip')?.getAttribute('aria-label');

it('holds HUD results until the next sweep is drawn', async () => {
  const rows = [0, 1, 2, 3].map((i) => makeSweep(i));
  await publish(rows);
  await draw(rows[3]);
  expect(changes()).toContain('+0');
  expect(occupancy()).toContain(' 4 ');

  const next = [...rows, makeSweep(4, true)];
  await publish(next);
  expect(changes()).toContain('+0');
  expect(occupancy()).toContain(' 4 ');

  await draw(next[4]);
  expect(changes()).toContain('+1');
  expect(occupancy()).toContain(' 5 ');
});

it('refreshes HUD results for each drawn sweep while rendering stays behind', async () => {
  const rows = [0, 1, 2, 3].map((i) => makeSweep(i));
  await publish(rows);
  await draw(rows[3]);

  const backlog = [...rows, makeSweep(4, true), makeSweep(5), makeSweep(6)];
  await publish(backlog);
  await draw(backlog[4]);
  expect(changes()).toContain('+1');
  expect(occupancy()).toContain(' 7 ');

  const more = [...backlog, makeSweep(7)];
  await publish(more);
  expect(changes()).toContain('+1');
  expect(occupancy()).toContain(' 7 ');

  await draw(more[5]);
  expect(changes()).toContain('+0');
  expect(occupancy()).toContain(' 8 ');
});
