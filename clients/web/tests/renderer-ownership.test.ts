// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { WaterfallRenderer } from '../src/waterfall-renderer';
import { waterfallPixels } from '../src/spectrum-view';
import { SpectrumRenderer } from '../src/spectrum-renderer';
import { decimate } from '../src/pipeline';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { Spectrum } from '../src/spectrum';
import { getLocale, setLocale, t } from '../src/i18n';

let frames: Map<number, FrameRequestCallback>;
let nextFrame: number;
const graphs: SpectrumRenderer[] = [];
beforeEach(() => {
  frames = new Map();
  nextFrame = 0;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    frames.set(++nextFrame, callback);
    return nextFrame;
  });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id));
});
afterEach(() => {
  for (const graph of graphs.splice(0)) graph.dispose();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function tick() {
  const callbacks = [...frames];
  for (const [id, callback] of callbacks) {
    if (frames.delete(id)) callback(performance.now());
  }
  await Promise.resolve();
}
const range = { low: 100_000_000, high: 103_000_000 };
function sweep(index: number, unit = 'dBm') {
  return decimate({
    id: 'source-' + index,
    session_id: 'session',
    stream_id: 'analyzer',
    interval: { started_at: '2026-11-11T00:00:00Z', ended_at: '2026-11-11T00:00:01Z' },
    frequencies_hz: [range.low, range.low + 1_000_000, range.low + 2_000_000, range.high],
    levels: [-100, -20 - index, -90, -100],
    level_unit: unit,
    settings: {},
  });
}
function fixture() {
  const canvas = document.createElement('canvas'),
    fallback = document.createElement('canvas');
  vi.spyOn(canvas, 'getContext').mockReturnValue(null);
  vi.spyOn(fallback, 'getContext').mockReturnValue({
    setTransform() {},
    clearRect() {},
    beginPath() {},
    moveTo() {},
    lineTo() {},
    arc() {},
    fill() {},
    stroke() {},
  } as unknown as CanvasRenderingContext2D);
  const graph = new SpectrumRenderer(canvas, fallback, () => {});
  graphs.push(graph);
  graph.resize(800, 400);
  return { graph, canvas: fallback };
}

it('keeps receiver-only updates from repainting the same panorama while still drawing a changed view', async () => {
  const { graph, canvas } = fixture();
  const original = sweep(0);
  graph.update(original, undefined, range);
  for (let i = 0; i < 3; i++) await tick();
  const firstFrame = canvas.dataset.renderFrame;
  expect(canvas.dataset.sweepId).toBe(original.id);
  graph.update(original, undefined, { ...range });
  for (let i = 0; i < 3; i++) await tick();
  expect(canvas.dataset.renderFrame).toBe(firstFrame);
  graph.update(original, undefined, { low: range.low, high: range.high - 1000 });
  for (let i = 0; i < 3; i++) await tick();
  expect(Number(canvas.dataset.renderFrame)).toBeGreaterThan(Number(firstFrame));
});

it('reserves a source even when another source arrives before its first draw', async () => {
  const { graph, canvas } = fixture();
  graph.update(sweep(0), undefined, range);
  graph.update(sweep(1), undefined, range);
  await tick();
  await tick();
  await tick();
  expect(canvas.dataset.sweepId).toBe('source-0');
  for (let i = 0; i < 4; i++) await tick();
  expect(canvas.dataset.sweepId).toBe('source-1');
});

it('keeps the reserved owner, first maximum and newest source without an old FIFO backlog', async () => {
  const { graph, canvas } = fixture();
  graph.update(sweep(0), undefined, range);
  await tick();
  for (let i = 1; i <= 66; i++) {
    const source = sweep(i),
      level = i === 22 || i === 23 ? -1 : -50;
    source.levels[1] = level;
    source.peak.level = level;
    graph.update(source, undefined, range);
  }
  expect(graph.presentationStatus).toEqual({ pendingSources: 2, coalescedSources: 64 });
  const observed: string[] = [];
  // The original two-RAF receipt remains. Even a burst cannot force dozens
  // of already stale sources ahead of the latest committed panorama.
  for (let i = 0; i < 10; i++) {
    await tick();
    const id = canvas.dataset.sweepId;
    if (id && id !== observed.at(-1)) observed.push(id);
  }
  expect(observed).toEqual(['source-0', 'source-22', 'source-66']);
  expect(graph.presentationStatus).toEqual({ pendingSources: 0, coalescedSources: 64 });
});

it.each(['lost', 'restore'] as const)(
  'cancels queued work and obsolete markers on %s or disposal',
  async (event) => {
    const { graph, canvas } = fixture();
    graph.update(sweep(0), undefined, range);
    await tick();
    graph.update(sweep(1), undefined, range);
    graph[event]();
    const observed: string[] = [];
    for (let i = 0; i < 8; i++) {
      await tick();
      if (canvas.dataset.sweepId) observed.push(canvas.dataset.sweepId);
    }
    expect(new Set(observed)).toEqual(new Set(['source-1']));
    graph.update(sweep(2), undefined, range);
    await tick();
    graph.dispose();
    for (let i = 0; i < 4; i++) await tick();
    expect(canvas.dataset.sweepId).not.toBe('source-2');
    expect(graph.presentationStatus.pendingSources).toBe(0);
  },
);

it('preserves ownership when peak-dependent decimation selects different interior frequencies', async () => {
  const { graph, canvas } = fixture();
  const source = {
    id: 'decimated-A',
    session_id: 'session',
    stream_id: 'analyzer',
    interval: { started_at: '2026-11-11T00:00:00Z', ended_at: '2026-11-11T00:00:01Z' },
    frequencies_hz: Array.from({ length: 4096 }, (_, i) => 100_000_000 + i * 1000),
    levels: Array.from({ length: 4096 }, () => -100),
    level_unit: 'dBm',
    settings: {},
  };
  source.levels[17] = -20;
  const A = decimate(source);
  source.levels = Array.from({ length: 4096 }, () => -100);
  source.levels[3013] = -30;
  const B = decimate({ ...source, id: 'decimated-B' });
  expect(A.frequencies_hz).not.toEqual(B.frequencies_hz);
  const full = { low: 100_000_000, high: 104_095_000 };
  graph.update(A, undefined, full);
  await tick();
  graph.update(B, undefined, full);
  await tick();
  await tick();
  expect(canvas.dataset.sweepId).toBe(A.id);
  for (let i = 0; i < 4; i++) await tick();
  expect(canvas.dataset.sweepId).toBe(B.id);
});

it('keeps same-source view redraws independent of the two-frame source barrier', async () => {
  const { graph, canvas } = fixture();
  const source = sweep(0);
  graph.update(source, undefined, range);
  const acknowledged: string[] = [];
  for (let i = 0; i < 60; i++) {
    graph.update(source, undefined, { low: range.low + i, high: range.high - i });
    await tick();
    if (canvas.dataset.renderFrame !== acknowledged.at(-1) && canvas.dataset.renderFrame)
      acknowledged.push(canvas.dataset.renderFrame);
  }
  expect(acknowledged.length).toBeGreaterThanOrEqual(57);
  expect(canvas.dataset.sweepId).toBe(source.id);
});

it('applies a view change to the displayed owner and every queued source on the next draw', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const context = {
    setTransform() {},
    clearRect() {},
    beginPath() {},
    moveTo() {},
    lineTo() {},
    arc() {},
    fill() {},
    stroke() {},
  };
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(((kind: string) =>
    kind === '2d' ? context : null) as unknown as HTMLCanvasElement['getContext']);
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(private callback: ResizeObserverCallback) {}
      observe() {
        this.callback(
          [{ contentRect: { width: 900, height: 300 } }] as ResizeObserverEntry[],
          this as unknown as ResizeObserver,
        );
      }
      disconnect() {}
    },
  );
  const element = document.createElement('div');
  document.body.append(element);
  const root = createRoot(element);
  const A = sweep(0),
    B = sweep(1),
    C = sweep(2);
  const read = () => {
    const chart = element.querySelector('[data-testid="spectrum-chart"]') as HTMLElement;
    return {
      low: Number(chart.dataset.viewLow),
      high: Number(chart.dataset.viewHigh),
      label: element.querySelector('canvas.spectrum')?.getAttribute('aria-label'),
    };
  };
  const label = (source: typeof A) =>
    t('Spectrum: peak {level} {unit} at {frequency} Hz', {
      level: source.peak.level,
      unit: source.level_unit,
      frequency: source.peak.frequency_hz,
    });
  try {
    await act(() => root.render(createElement(Spectrum, { sweep: A })));
    await act(tick);
    await act(() => root.render(createElement(Spectrum, { sweep: B })));
    await act(() => root.render(createElement(Spectrum, { sweep: C })));
    await act(() => {
      [...element.querySelectorAll('button')]
        .find((button) => button.getAttribute('aria-label') === t('Zoom spectrum in'))!
        .click();
    });
    await act(tick);
    const afterPan = read();
    const following: ReturnType<typeof read>[] = [];
    for (let i = 0; i < 10; i++) {
      await act(tick);
      const current = read();
      if (current.label !== following.at(-1)?.label) following.push(current);
    }
    const zoomed = { low: 100_750_000, high: 102_250_000 };
    expect(afterPan).toEqual({ ...zoomed, label: label(A) });
    expect(following.map((row) => row.label)).toEqual([label(A), label(B), label(C)]);
    expect(following.every((row) => row.low === zoomed.low && row.high === zoomed.high)).toBe(true);

    // A fixed viewport can reuse tick labels, but the source unit, locale
    // and visible bounds must invalidate them immediately.
    const frequency = () => element.querySelector('.spectrum-frequency-axis span')?.textContent;
    const levels = () => element.querySelector('.spectrum-level-axis')?.textContent;
    const priorLocale = getLocale();
    try {
      await act(() => setLocale('en'));
      expect(frequency()).toBe('100.750');
      await act(() => setLocale('ru'));
      expect(frequency()).toBe('100,750');
      const originalScale = levels();
      await act(() => root.render(createElement(Spectrum, { sweep: sweep(44, 's_meter_count') })));
      await act(tick);
      expect(element.querySelector('.spectrum-unit')?.textContent).toBe('s_meter_count');
      expect(levels()).not.toBe(originalScale);
      expect(frequency()).toBe('100,000');
    } finally {
      await act(() => setLocale(priorLocale));
    }
  } finally {
    await act(() => root.unmount());
    element.remove();
  }
});

