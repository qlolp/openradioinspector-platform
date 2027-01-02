import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type PointerEvent,
  type ReactNode,
} from 'react';
import { flushSync } from 'react-dom';
import { FrequencyCursor, hz } from './components';
import { getLocale, localNumber, t, useLocale } from './i18n';
import { sameSpectrumContext, SpectrumRenderer, type DrawnSpectrum } from './spectrum-renderer';
import {
  clampRange,
  computePinchRange,
  panRange,
  sourceLevels,
  sourceRange,
  zoomRange,
  type FrequencyRange,
} from './spectrum-view';
import { detectSignalChanges, nearestSample, type SignalChange } from './signal-changes';
import { computeOccupancyTrack, type SignalActivitySummary } from './signal-stats';
import type { Comparison, DisplaySweep, MonitoringEvent } from './types';
import { LiveSourceCursor, type LiveSources } from './live-presentation';

interface SpectrumProps {
  sweep?: DisplaySweep;
  comparison?: Comparison;
  cursorHz?: number | null;
  liveSources?: LiveSources;
  historyRows?: readonly DisplaySweep[];
  events?: readonly MonitoringEvent[];
  belowPlot?: ReactNode;
  renderBelowPlot?: (ctx: {
    range: FrequencyRange;
    full: FrequencyRange;
    changes: SignalChange[];
    showChanges: boolean;
    hoverHz: number | null;
    onViewChange: (next: FrequencyRange) => void;
    onHoverHz: (hz: number | null) => void;
  }) => ReactNode;
  onSelectPoint?: (sweep: DisplaySweep, displayIndex: number) => void;
  onInspectFrequency?: (frequencyHz: number, finding?: SignalActivitySummary) => void;
  onOpenEvent?: (event: MonitoringEvent) => void;
  onViewChange?: (next: FrequencyRange) => void;
}
export function Spectrum({
  sweep,
  comparison,
  liveSources,
  historyRows,
  events,
  belowPlot,
  renderBelowPlot,
  cursorHz,
  onSelectPoint,
  onInspectFrequency,
  onOpenEvent,
  onViewChange,
}: SpectrumProps) {
  const locale = useLocale();
  const plot = useRef<HTMLDivElement>(null),
    canvas = useRef<HTMLCanvasElement>(null),
    fallback = useRef<HTMLCanvasElement>(null);
  const renderer = useRef<SpectrumRenderer | null>(null);
  const sourceCursor = useRef<LiveSourceCursor | null>(null);
  const [display, setDisplay] = useState<
      DrawnSpectrum & { presentationEpoch?: object; coalescedSources: number }
    >(),
    [mode, setMode] = useState('Starting renderer'),
    [showChanges, setShowChanges] = useState(true),
    [hoverHz, setHoverHz] = useState<number | null>(null);
  const full = sourceRange(sweep);
  const current = useRef({ sweep, comparison, liveSources, full, range: full });
  const changed = !sameSpectrumContext(current.current.sweep, sweep);
  const desiredRange = changed ? full : clampRange(current.current.range, full);
  current.current = { sweep, comparison, liveSources, full, range: desiredRange };
  const dragging = useRef<
    | {
        id: number;
        x: number;
        y: number;
        moved: boolean;
        drawn?: DisplaySweep;
        width: number;
        range: FrequencyRange;
      }
    | undefined
  >(undefined);
  const minimapDrag = useRef<{
    id: number;
    startX: number;
    width: number;
    range: FrequencyRange;
  } | null>(null);
  const pointers = useRef(new Map<number, { x: number; y: number }>());
  const pinch = useRef<{
    startDist: number;
    startMid: number;
    startRange: FrequencyRange;
    left: number;
    width: number;
  } | null>(null);
  const wasMultiTouch = useRef(false);
  if (changed) {
    dragging.current = undefined;
    pointers.current.clear();
    pinch.current = null;
    wasMultiTouch.current = false;
  }
  const drawn =
    display &&
    display.presentationEpoch === liveSources?.presentation.epoch &&
    sameSpectrumContext(display.sweep, sweep) &&
    display.webgl === mode.startsWith('WebGL2')
      ? display
      : undefined;
  const displayedSweep = drawn?.sweep,
    range = drawn?.range ?? full,
    levels = drawn?.levels ?? sourceLevels();
  const change = useCallback(
    (next: FrequencyRange) => {
      const data = current.current;
      const bounded = clampRange(next, data.full);
      current.current = { ...data, range: bounded };
      renderer.current?.view(bounded);
      onViewChange?.(bounded);
    },
    [onViewChange],
  );
  const forward = useCallback(
    (graph: SpectrumRenderer, data: SpectrumProps, range: FrequencyRange) => {
      const cursor = sourceCursor.current!;
      if (data.liveSources) {
        const batch = cursor.take(data.liveSources);
        // A new archive/scope can reuse every visible identity. Explicitly cancel
        // the previous source barrier even when its IDs/grid/unit are identical.
        if (batch.reset) graph.update(undefined, undefined, range);
        for (const row of batch.rows)
          graph.update(row, data.comparison, range, batch.publicationFrame);
        if (batch.rows.length) return;
      } else if (cursor.epoch) {
        sourceCursor.current = new LiveSourceCursor();
        graph.update(undefined, undefined, range);
      }
      graph.update(data.sweep, data.comparison, range);
    },
    [],
  );
  useEffect(() => {
    const element = plot.current!;
    const glCanvas = canvas.current!,
      fallbackCanvas = fallback.current!;
    const graph = new SpectrumRenderer(glCanvas, fallbackCanvas, setMode, (snapshot) => {
      if (!sameSpectrumContext(snapshot.sweep, current.current.sweep)) return;
      // This callback follows actual pixel submission. Commit its labels before
      // paint and the original two-RAF marker, without changing source/Worker ACKs.
      flushSync(() =>
        setDisplay({
          ...snapshot,
          presentationEpoch: sourceCursor.current?.epoch,
          coalescedSources: renderer.current?.presentationStatus.coalescedSources ?? 0,
        }),
      );
    });
    renderer.current = graph;
    sourceCursor.current = new LiveSourceCursor();
    const resize = new ResizeObserver((entries) => {
      const size = entries[0]?.contentRect;
      if (size) graph.resize(Math.max(1, size.width - 60), Math.max(1, size.height - 42));
    });
    resize.observe(element);
    const lost = (event: Event) => {
      event.preventDefault();
      graph.lost();
    };
    const restored = () => graph.restore();
    const wheel = (event: WheelEvent) => {
      const data = current.current;
      if (!data.sweep) return;
      event.preventDefault();
      const rect = element.getBoundingClientRect();
      const anchor = (event.clientX - rect.left - 48) / Math.max(1, rect.width - 60);
      const delta =
        event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? rect.height : 1);
      change(
        zoomRange(
          data.range,
          data.full,
          Math.exp(Math.max(-2, Math.min(2, delta * 0.0015))),
          anchor,
        ),
      );
    };
    element.addEventListener('wheel', wheel, { passive: false });
    const theme = new MutationObserver(() => graph.theme());
    theme.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    const system = matchMedia('(prefers-color-scheme: light)');
    const systemTheme = () => graph.theme();
    system.addEventListener('change', systemTheme);
    glCanvas.addEventListener('webglcontextlost', lost);
    glCanvas.addEventListener('webglcontextrestored', restored);
    forward(graph, { sweep, comparison, liveSources }, current.current.range);
    return () => {
      resize.disconnect();
      theme.disconnect();
      system.removeEventListener('change', systemTheme);
      element.removeEventListener('wheel', wheel);
      glCanvas.removeEventListener('webglcontextlost', lost);
      glCanvas.removeEventListener('webglcontextrestored', restored);
      graph.dispose();
      renderer.current = null;
      sourceCursor.current = null;
    };
  }, []);
  useEffect(() => {
    if (renderer.current)
      forward(renderer.current, { sweep, comparison, liveSources }, current.current.range);
  }, [sweep, comparison, liveSources?.rows, liveSources?.presentation, forward]);
  const pan = (direction: number) => {
    const data = current.current;
    change(panRange(data.range, data.full, (data.range.high - data.range.low) * direction * 0.2));
  };
  const zoom = (factor: number) => {
    const data = current.current;
    change(zoomRange(data.range, data.full, factor));
  };
  const reset = () => change(current.current.full);
  const focusFrequency = (targetHz: number) => {
    const data = current.current;
    if (!data.sweep) return;
    const fullSpan = data.full.high - data.full.low;
    const currentSpan = data.range.high - data.range.low;
    const targetSpan = Math.min(currentSpan, Math.max(fullSpan / 8, Math.min(fullSpan, 500_000)));
    change(
      clampRange({ low: targetHz - targetSpan / 2, high: targetHz + targetSpan / 2 }, data.full),
    );
  };
  const key = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!current.current.sweep) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === 'Enter' && onSelectPoint && displayedSweep) {
      const peak = displayedSweep.source_indices.indexOf(displayedSweep.peak.index);
      if (peak >= 0) onSelectPoint(displayedSweep, peak);
    } else if (event.key === 'ArrowLeft') pan(-1);
    else if (event.key === 'ArrowRight') pan(1);
    else if (event.key === '+' || event.key === '=' || event.key === 'ArrowUp') zoom(0.8);
    else if (event.key === '-' || event.key === 'ArrowDown') zoom(1.25);
    else if (event.key === 'Home' || event.code === 'KeyR') reset();
    else return;
    event.preventDefault();
  };
  const updateHoverFromPointer = (element: HTMLDivElement, clientX: number) => {
    const rect = element.getBoundingClientRect();
    const width = Math.max(1, rect.width - 60);
    const fraction = (clientX - rect.left - 48) / width;
    if (fraction < 0 || fraction > 1 || !current.current.sweep) {
      setHoverHz(null);
      return;
    }
    const activeRange = current.current.range;
    setHoverHz(activeRange.low + fraction * (activeRange.high - activeRange.low));
  };
  const down = (event: PointerEvent<HTMLDivElement>) => {
    if ((event.button !== 0 && event.pointerType !== 'touch') || !current.current.sweep) return;
    const element = event.currentTarget;
    const rect = element.getBoundingClientRect();
    const width = Math.max(1, rect.width - 60);
    const left = rect.left + 48;
    pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (element.setPointerCapture) {
      try {
        element.setPointerCapture(event.pointerId);
      } catch {
        // Synthetic JSDOM pointer events may not register active pointer IDs.
      }
    }
    element.focus({ preventScroll: true });
    if (pointers.current.size >= 2) {
      wasMultiTouch.current = true;
      dragging.current = undefined;
      const [p1, p2] = [...pointers.current.values()];
      pinch.current = {
        startDist: Math.hypot(p2.x - p1.x, p2.y - p1.y),
        startMid: ((p1.x + p2.x) / 2 - left) / width,
        startRange: current.current.range,
        left,
        width,
      };
      return;
    }
    wasMultiTouch.current = false;
    dragging.current = {
      id: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      moved: false,
      drawn: displayedSweep,
      width,
      range: current.current.range,
    };
  };
  const move = (event: PointerEvent<HTMLDivElement>) => {
    if (pointers.current.has(event.pointerId)) {
      pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    }
    if (pointers.current.size >= 2 && pinch.current) {
      const [p1, p2] = [...pointers.current.values()];
      const p = pinch.current;
      const currentDist = Math.hypot(p2.x - p1.x, p2.y - p1.y);
      const currentMid = ((p1.x + p2.x) / 2 - p.left) / p.width;
      change(
        computePinchRange(
          p.startRange,
          current.current.full,
          p.startDist,
          currentDist,
          p.startMid,
          currentMid,
        ),
      );
      return;
    }
    const drag = dragging.current;
    if (drag && drag.id === event.pointerId) {
      if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) > 4) drag.moved = true;
      change(
        panRange(
          drag.range,
          current.current.full,
          (-(event.clientX - drag.x) / drag.width) * (drag.range.high - drag.range.low),
        ),
      );
    }
    updateHoverFromPointer(event.currentTarget, event.clientX);
  };
  const up = (event: PointerEvent<HTMLDivElement>) => {
    pointers.current.delete(event.pointerId);
    if (pointers.current.size < 2) pinch.current = null;
    if (event.currentTarget.hasPointerCapture?.(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    if (wasMultiTouch.current) {
      if (pointers.current.size === 0) {
        wasMultiTouch.current = false;
        dragging.current = undefined;
      }
      return;
    }
    const drag = dragging.current;
    if (drag?.id !== event.pointerId) return;
    if (
      (onSelectPoint || onInspectFrequency) &&
      drag.drawn &&
      !drag.moved &&
      event.type === 'pointerup'
    ) {
      const fraction =
        (event.clientX - event.currentTarget.getBoundingClientRect().left - 48) / drag.width;
      if (fraction >= 0 && fraction <= 1) {
        const frequency = drag.range.low + fraction * (drag.range.high - drag.range.low);
        const values = drag.drawn.frequencies_hz;
        let index = 0;
        for (let i = 1; i < values.length; i++)
          if (Math.abs(values[i] - frequency) < Math.abs(values[index] - frequency)) index = i;
        onSelectPoint?.(drag.drawn, index);
        onInspectFrequency?.(values[index]);
      }
    }
    dragging.current = undefined;
  };
  const minimapDown = (event: PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || !current.current.sweep) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const width = Math.max(1, rect.width);
    const fullSpan = current.current.full.high - current.current.full.low;
    const frac = Math.max(0, Math.min(1, (event.clientX - rect.left) / width));
    const clickHz = current.current.full.low + frac * fullSpan;
    const active = current.current.range;
    const span = active.high - active.low;
    const nextRange =
      clickHz >= active.low && clickHz <= active.high
        ? active
        : clampRange({ low: clickHz - span / 2, high: clickHz + span / 2 }, current.current.full);
    if (nextRange !== active) change(nextRange);
    minimapDrag.current = { id: event.pointerId, startX: event.clientX, width, range: nextRange };
    event.currentTarget.setPointerCapture(event.pointerId);
  };
  const minimapMove = (event: PointerEvent<HTMLDivElement>) => {
    const d = minimapDrag.current;
    if (!d || d.id !== event.pointerId) return;
    const fullSpan = current.current.full.high - current.current.full.low;
    const deltaHz = ((event.clientX - d.startX) / d.width) * fullSpan;
    change(panRange(d.range, current.current.full, deltaHz));
  };
  const minimapUp = (event: PointerEvent<HTMLDivElement>) => {
    if (minimapDrag.current?.id !== event.pointerId) return;
    minimapDrag.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const effectiveRows = historyRows ?? liveSources?.rows;
  const hudSweep = displayedSweep ?? sweep;
  const hudComparison = drawn?.comparison ?? comparison;
  const hudPendingDraw = Boolean(
    liveSources && displayedSweep && sweep && displayedSweep.id !== sweep.id,
  );
  const prevChangesRef = useRef<ReturnType<typeof detectSignalChanges> | null>(null);
  const signalChanges = useMemo(() => {
    if (hudPendingDraw && prevChangesRef.current) return prevChangesRef.current;
    const next = detectSignalChanges(hudSweep, {
      comparison: hudComparison,
      historyRows: effectiveRows,
    });
    prevChangesRef.current = next;
    return next;
  }, [hudPendingDraw, hudSweep, hudComparison, effectiveRows]);
  const prevOccupancyRef = useRef<{
    low: number;
    high: number;
    track: ReturnType<typeof computeOccupancyTrack>;
  } | null>(null);
  const occupancy = useMemo(() => {
    if (
      hudPendingDraw &&
      prevOccupancyRef.current &&
      prevOccupancyRef.current.low === range.low &&
      prevOccupancyRef.current.high === range.high
    ) {
      return prevOccupancyRef.current.track;
    }
    const next = computeOccupancyTrack(effectiveRows, range, 72);
    prevOccupancyRef.current = { low: range.low, high: range.high, track: next };
    return next;
  }, [hudPendingDraw, effectiveRows, range.low, range.high]);
  const visibleEvents = useMemo(() => {
    if (!events?.length || range.high <= range.low) return [];
    return events
      .filter((ev) => {
        const c = Number(ev.center_frequency_hz);
        return Number.isFinite(c) && c >= range.low && c <= range.high;
      })
      .slice(0, 12);
  }, [events, range.low, range.high]);
  const visibleChanges =
    showChanges && signalChanges.changes.length > 0
      ? signalChanges.changes.filter(
          (c) => c.frequency_hz >= range.low && c.frequency_hz <= range.high,
        )
      : [];
  const hoverSample = useMemo(
    () => (hoverHz != null ? nearestSample(displayedSweep ?? sweep, hoverHz) : undefined),
    [displayedSweep, sweep, hoverHz],
  );
  const hoverFinding = useMemo(() => {
    if (!hoverSample || !occupancy.findings.length) return undefined;
    return occupancy.findings.find(
      (f) =>
        Math.abs(f.frequency_hz - hoverSample.frequency_hz) <=
        Math.max(f.bandwidth_hz, (range.high - range.low) / 80),
    );
  }, [hoverSample, occupancy.findings, range.high, range.low]);
  const hoverChange = useMemo(() => {
    if (!hoverSample || !signalChanges.changes.length) return undefined;
    const tol = Math.max(1, (range.high - range.low) / 80);
    return signalChanges.changes.find(
      (c) => Math.abs(c.frequency_hz - hoverSample.frequency_hz) <= tol,
    );
  }, [hoverSample, signalChanges.changes, range.high, range.low]);
  const hoverComparison = useMemo(() => {
    const comp = drawn?.comparison ?? comparison;
    if (!hoverSample || !comp?.compatible || !comp.items.length) return undefined;
    const target = hoverSample.frequency_hz;
    let best = comp.items[0];
    let bestDist = Math.abs(best.frequency_hz - target);
    for (let i = 1; i < comp.items.length; i++) {
      const dist = Math.abs(comp.items[i].frequency_hz - target);
      if (dist < bestDist) {
        best = comp.items[i];
        bestDist = dist;
      }
    }
    return bestDist <= Math.max(1, (full.high - full.low) / Math.max(1, comp.items.length))
      ? best
      : undefined;
  }, [hoverSample, drawn?.comparison, comparison, full.high, full.low]);

  const outside =
    displayedSweep &&
    (displayedSweep.peak.frequency_hz < range.low || displayedSweep.peak.frequency_hz > range.high);
  const fullSpan = Math.max(1, full.high - full.low);
  const viewSpan = Math.max(1, range.high - range.low);
  const zoomFactor = fullSpan / viewSpan;
  const zoomLabel =
    zoomFactor < 1.05
      ? '1×'
      : zoomFactor >= 100
        ? `${Math.round(zoomFactor)}×`
        : `${zoomFactor.toFixed(1).replace(/\.0$/, '')}×`;
  const minimapLeft = ((range.low - full.low) / fullSpan) * 100;
  const minimapWidth = Math.max(2, (viewSpan / fullSpan) * 100);

  const precision = Math.min(
    6,
    Math.max(3, Math.ceil(Math.log10(1e6 / (range.high - range.low))) + 1),
  );
  const axisFormat = useMemo(
    () =>
      new Intl.NumberFormat(locale === 'ru' ? 'ru-RU' : 'en-US', {
        minimumFractionDigits: 3,
        maximumFractionDigits: precision,
      }),
    [locale, precision],
  );
  const label = displayedSweep
    ? t('Spectrum: peak {level} {unit} at {frequency} Hz', {
        level: displayedSweep.peak.level,
        unit: displayedSweep.level_unit,
        frequency: displayedSweep.peak.frequency_hz,
      })
    : t('Spectrum waiting for measurements');
  // Labels belong to the bounds of the actual draw. A new source with the
  // same viewport and scale does not require formatting ten ticks again.
  const axes = useMemo(() => {
    const axis = (value: number) => axisFormat.format(value / 1e6);
    const levelLabel = (value: number) =>
      Math.abs(value) >= 1e7 || (value !== 0 && Math.abs(value) < 0.001)
        ? value.toExponential(0)
        : localNumber(value, 1);
    return (
      <>
        {' '}
        <div className="spectrum-level-axis" aria-hidden="true">
          {Array.from({ length: 5 }, (_, i) => (
            <span key={i} style={{ top: `${i * 25}%` }}>
              {levelLabel((levels.high / 4) * (4 - i) + (levels.low / 4) * i)}
            </span>
          ))}
        </div>
        <div className="spectrum-frequency-axis" aria-hidden="true">
          {Array.from({ length: 5 }, (_, i) => (
            <span key={i} style={{ left: `${i * 25}%` }}>
              {axis(range.low + ((range.high - range.low) * i) / 4)}
            </span>
          ))}
        </div>
      </>
    );
  }, [axisFormat, locale, range.low, range.high, levels.low, levels.high]);
  const hoverPct =
    hoverSample && hoverSample.frequency_hz >= range.low && hoverSample.frequency_hz <= range.high
      ? ((hoverSample.frequency_hz - range.low) / Math.max(1, range.high - range.low)) * 100
      : null;

  return (
    <div
      className="spectrum-chart"
      data-testid="spectrum-chart"
      data-applied-sources={liveSources?.presentation.total.toString()}
      data-evicted-sources={sourceCursor.current?.presentationStatus.retainedRowEvictions.toString()}
      data-coalesced-sources={drawn?.coalescedSources}
      data-view-low={range.low}
      data-view-high={range.high}
    >
      <div
        ref={plot}
        className="spectrum-plot"
        tabIndex={0}
        role="group"
        aria-label={t('Spectrum view controls')}
        aria-keyshortcuts={
          (onSelectPoint ? 'Enter ' : '') + 'ArrowLeft ArrowRight ArrowUp ArrowDown + - Home R'
        }
        onKeyDown={key}
        onPointerDown={down}
        onPointerMove={move}
        onPointerUp={up}
        onPointerCancel={up}
        onPointerLeave={() => {
          if (!dragging.current) setHoverHz(null);
        }}
      >
        <canvas
          ref={canvas}
          className={mode.startsWith('WebGL2') ? 'spectrum' : 'spectrum-layer'}
          hidden={!drawn || !mode.startsWith('WebGL2')}
          role="img"
          aria-label={label}
        />
        <canvas
          ref={fallback}
          className={mode.startsWith('WebGL2') ? 'spectrum-layer' : 'spectrum'}
          hidden={!drawn || mode.startsWith('WebGL2')}
          role="img"
          aria-label={label}
        />
        {visibleChanges.length > 0 && (
          <div className="spectrum-change-overlay" aria-hidden="true">
            {visibleChanges.map((item) => {
              const pct = ((item.frequency_hz - range.low) / viewSpan) * 100;
              return (
                <span
                  key={`${item.kind}-${item.frequency_hz}`}
                  className={
                    item.kind === 'new'
                      ? 'spectrum-marker spectrum-marker-new'
                      : 'spectrum-marker spectrum-marker-missing'
                  }
                  style={{ left: `${pct}%` }}
                />
              );
            })}
          </div>
        )}
        {visibleEvents.length > 0 && (
          <div className="spectrum-event-pins" aria-label={t('Detected event markers')}>
            {visibleEvents.map((ev) => {
              const center = Number(ev.center_frequency_hz);
              const pct = ((center - range.low) / viewSpan) * 100;
              return (
                <button
                  key={ev.id}
                  type="button"
                  className="spectrum-event-pin"
                  style={{ left: `${pct}%` }}
                  title={`${hz(center)} · ${ev.peak_level} ${ev.level_unit ?? 'dBm'}`}
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => {
                    e.stopPropagation();
                    onOpenEvent?.(ev);
                    onInspectFrequency?.(center);
                  }}
                >
                  ⚑ {hz(center)}
                </button>
              );
            })}
          </div>
        )}
        {drawn && cursorHz != null && <FrequencyCursor hz={cursorHz} {...range} />}
        {hoverSample && hoverPct != null && (
          <div className="spectrum-hover-layer" aria-hidden="true">
            <span className="hover-cursor" style={{ left: `${hoverPct}%` }} />
            <div
              className={'spectrum-tooltip' + (hoverPct > 68 ? ' spectrum-tooltip-left' : '')}
              style={{ left: `${hoverPct}%` }}
            >
              <strong className="mono">{hz(hoverSample.frequency_hz)}</strong>
              <span className="mono">
                {localNumber(hoverSample.level, 1)} {hoverSample.unit}
              </span>
              {hoverComparison && (
                <span className="mono muted">
                  Δ {hoverComparison.delta_db >= 0 ? '+' : ''}
                  {localNumber(hoverComparison.delta_db, 1)} dB
                </span>
              )}
              {hoverFinding && (
                <span className="mono muted">
                  {t('Presence')}: {hoverFinding.occupancy_pct}% · BW{' '}
                  {hz(hoverFinding.bandwidth_hz)}
                  {hoverFinding.median_period_s != null
                    ? ` · Δt~${localNumber(hoverFinding.median_period_s, 1)}s`
                    : ''}
                </span>
              )}
              {hoverChange && (
                <span
                  className={
                    hoverChange.kind === 'new'
                      ? 'tooltip-badge badge-new'
                      : 'tooltip-badge badge-missing'
                  }
                >
                  {hoverChange.kind === 'new' ? t('New signal') : t('Missing signal')}
                </span>
              )}
            </div>
          </div>
        )}
        <span className="spectrum-unit" aria-hidden="true">
          {displayedSweep?.level_unit}
        </span>
        {axes}
        {!sweep && (
          <span className="spectrum-empty">{t('Waiting for committed spectrum data')}</span>
        )}
      </div>
      {renderBelowPlot
        ? renderBelowPlot({
            range,
            full,
            changes: signalChanges.changes,
            showChanges,
            hoverHz,
            onViewChange: change,
            onHoverHz: setHoverHz,
          })
        : belowPlot}
      <div className="spectrum-controls" role="group" aria-label={t('Display frequency range')}>
        <button
          type="button"
          onClick={() => pan(-1)}
          disabled={!sweep}
          aria-label={t('Pan spectrum left')}
          title={t('Pan left (← key or drag chart right)')}
        >
          ←
        </button>
        <button
          type="button"
          onClick={() => zoom(0.5)}
          disabled={!sweep}
          aria-label={t('Zoom spectrum in')}
          title={t('Zoom in for detail (+ key or scroll wheel up)')}
        >
          +
        </button>
        <button
          type="button"
          onClick={() => zoom(2)}
          disabled={!sweep}
          aria-label={t('Zoom spectrum out')}
          title={t('Zoom out to wider band (− key or scroll wheel down)')}
        >
          −
        </button>
        <button
          type="button"
          onClick={() => pan(1)}
          disabled={!sweep}
          aria-label={t('Pan spectrum right')}
          title={t('Pan right (→ key or drag chart left)')}
        >
          →
        </button>
        <button
          type="button"
          onClick={reset}
          disabled={!sweep}
          title={t('Show entire band (Home or R key)')}
        >
          {t('Reset view')}
        </button>
        <span className="zoom-pill mono" title={t('Current horizontal zoom relative to full band')}>
          {zoomLabel}
        </span>
        {signalChanges.source !== 'none' && (
          <button
            type="button"
            className={'toggle-changes-btn' + (showChanges ? ' active' : '')}
            onClick={() => setShowChanges((v) => !v)}
            aria-pressed={showChanges}
            title={t('Highlight newly appeared and disappeared signals on spectrum and waterfall')}
          >
            {t('Changes')}: +{signalChanges.newCount} / −{signalChanges.missingCount}
          </button>
        )}
        <span className="muted" data-testid="spectrum-renderer-state">
          {t(mode)}
        </span>
      </div>
      {sweep && (
        <div
          className="spectrum-minimap"
          role="slider"
          aria-label={t('Full spectrum overview navigator')}
          aria-valuemin={full.low}
          aria-valuemax={full.high}
          aria-valuenow={Math.round((range.low + range.high) / 2)}
          title={t('Click or drag to pan the visible range across the entire spectrum')}
          onPointerDown={minimapDown}
          onPointerMove={minimapMove}
          onPointerUp={minimapUp}
          onPointerCancel={minimapUp}
        >
          <div
            className="spectrum-minimap-thumb"
            style={{ left: `${minimapLeft}%`, width: `${minimapWidth}%` }}
          />
          {showChanges &&
            signalChanges.changes.map((item) => (
              <span
                key={`mini-${item.kind}-${item.frequency_hz}`}
                className={
                  item.kind === 'new'
                    ? 'minimap-pin minimap-pin-new'
                    : 'minimap-pin minimap-pin-missing'
                }
                style={{ left: `${((item.frequency_hz - full.low) / fullSpan) * 100}%` }}
              />
            ))}
        </div>
      )}
      {showChanges && signalChanges.changes.length > 0 && (
        <div className="spectrum-changes-bar" aria-label={t('Detected signal changes')}>
          <span className="muted">
            {signalChanges.source === 'comparison'
              ? t('Vs baseline (≥{t} {u})', {
                  t: localNumber(signalChanges.threshold, 0),
                  u: signalChanges.unit,
                })
              : t('Vs buffer history (≥{t} {u})', {
                  t: localNumber(signalChanges.threshold, 0),
                  u: signalChanges.unit,
                })}
          </span>
          {signalChanges.changes.slice(0, 6).map((item) => (
            <button
              key={`chip-${item.kind}-${item.frequency_hz}`}
              type="button"
              className={item.kind === 'new' ? 'change-chip chip-new' : 'change-chip chip-missing'}
              title={t('Zoom to {freq} ({delta} {u})', {
                freq: hz(item.frequency_hz),
                delta: `${item.delta >= 0 ? '+' : ''}${localNumber(item.delta, 1)}`,
                u: item.unit,
              })}
              onClick={() => {
                focusFrequency(item.frequency_hz);
                onInspectFrequency?.(item.frequency_hz);
              }}
            >
              {item.kind === 'new' ? '▲' : '▼'} {hz(item.frequency_hz)}
            </button>
          ))}
        </div>
      )}
      {occupancy.bins.length > 0 && (
        <div className="occupancy-strip-wrap" data-testid="occupancy-strip">
          <div
            className="occupancy-strip"
            role="img"
            aria-label={t('Frequency occupancy across {n} recent passes', { n: occupancy.sweeps })}
            title={t('Signal presence ratio (%) across recent passes in the visible band')}
          >
            {occupancy.bins.map((pct, idx) => (
              <span
                key={idx}
                className="occupancy-cell"
                style={{
                  opacity: pct === 0 ? 0.08 : Math.max(0.22, pct / 100),
                  background:
                    pct >= 80
                      ? 'var(--good, #16a34a)'
                      : pct >= 35
                        ? 'var(--accent, #0ea5e9)'
                        : pct > 0
                          ? 'var(--warn, #f59e0b)'
                          : 'currentColor',
                }}
              />
            ))}
          </div>
          {occupancy.findings.length > 0 && (
            <div className="occupancy-findings-bar" aria-label={t('Active signal findings')}>
              <span className="muted">{t('Occupancy ({n} sw.)', { n: occupancy.sweeps })}:</span>
              {occupancy.findings.slice(0, 6).map((f) => (
                <button
                  key={`occ-${f.frequency_hz}`}
                  type="button"
                  className={'finding-chip finding-' + f.pattern}
                  title={t('Click to zoom and open dossier (BW {bw}, {ep} episodes)', {
                    bw: hz(f.bandwidth_hz),
                    ep: f.episodes,
                  })}
                  onClick={() => {
                    focusFrequency(f.frequency_hz);
                    onInspectFrequency?.(f.frequency_hz, f);
                  }}
                >
                  <span className="finding-occ">{f.occupancy_pct}%</span>
                  <span className="mono">{hz(f.frequency_hz)}</span>
                  <span className="finding-meta mono">
                    {hz(f.bandwidth_hz)}
                    {f.pattern === 'continuous'
                      ? ` · ${t('cont.')}`
                      : f.median_period_s != null
                        ? ` · Δt~${localNumber(f.median_period_s, 1)}s`
                        : ` · ${f.episodes}${t('ep')}`}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>
      )}
      <p className="spectrum-range mono">
        {hz(range.low)} — {hz(range.high)}
      </p>
      {drawn?.comparison?.compatible && (
        <div className="spectrum-legend" aria-label={t('Spectrum comparison legend')}>
          <span>
            <i className="legend-source" aria-hidden="true" />
            {t('Original sweep')}
          </span>
          <span>
            <i className="legend-p95" aria-hidden="true" />
            {t('Baseline P95')}
          </span>
          <span>
            <i className="legend-p50" aria-hidden="true" />
            {t('Baseline P50')}
          </span>
          {showChanges && (
            <>
              <span>
                <i className="legend-new" aria-hidden="true" />
                {t('New signal')}
              </span>
              <span>
                <i className="legend-missing" aria-hidden="true" />
                {t('Missing signal')}
              </span>
            </>
          )}
        </div>
      )}
      {outside && (
        <p className="spectrum-peak-warning" role="status">
          {t('Source peak is outside the displayed frequency range')} ·{' '}
          {hz(displayedSweep.peak.frequency_hz)}
        </p>
      )}
      <p className="spectrum-help">
        {t('View only · drag to pan, wheel or +/− to zoom, arrows to pan, Home to reset')}
        {onSelectPoint && <> · {t('Click a point or press Enter for the source peak')}</>}
      </p>
      {!!drawn?.coalescedSources && (
        <p className="spectrum-help" data-testid="spectrum-coalesced">
          {t('Combined {count} display updates. Original sweeps remain archived.', {
            count: drawn.coalescedSources,
          })}
        </p>
      )}
    </div>
  );
}
