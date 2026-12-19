export { Spectrum } from './spectrum';
import { FrequencyCursor } from './components';
import { t } from './i18n';
import {
  useEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import type { DisplaySweep } from './types';
import { panRange, zoomRange, type FrequencyRange } from './spectrum-view';
import type { SignalChange } from './signal-changes';
import { WaterfallRenderer } from './waterfall-renderer';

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
  const stateRef = useRef({ fullBand, activeView, onViewChange, onHoverHz });
  stateRef.current = { fullBand, activeView, onViewChange, onHoverHz };
  const dragging = useRef<{ id: number; x: number; width: number; range: FrequencyRange } | null>(
    null,
  );
  const [mode, setMode] = useState('Starting renderer');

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
  }, [activeView?.low, activeView?.high]);

  useEffect(() => {
    const el = wrap.current;
    if (!el || !onViewChange) return;
    const wheel = (event: WheelEvent) => {
      const { fullBand: fb, activeView: av, onViewChange: cb } = stateRef.current;
      if (!fb || !av || !cb) return;
      event.preventDefault();
      const rect = el.getBoundingClientRect();
      const anchor = Math.max(0, Math.min(1, (event.clientX - rect.left) / Math.max(1, rect.width)));
      const delta =
        event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? rect.height : 1);
      cb(zoomRange(av, fb, Math.exp(Math.max(-2, Math.min(2, delta * 0.0015))), anchor));
    };
    el.addEventListener('wheel', wheel, { passive: false });
    return () => el.removeEventListener('wheel', wheel);
  }, [Boolean(onViewChange)]);

  const pointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || !onViewChange || !activeView || !fullBand) return;
    const rect = event.currentTarget.getBoundingClientRect();
    dragging.current = {
      id: event.pointerId,
      x: event.clientX,
      width: Math.max(1, rect.width),
      range: activeView,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
  };
  const pointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const { fullBand: fb, activeView: av, onViewChange: cb, onHoverHz: hoverCb } = stateRef.current;
    if (dragging.current && dragging.current.id === event.pointerId && fb && cb) {
      const d = dragging.current;
      const dx = event.clientX - d.x;
      cb(panRange(d.range, fb, (-dx / d.width) * (d.range.high - d.range.low)));
    }
    if (hoverCb && av && rect.width > 0) {
      const f = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
      hoverCb(av.low + f * (av.high - av.low));
    }
  };
  const pointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (dragging.current?.id === event.pointerId) {
      dragging.current = null;
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId);
      }
    }
  };
  const pointerLeave = () => {
    if (!dragging.current) onHoverHz?.(null);
  };

  const visibleChanges =
    showChanges && activeView && changes?.length
      ? changes.filter((c) => c.frequency_hz >= activeView.low && c.frequency_hz <= activeView.high)
      : [];

  return (
    <div className="waterfall-wrap">
      <div
        ref={wrap}
        className={'waterfall' + (onViewChange ? ' waterfall-interactive' : '')}
        role="img"
        aria-label={t('Waterfall, {count} committed rows, newest at top', { count: rows.length })}
        title={
          onViewChange
            ? t('Waterfall: drag to pan, scroll wheel to zoom in sync with spectrum')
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
        {activeView && hoverHz != null && hoverHz >= activeView.low && hoverHz <= activeView.high && (
          <span
            className="hover-cursor"
            aria-hidden="true"
            style={{
              left: `${((hoverHz - activeView.low) / Math.max(1, activeView.high - activeView.low)) * 100}%`,
            }}
          />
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