it('scrolls the Canvas history once for a burst, then uploads every new row newest first', () => {
  const canvas = document.createElement('canvas'),
    fallback = document.createElement('canvas');
  const drawImage = vi.fn(),
    putImageData = vi.fn();
  vi.stubGlobal(
    'ImageData',
    class {
      constructor(
        public data: Uint8ClampedArray,
        public width: number,
        public height: number,
      ) {}
    },
  );
  vi.spyOn(canvas, 'getContext').mockReturnValue(null);
  vi.spyOn(fallback, 'getContext').mockReturnValue({
    canvas: fallback,
    drawImage,
    putImageData,
  } as unknown as CanvasRenderingContext2D);
  const graph = new WaterfallRenderer(canvas, fallback, () => {}, undefined, 4);
  const rows = [sweep(0), sweep(10), sweep(20), sweep(30)];
  graph.update([rows[0]]);
  expect(putImageData.mock.calls[0][0].height).toBe(256);
  putImageData.mockClear();
  graph.update(rows);
  graph.update(rows);
  expect(drawImage).toHaveBeenCalledExactlyOnceWith(fallback, 0, 3);
  expect(putImageData).toHaveBeenCalledOnce();
  const strip = putImageData.mock.calls[0][0] as ImageData;
  expect(strip.height).toBe(3);
  expect(Array.from(strip.data)).toEqual(
    rows
      .slice(1)
      .reverse()
      .flatMap((row) => Array.from(waterfallPixels(row, 4))),
  );
  expect(graph.newestId).toBe(rows.at(-1)!.id);
  graph.update([]);
  expect(putImageData.mock.calls.at(-1)![0].height).toBe(256);
  expect(graph.newestId).toBe('');
  graph.update([rows[3]]);
  expect(graph.newestId).toBe(rows[3].id);
  expect(Array.from(putImageData.mock.calls.at(-1)![0].data.slice(0, 16))).toEqual(
    Array.from(waterfallPixels(rows[3], 4)),
  );
  graph.dispose();
});

