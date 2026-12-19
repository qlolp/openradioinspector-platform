export { Spectrum } from './spectrum';
import { FrequencyCursor, hz } from './components';
import { localNumber, t } from './i18n';
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import type { DisplaySweep } from './types';
import { computePinchRange, panRange, zoomRange, type FrequencyRange } from './spectrum-view';
import { nearestSample, type SignalChange } from './signal-changes';
import { WaterfallRenderer } from './waterfall-renderer';

const WATERFALL_ROWS = 256;

function shortUtcTime(iso: string): string {
  const idx = iso.indexOf('T');
  if (idx < 0) return iso;
  return iso.slice(idx + 1, idx + 9);
}

function relativeSeconds(rowIso: string, newestIso: string): string {
  const a = Date.parse(rowIso);
  const b = Date.parse(newestIso);
  if (!Number.isFinite(a) || !Number.isFinite(b)) return '';
  const delta = Math.max(0, (b - a) / 1000);
  if (delta < 0.05) return '0s';
  if (delta < 60) return `−${delta.toFixed(1)}s`;
  return `−${Math.floor(delta / 60)}m${Math.round(delta % 60)}s`;
}

export function Waterfall({
  rows,
  band,
  viewRange,
  cursorHz,
  hoverHz,
  changes,
  showChanges = true,
  onViewChange,
  onHoverHz,
  onSelectCell,
}: {
  rows: DisplaySweep[];
  band?: FrequencyRange;
  viewRange?: FrequencyRange;
  cursorHz?: number | null;
  hoverHz?: number | null;
  changes?: SignalChange[];
  showChanges?: boolean;
  onViewChange?: (next: FrequencyRange) => void;
  onHoverHz?: (hz: number | null) => void;
  onSelectCell?: (sweep: DisplaySweep, frequencyHz: number) => void;
}) {
  const wrap = useRef<HTMLDivElement>(null),
    canvas = useRef<HTMLCanvasElement>(null),
    fallback = useRef<HTMLCanvasElement>(null),
    renderer = useRef<WaterfallRenderer | null>(null);
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
  const newest = rows.at(-1);
  const fullBand: FrequencyRange | undefined =
    band ??
    (newest && newest.frequencies_hz.length >= 2
      ? { low: newest.frequencies_hz[0], high: newest.frequencies_hz.at(-1)! }
      : undefined);
  const activeView = viewRange ?? fullBand;
  const stateRef = useRef({ fullBand, activeView, onViewChange, onHoverHz, onSelectCell });
  stateRef.current = { fullBand, activeView, onViewChange, onHoverHz, onSelectCell };
  const dragging = useRef<{
    id: number;
    x: number;
    y: number;
    moved: boolean;
    width: number;
    height: number;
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
  const [mode, setMode] = useState('Starting renderer');
  const [hoverRowAge, setHoverRowAge] = useState<number | null>(null);

  useEffect(() => {
    const element = canvas.current!;
    renderer.current = new WaterfallRenderer(element, fallback.current!, setMode, band);
    const lost = (event: Event) => {
      event.preventDefault();
      renderer.current?.lost(rowsRef.current);
    };
    const restored = () => {
      renderer.current?.restore();
      renderer.current?.update(rowsRef.current, stateRef.current.activeView);
    };
    element.addEventListener('webglcontextlost', lost);
    element.addEventListener('webglcontextrestored', restored);
    renderer.current.update(rowsRef.current, stateRef.current.activeView);
    return () => {
      element.removeEventListener('webglcontextlost', lost);
      element.removeEventListener('webglcontextrestored', restored);
      renderer.current?.dispose();
    };
  }, [band?.low, band?.high]);

  useEffect(() => {
    renderer.current?.update(rows, activeView);
  }, [rows]);

  useEffect(() => {
    renderer.current?.setView(activeView);
    if (!activeView || !rowsRef.current.length) return;
    const timer = setTimeout(() => {
      renderer.current?.reproject(rowsRef.current, activeView);
    }, 65);
    return () => clearTimeout(timer);
  }, [activeView?.low, activeView?.high]);

  useEffect(() => {
    const el = wrap.current;
    if (!el || !onViewChange) return;
    const wheel = (event: WheelEvent) => {
      const { fullBand: fb, activeView: av, onViewChange: cb } = stateRef.current;
      if (!fb || !av || !cb) return;
      event.preventDefault();
      const rect = el.getBoundingClientRect();
      const anchor = Math.max(
        0,
        Math.min(1, (event.clientX - rect.left) / Math.max(1, rect.width)),
      );
      const delta =
        event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? rect.height : 1);
      cb(zoomRange(av, fb, Math.exp(Math.max(-2, Math.min(2, delta * 0.0015))), anchor));
    };
    el.addEventListener('wheel', wheel, { passive: false });
    return () => el.removeEventListener('wheel', wheel);
  }, [Boolean(onViewChange)]);

  const pointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (
      (event.button !== 0 && event.pointerType !== 'touch') ||
      (!onViewChange && !onSelectCell) ||
      !activeView ||
      !fullBand
    )
      return;
    const rect = event.currentTarget.getBoundingClientRect();
    const width = Math.max(1, rect.width);
    pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (event.currentTarget.setPointerCapture) {
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        // Ignore synthetic JSDOM events without active pointer registration.
      }
    }
    if (pointers.current.size >= 2 && onViewChange) {
      wasMultiTouch.current = true;
      dragging.current = null;
      const [p1, p2] = [...pointers.current.values()];
      pinch.current = {
        startDist: Math.hypot(p2.x - p1.x, p2.y - p1.y),
        startMid: ((p1.x + p2.x) / 2 - rect.left) / width,
        startRange: activeView,
        left: rect.left,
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
      width,
      height: Math.max(1, rect.height),
      range: activeView,
    };
  };
  const pointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const { fullBand: fb, activeView: av, onViewChange: cb, onHoverHz: hoverCb } = stateRef.current;
    if (pointers.current.has(event.pointerId)) {
      pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    }
    if (pointers.current.size >= 2 && pinch.current && fb && cb) {
      const [p1, p2] = [...pointers.current.values()];
      const p = pinch.current;
      const currentDist = Math.hypot(p2.x - p1.x, p2.y - p1.y);
      const currentMid = ((p1.x + p2.x) / 2 - p.left) / p.width;
      cb(computePinchRange(p.startRange, fb, p.startDist, currentDist, p.startMid, currentMid));
      return;
    }
    if (dragging.current && dragging.current.id === event.pointerId) {
      const d = dragging.current;
      const dx = event.clientX - d.x;
      const dy = event.clientY - d.y;
      if (Math.hypot(dx, dy) > 4) d.moved = true;
      if (fb && cb) {
        cb(panRange(d.range, fb, (-dx / d.width) * (d.range.high - d.range.low)));
      }
    }
    if (av && rect.width > 0 && rect.height > 0) {
      const fx = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
      const fy = Math.max(0, Math.min(0.9999, (event.clientY - rect.top) / rect.height));
      hoverCb?.(av.low + fx * (av.high - av.low));
      setHoverRowAge(Math.floor(fy * WATERFALL_ROWS));
    }
  };
  const pointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    pointers.current.delete(event.pointerId);
    if (pointers.current.size < 2) pinch.current = null;
    if (event.currentTarget.hasPointerCapture?.(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    if (wasMultiTouch.current) {
      if (pointers.current.size === 0) {
        wasMultiTouch.current = false;
        dragging.current = null;
      }
      return;
    }
    const d = dragging.current;
    if (d?.id === event.pointerId) {
      if (!d.moved && event.type === 'pointerup' && stateRef.current.onSelectCell && activeView) {
        const rect = event.currentTarget.getBoundingClientRect();
        const fx = Math.max(0, Math.min(1, (event.clientX - rect.left) / Math.max(1, rect.width)));
        const fy = Math.max(
          0,
          Math.min(0.9999, (event.clientY - rect.top) / Math.max(1, rect.height)),
        );
        const age = Math.floor(fy * WATERFALL_ROWS);
        const targetRow =
          age >= 0 && age < rowsRef.current.length
            ? rowsRef.current[rowsRef.current.length - 1 - age]
            : rowsRef.current.at(-1);
        const freq = activeView.low + fx * (activeView.high - activeView.low);
        const sample = nearestSample(targetRow, freq);
        if (targetRow && sample) {
          stateRef.current.onSelectCell(targetRow, sample.frequency_hz);
        }
      }
      dragging.current = null;
    }
  };
  const pointerLeave = () => {
    if (!dragging.current) {
      onHoverHz?.(null);
      setHoverRowAge(null);
    }
  };

  const visibleChanges =
    showChanges && activeView && changes?.length
      ? changes.filter((c) => c.frequency_hz >= activeView.low && c.frequency_hz <= activeView.high)
      : [];

  const timeTicks = useMemo(() => {
    if (!rows.length || !newest) return [];
    const latestIso = newest.interval.ended_at;
    const ticks: { key: string; topPct: number; label: string }[] = [
      { key: 'top', topPct: 2, label: `${shortUtcTime(latestIso)} · 0s` },
    ];
    if (rows.length >= 6) {
      const midAge = Math.floor((rows.length - 1) / 2);
      const midRow = rows[rows.length - 1 - midAge];
      const topPct = Math.min(84, Math.max(14, (midAge / WATERFALL_ROWS) * 100));
      ticks.push({
        key: 'mid',
        topPct,
        label: relativeSeconds(midRow.interval.ended_at, latestIso),
      });
    }
    if (rows.length >= 2) {
      const oldestAge = Math.min(WATERFALL_ROWS - 1, rows.length - 1);
      const oldestRow = rows[rows.length - 1 - oldestAge];
      const topPct = Math.min(93, Math.max(24, (oldestAge / WATERFALL_ROWS) * 100));
      if (topPct - (ticks.at(-1)?.topPct ?? 0) >= 12) {
        ticks.push({
          key: 'old',
          topPct,
          label: `${shortUtcTime(oldestRow.interval.ended_at)} · ${relativeSeconds(oldestRow.interval.ended_at, latestIso)}`,
        });
      }
    }
    return ticks;
  }, [rows, newest]);

  const hoveredCell = useMemo(() => {
    if (hoverHz == null || hoverRowAge == null || !activeView || !newest) return undefined;
    if (hoverHz < activeView.low || hoverHz > activeView.high) return undefined;
    if (hoverRowAge < 0 || hoverRowAge >= rows.length) return undefined;
    const row = rows[rows.length - 1 - hoverRowAge];
    const sample = nearestSample(row, hoverHz);
    if (!sample) return undefined;
    return {
      row,
      sample,
      leftPct:
        ((sample.frequency_hz - activeView.low) / Math.max(1, activeView.high - activeView.low)) *
        100,
      topPct: Math.min(88, Math.max(6, (hoverRowAge / WATERFALL_ROWS) * 100)),
      rel: relativeSeconds(row.interval.ended_at, newest.interval.ended_at),
      timeText: shortUtcTime(row.interval.ended_at),
    };
  }, [hoverHz, hoverRowAge, activeView, rows, newest]);

  return (
    <div className="waterfall-wrap">
      <div
        ref={wrap}
        className={'waterfall' + (onViewChange || onSelectCell ? ' waterfall-interactive' : '')}
        role="img"
        aria-label={t('Waterfall, {count} committed rows, newest at top', { count: rows.length })}
        title={
          onViewChange
            ? t(
                'Waterfall: drag to pan, scroll wheel to zoom, click any flash to inspect signal dossier',
              )
            : t('Waterfall: newest measurements at the top')
        }
        onPointerDown={pointerDown}
        onPointerMove={pointerMove}
        onPointerUp={pointerUp}
        onPointerCancel={pointerUp}
        onPointerLeave={pointerLeave}
      >
        <canvas ref={canvas} hidden={!mode.startsWith('WebGL2')} />
        <canvas ref={fallback} hidden={mode.startsWith('WebGL2')} />
        {timeTicks.length > 0 && (
          <div className="waterfall-time-axis" aria-hidden="true">
            {timeTicks.map((tick) => (
              <span key={tick.key} style={{ top: `${tick.topPct}%` }}>
                {tick.label}
              </span>
            ))}
          </div>
        )}
        {activeView && visibleChanges.length > 0 && (
          <div className="waterfall-change-markers" aria-hidden="true">
            {visibleChanges.map((change) => {
              const pct =
                ((change.frequency_hz - activeView.low) /
                  Math.max(1, activeView.high - activeView.low)) *
                100;
              return (
                <span
                  key={`${change.kind}-${change.frequency_hz}`}
                  className={
                    change.kind === 'new'
                      ? 'waterfall-marker waterfall-marker-new'
                      : 'waterfall-marker waterfall-marker-missing'
                  }
                  style={{ left: `${pct}%` }}
                />
              );
            })}
          </div>
        )}
        {activeView && cursorHz != null && <FrequencyCursor hz={cursorHz} {...activeView} />}
        {activeView &&
          hoverHz != null &&
          hoverHz >= activeView.low &&
          hoverHz <= activeView.high && (
            <span
              className="hover-cursor"
              aria-hidden="true"
              style={{
                left: `${((hoverHz - activeView.low) / Math.max(1, activeView.high - activeView.low)) * 100}%`,
              }}
            />
          )}
        {hoveredCell && (
          <div
            className={
              'waterfall-tooltip' + (hoveredCell.leftPct > 66 ? ' waterfall-tooltip-left' : '')
            }
            aria-hidden="true"
            style={{ left: `${hoveredCell.leftPct}%`, top: `${hoveredCell.topPct}%` }}
          >
            <strong className="mono">{hz(hoveredCell.sample.frequency_hz)}</strong>
            <span className="mono">
              {localNumber(hoveredCell.sample.level, 1)} {hoveredCell.sample.unit}
            </span>
            <span className="mono muted">
              {hoveredCell.timeText} UTC ({hoveredCell.rel})
            </span>
          </div>
        )}
      </div>
      <div className="chart-caption">
        <span>
          {t('UTC ↓ · newest first · display buffer') + ' '}
          {rows.length}/256
        </span>
        <span data-testid="renderer-state">{t(mode)}</span>
      </div>
    </div>
  );
}
