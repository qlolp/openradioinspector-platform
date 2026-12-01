export { Spectrum } from './spectrum';
import { t } from './i18n';
import { useEffect, useRef, useState } from 'react';
import type { DisplaySweep } from './types';
import type { FrequencyRange } from './spectrum-view';
import { WaterfallRenderer } from './waterfall-renderer';

export function Waterfall({ rows, band }: { rows: DisplaySweep[]; band?: FrequencyRange }) {
  const canvas = useRef<HTMLCanvasElement>(null),
    fallback = useRef<HTMLCanvasElement>(null),
    renderer = useRef<WaterfallRenderer | null>(null);
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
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
      renderer.current?.update(rowsRef.current);
    };
    element.addEventListener('webglcontextlost', lost);
    element.addEventListener('webglcontextrestored', restored);
    renderer.current.update(rowsRef.current);
    return () => {
      element.removeEventListener('webglcontextlost', lost);
      element.removeEventListener('webglcontextrestored', restored);
      renderer.current?.dispose();
    };
  }, [band?.low, band?.high]);
  useEffect(() => {
    renderer.current?.update(rows);
  }, [rows]);
  return (
    <div className="waterfall-wrap">
      <div
        className="waterfall"
        role="img"
        aria-label={t('Waterfall, {count} committed rows, newest at top', { count: rows.length })}
      >
        <canvas ref={canvas} hidden={!mode.startsWith('WebGL2')} />
        <canvas ref={fallback} hidden={mode.startsWith('WebGL2')} />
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