async function idlePlot() {
  const { graph, canvas } = fixture();
  const pixels = vi.spyOn(canvas.getContext('2d')!, 'clearRect');
  const timeline = { currentTime: 10 };
  vi.stubGlobal('document', { timeline });
  graph.update(sweep(0), undefined, range, 10);
  // The first source must establish ownership through the normal draw RAF.
  await Promise.resolve();
  expect(pixels).not.toHaveBeenCalled();
  for (let i = 0; i < 3; i++) await tick();
  expect(canvas.dataset.sweepId).toBe('source-0');
  expect(frames.size).toBe(0);
  pixels.mockClear();
  timeline.currentTime = 20;
  return { graph, canvas, pixels, timeline };
}

it('submits an idle live source after commit and leaves both receipt RAFs intact', async () => {
  const { graph, canvas, pixels } = await idlePlot();
  graph.update(sweep(1), undefined, range, 20);
  expect(pixels).not.toHaveBeenCalled();
  expect(canvas.dataset.sweepId).toBe('source-0');
  const reserved = [...frames.keys()][0];
  await Promise.resolve();
  expect(pixels).toHaveBeenCalledOnce();
  expect(frames.has(reserved)).toBe(false);
  expect(canvas.dataset.sweepId).toBeUndefined();
  await tick();
  expect(canvas.dataset.sweepId).toBeUndefined();
  await tick();
  expect(canvas.dataset.sweepId).toBe('source-1');
  expect(pixels).toHaveBeenCalledOnce();
  expect(frames.size).toBe(0);
});

