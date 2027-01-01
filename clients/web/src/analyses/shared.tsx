import { useEffect, useRef, useState, type ComponentType, type ReactNode } from 'react';
import type { Api } from '../api';
import { getLocale } from '../i18n';
import { encodePathSegment } from '../wire';

export interface AnalysisProps {
  api: Api;
  sessionId: string;
  streamId?: string;
  /** The sweep selected in the archive view. */
  sweepId?: string;
}

export interface AnalysisTab {
  id: string;
  /** Capability flag from `/api/v1/capabilities`. */
  feature: string;
  title: () => string;
  Component: ComponentType<AnalysisProps>;
}

/** Module-local catalog keyed by the English text, so groups share no locale file. */
export function translator<K extends string>(ru: Record<K, string>) {
  return (text: K, values: Record<string, string | number> = {}): string =>
    (getLocale() === 'ru' ? ru[text] : text).replace(/\{(\w+)\}/g, (token, name: string) =>
      Object.hasOwn(values, name) ? String(values[name]) : token,
    );
}

export function analysisPath(sessionId: string, route: string): string {
  return `/sessions/${encodePathSegment(sessionId)}/${route}`;
}

export function exportArtifact(route: string, data: unknown) {
  const artifact = { format: `openradioinspector-${route}`, format_version: 1, data };
  const blob = new Blob([JSON.stringify(artifact, null, 2)], {
    type: 'application/json;charset=utf-8',
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `${route}.json`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

/** One request at a time; a newer request or unmounting discards the older answer. */
export function useAnalysis<T>() {
  const [result, setResult] = useState<T | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

  const reset = (message = '') => {
    pending.current?.abort();
    pending.current = null;
    setResult(null);
    setBusy(false);
    setError(message);
  };
  const run = async (load: (signal: AbortSignal) => Promise<T>) => {
    reset();
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    try {
      const value = await load(controller.signal);
      if (!controller.signal.aborted) setResult(value);
    } catch (cause) {
      if (!controller.signal.aborted)
        setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  };
  return { result, busy, error, run, reset };
}

export function Metric({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="storage-metric-card">
      <small>{label}</small>
      <strong className="mono">{value}</strong>
    </div>
  );
}