it('keeps the next idle source in a later frame when the previous marker just released', async () => {
  const { graph, canvas, pixels, timeline } = await idlePlot();
  timeline.currentTime = 10;
  graph.update(sweep(1), undefined, range, 10);
  await Promise.resolve();
  expect(pixels).not.toHaveBeenCalled();
  expect(canvas.dataset.sweepId).toBe('source-0');
  timeline.currentTime = 20;
  await tick();
  expect(pixels).toHaveBeenCalledOnce();
  expect(canvas.dataset.sweepId).toBeUndefined();
});

it.each(['before commit', 'after commit', 'missing', 'null', 'nonfinite', 'restricted'] as const)(
  'preserves the reserved RAF for an uncertain publication frame (%s)',
  async (reason) => {
    const { graph, canvas, pixels, timeline } = await idlePlot();
    if (reason === 'before commit') timeline.currentTime++;
    if (reason === 'missing') vi.stubGlobal('document', {});
    if (reason === 'null') vi.stubGlobal('document', { timeline: { currentTime: null } });
    if (reason === 'nonfinite') timeline.currentTime = NaN;
    if (reason === 'restricted')
      vi.stubGlobal('document', {
        get timeline() {
          throw Error('restricted');
        },
      });
    graph.update(sweep(1), undefined, range, 20);
    if (reason === 'after commit') timeline.currentTime++;
    await Promise.resolve();
    expect(pixels).not.toHaveBeenCalled();
    expect(canvas.dataset.sweepId).toBe('source-0');
    await tick();
    expect(pixels).toHaveBeenCalledOnce();
    await tick();
    expect(canvas.dataset.sweepId).toBeUndefined();
    await tick();
    expect(canvas.dataset.sweepId).toBe('source-1');
  },
);

it('keeps the FIFO prefix when another source arrives before the publication microtask', async () => {
  const { graph, canvas, pixels } = await idlePlot();
  graph.update(sweep(1), undefined, range, 20);
  graph.update(sweep(2), undefined, range, 20);
  graph.update(sweep(3), undefined, range, 20);
  await Promise.resolve();
  expect(pixels).not.toHaveBeenCalled();
  expect(graph.presentationStatus).toEqual({ pendingSources: 2, coalescedSources: 0 });
  for (let i = 1; i <= 3; i++) {
    await tick();
    expect(pixels).toHaveBeenCalledTimes(i);
    expect(canvas.dataset.sweepId).toBeUndefined();
    await tick();
    expect(canvas.dataset.sweepId).toBeUndefined();
    await tick();
    expect(canvas.dataset.sweepId).toBe('source-' + i);
  }
});

it.each(['dispose', 'scope', 'lost', 'view', 'resize', 'theme'] as const)(
  'drops the queued publication microtask on %s',
  async (reason) => {
    const { graph, canvas, pixels } = await idlePlot();
    graph.update(sweep(1), undefined, range, 20);
    if (reason === 'scope') graph.update({ ...sweep(2), stream_id: 'other' }, undefined, range, 20);
    else if (reason === 'view') graph.view({ ...range, low: range.low + 100 });
    else if (reason === 'resize') graph.resize(500, 300);
    else graph[reason]();
    await Promise.resolve();
    expect(pixels).not.toHaveBeenCalled();
    for (let i = 0; i < 3; i++) await tick();
    if (reason === 'dispose') {
      expect(pixels).not.toHaveBeenCalled();
      expect(canvas.dataset.sweepId).toBeUndefined();
    } else {
      expect(pixels).toHaveBeenCalledOnce();
      expect(canvas.dataset.sweepId).toBe(reason === 'scope' ? 'source-2' : 'source-1');
    }
  },
);

it('defers a queued owner past the fast draw, both marker callbacks and release', async () => {
  const { graph, canvas, pixels, timeline } = await idlePlot();
  graph.update(sweep(1), undefined, range, 20);
  await Promise.resolve();
  expect(pixels).toHaveBeenCalledOnce();
  graph.update(sweep(2), undefined, range, 20);
  expect(graph.presentationStatus.pendingSources).toBe(1);
  timeline.currentTime = 30;
  await tick();
  expect(canvas.dataset.sweepId).toBeUndefined();
  timeline.currentTime = 40;
  await tick();
  expect(canvas.dataset.sweepId).toBe('source-1');
  expect(pixels).toHaveBeenCalledOnce();
  timeline.currentTime = 50;
  await tick();
  expect(pixels).toHaveBeenCalledTimes(2);
  expect(canvas.dataset.sweepId).toBeUndefined();
  await tick();
  await tick();
  expect(canvas.dataset.sweepId).toBe('source-2');
});

it('submits a straight Canvas trace with one line and waits for both receipt frames', async () => {
  const { graph, canvas } = fixture();
  const ctx = canvas.getContext('2d')!;
  const segment = vi.spyOn(ctx, 'lineTo');
  const source = sweep(0);
  source.levels = [-110, -100, -90, -80];
  source.peak = { index: 3, frequency_hz: range.high, level: -80 };
  graph.update(source, undefined, range);
  await tick();
  expect(segment).toHaveBeenCalledTimes(11); // ten grid segments and one signal segment
  expect(canvas.dataset.sweepId).toBeUndefined();
  await tick();
  expect(canvas.dataset.sweepId).toBeUndefined();
  await tick();
  expect(canvas.dataset.sweepId).toBe(source.id);
  expect(graph.presentationStatus).toEqual({ pendingSources: 0, coalescedSources: 0 });
});
