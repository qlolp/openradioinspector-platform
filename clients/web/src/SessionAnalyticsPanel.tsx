import { useCallback, useEffect, useState } from 'react';
import { availableAnalysisTabs } from './analyses/registry';
import type { Api } from './api';
import { Panel, hz, utc } from './components';
import { localNumber, t } from './i18n';
import { encodePathSegment } from './wire';

export interface CompactionEstimate {
  sampled_sweeps: number;
  unique_grids: number;
  unique_settings: number;
  raw_json_bytes: number;
  compact_binary_bytes: number;
  compression_ratio: number;
}

export interface StorageTelemetryResponse {
  database_bytes: number;
  wal_bytes: number;
  total_disk_bytes: number;
  max_database_bytes: number | null;
  sweeps_total: number;
  events_total: number;
  compaction_estimate: CompactionEstimate;
  wal_bytes_before?: number;
  wal_bytes_after?: number;
  reclaimed_wal_bytes?: number;
}

export interface SessionJournalEnvelope {
  source: {
    session_id: string;
    stream_id: string;
    sweeps: number;
    events: number;
    record_sha256: string;
    journal_sha256: string;
  };
  max_gap_seconds: number | null;
  journal: {
    conditions: {
      duration_seconds: number;
      sweeps: number;
      median_cycle_seconds: number | null;
      break_threshold_seconds: number | null;
      events: number;
    };
    breaks: {
      count: number;
      total_seconds: number;
      share: number;
      largest: {
        from: string;
        until: string;
        seconds: number;
      }[];
    };
  };
}

export interface RelativePeriodEnvelope {
  source: {
    session_id: string;
    stream_id: string;
    sweeps: number;
    record_sha256: string;
  };
  window_points: number;
  margin_db: number;
  relative: {
    method: string;
    registered: {
      exceeding_samples: number;
      samples: number;
    };
    conditions: {
      sweeps: number;
      runs: number;
    };
  };
}

export interface MaskPeriodEnvelope {
  source: {
    session_id: string;
    stream_id: string;
    sweeps: number;
    record_sha256: string;
    mask_sha256: string;
  };
  mask: {
    name: string;
  };
  period: {
    method: string;
    registered: {
      exceeding_samples: number;
      samples: number;
    };
    conditions: {
      sweeps: number;
      runs: number;
    };
  };
}

export interface PeriodConclusionEnvelope {
  source: {
    session_id: string;
    stream_id: string;
    sweeps: number;
    record_sha256: string;
  };
  threshold_dbm: number;
  durations_seconds: number[];
  conclusion: {
    conditions: {
      started_at: string;
      ended_at: string;
      duration_seconds: number;
      sweeps: number;
      runs: number;
    };
    registered: {
      threshold_dbm: number;
      exceeding_samples: number;
      samples: number;
      runs_with_exceedance: number;
    };
    peak: {
      level: number;
      frequency_hz: number;
      sweep_id: string;
      run: number;
    };
    between_sweeps: {
      count: number;
      total_seconds: number;
    };
  };
}

export function formatByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${localNumber(bytes / 1024, 1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${localNumber(bytes / (1024 * 1024), 2)} MB`;
  return `${localNumber(bytes / (1024 * 1024 * 1024), 2)} GB`;
}

function portableArtifact(format: string, data: unknown) {
  return { format, format_version: 1, data };
}

function downloadJsonFile(filename: string, payload: unknown) {
  const blob = new Blob([JSON.stringify(payload, null, 2)], {
    type: 'application/json;charset=utf-8',
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

export function StorageOptimizerCard({ api, autoLoad = false }: { api: Api; autoLoad?: boolean }) {
  const [telemetry, setTelemetry] = useState<StorageTelemetryResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [optimizing, setOptimizing] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  const loadTelemetry = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError('');
      try {
        const data = await api.get<StorageTelemetryResponse>('/archive/storage-telemetry', signal);
        if (!signal?.aborted) {
          setTelemetry(data);
        }
      } catch (cause) {
        if (!signal?.aborted) {
          setError(cause instanceof Error ? cause.message : 'Unavailable');
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [api],
  );

  useEffect(() => {
    if (!autoLoad) return;
    const controller = new AbortController();
    void loadTelemetry(controller.signal);
    return () => controller.abort();
  }, [autoLoad, loadTelemetry]);

  const runOptimize = async () => {
    setOptimizing(true);
    setError('');
    setNotice('');
    try {
      const data = await api.post<StorageTelemetryResponse>('/archive/optimize', {});
      setTelemetry(data);
      setNotice(
        t('Reclaimed {bytes} from WAL journal (before: {before}, after: {after}).', {
          bytes: formatByteSize(data.reclaimed_wal_bytes ?? 0),
          before: formatByteSize(data.wal_bytes_before ?? 0),
          after: formatByteSize(data.wal_bytes_after ?? data.wal_bytes),
        }),
      );
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Unavailable');
    } finally {
      setOptimizing(false);
    }
  };

  const est = telemetry?.compaction_estimate;

  return (
    <Panel
      title={t('Storage & database')}
      eyebrow={t('SQLITE WAL + SIGNALVAULT')}
      aside={
        <div className="actions">
          <button
            type="button"
            className="text-button"
            disabled={loading || optimizing}
            onClick={() => void loadTelemetry()}
          >
            {t('Refresh telemetry')}
          </button>
          <button
            type="button"
            className="primary"
            disabled={optimizing}
            data-testid="optimize-storage-btn"
            onClick={() => void runOptimize()}
          >
            {optimizing ? t('Optimizing...') : t('Optimize WAL & reclaim disk')}
          </button>
        </div>
      }
    >
      {error && <p className="error-text">{error}</p>}
      {notice && (
        <p className="muted" data-testid="optimize-storage-notice">
          {notice}
        </p>
      )}
      {telemetry && (
        <>
          <div className="storage-optimizer-grid" data-testid="storage-telemetry-grid">
            <div className="storage-metric-card">
              <small>{t('Main database')}</small>
              <strong className="mono">{formatByteSize(telemetry.database_bytes)}</strong>
            </div>
            <div className="storage-metric-card">
              <small>{t('WAL journal')}</small>
              <strong className="mono">{formatByteSize(telemetry.wal_bytes)}</strong>
            </div>
            <div className="storage-metric-card">
              <small>{t('Total on disk')}</small>
              <strong className="mono">{formatByteSize(telemetry.total_disk_bytes)}</strong>
            </div>
            <div className="storage-metric-card">
              <small>{t('SignalVault ratio')}</small>
              <strong className="mono">
                {est ? `${localNumber(est.compression_ratio, 2)}×` : '—'}
              </strong>
            </div>
            <div className="storage-metric-card">
              <small>{t('Sweeps / events')}</small>
              <strong className="mono">
                {telemetry.sweeps_total} / {telemetry.events_total}
              </strong>
            </div>
          </div>
          {est && est.sampled_sweeps > 0 && (
            <p className="muted">
              {t(
                'Sampled {sweeps} sweeps ({grids} unique grids): {raw} JSON → {compact} lossless binary.',
                {
                  sweeps: est.sampled_sweeps,
                  grids: est.unique_grids,
                  raw: formatByteSize(est.raw_json_bytes),
                  compact: formatByteSize(est.compact_binary_bytes),
                },
              )}
            </p>
          )}
        </>
      )}
    </Panel>
  );
}

export function SessionAnalyticsPanel({
  api,
  sessionId,
  streamId,
  sweepId,
  features,
  defaultThresholdDbm = -85,
}: {
  api: Api;
  sessionId?: string;
  streamId?: string;
  sweepId?: string;
  features?: Record<string, unknown>;
  defaultThresholdDbm?: number;
}) {
  const [tab, setTab] = useState<string>('journal');
  const [maxGapInput, setMaxGapInput] = useState('');
  const [thresholdInput, setThresholdInput] = useState(() => String(defaultThresholdDbm));
  const [durationsInput, setDurationsInput] = useState('1, 5, 30');
  const [windowInput, setWindowInput] = useState('21');
  const [marginInput, setMarginInput] = useState('6');
  const [maskInput, setMaskInput] = useState(
    JSON.stringify(
      {
        format: 'openradioinspector-spectral-mask',
        format_version: 1,
        name: 'Lab',
        frequency_unit: 'Hz',
        level_unit: 'dBm',
        interpolation: 'linear_dbm',
        vertices: [
          { frequency_hz: 100_000_000, limit_dbm: -90 },
          { frequency_hz: 100_200_000, limit_dbm: -80 },
        ],
      },
      null,
      2,
    ),
  );
  const [journalData, setJournalData] = useState<SessionJournalEnvelope | null>(null);
  const [periodData, setPeriodData] = useState<PeriodConclusionEnvelope | null>(null);
  const [relativeData, setRelativeData] = useState<RelativePeriodEnvelope | null>(null);
  const [maskData, setMaskData] = useState<MaskPeriodEnvelope | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    setJournalData(null);
    setPeriodData(null);
    setRelativeData(null);
    setMaskData(null);
    setError('');
  }, [sessionId, streamId]);

  const computeJournal = async () => {
    if (!sessionId) return;
    setBusy(true);
    setError('');
    try {
      const gap = maxGapInput.trim() ? Number(maxGapInput.trim()) : null;
      const body: Record<string, unknown> = {
        stream_id: streamId ?? null,
      };
      if (gap != null && Number.isFinite(gap) && gap > 0) {
        body.max_gap_seconds = gap;
      }
      const res = await api.post<SessionJournalEnvelope>(
        '/sessions/' + encodePathSegment(sessionId) + '/session-journal',
        body,
      );
      setJournalData(res);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Unavailable');
    } finally {
      setBusy(false);
    }
  };

  const computePeriod = async () => {
    if (!sessionId) return;
    setBusy(true);
    setError('');
    try {
      const thr = Number(thresholdInput);
      const durations = durationsInput
        .split(',')
        .map((part) => Number(part.trim()))
        .filter((val) => Number.isFinite(val) && val > 0);
      const res = await api.post<PeriodConclusionEnvelope>(
        '/sessions/' + encodePathSegment(sessionId) + '/period-conclusion',
        {
          stream_id: streamId ?? null,
          threshold_dbm: Number.isFinite(thr) ? thr : -85,
          durations_seconds: durations.length ? durations : [1, 5, 30],
        },
      );
      setPeriodData(res);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Unavailable');
    } finally {
      setBusy(false);
    }
  };

  const computeRelative = async () => {
    if (!sessionId) return;
    setBusy(true);
    setError('');
    try {
      const windowPoints = Number(windowInput);
      const marginDb = Number(marginInput);
      const res = await api.post<RelativePeriodEnvelope>(
        '/sessions/' + encodePathSegment(sessionId) + '/relative-period',
        {
          stream_id: streamId ?? null,
          window_points: Number.isFinite(windowPoints) ? windowPoints : 21,
          margin_db: Number.isFinite(marginDb) ? marginDb : 6,
        },
      );
      setRelativeData(res);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Unavailable');
    } finally {
      setBusy(false);
    }
  };

  const computeMask = async () => {
    if (!sessionId) return;
    setBusy(true);
    setError('');
    try {
      const mask = JSON.parse(maskInput) as unknown;
      const res = await api.post<MaskPeriodEnvelope>(
        '/sessions/' + encodePathSegment(sessionId) + '/mask-period',
        {
          stream_id: streamId ?? null,
          mask,
        },
      );
      setMaskData(res);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Unavailable');
    } finally {
      setBusy(false);
    }
  };

  const extraTabs = availableAnalysisTabs(features);
  const extra = extraTabs.find((item) => item.id === tab);

  return (
    <Panel title={t('Session analytics & continuity')} eyebrow={t('JOURNAL · PERIOD CONCLUSION')}>
      <div className="analytics-tabs">
        <button
          type="button"
          aria-pressed={tab === 'journal'}
          onClick={() => {
            setTab('journal');
            setError('');
          }}
        >
          {t('Continuity journal')}
        </button>
        <button
          type="button"
          aria-pressed={tab === 'period'}
          onClick={() => {
            setTab('period');
            setError('');
          }}
        >
          {t('Period conclusion')}
        </button>
        <button
          type="button"
          aria-pressed={tab === 'relative'}
          onClick={() => {
            setTab('relative');
            setError('');
          }}
        >
          {t('Relative threshold')}
        </button>
        <button
          type="button"
          aria-pressed={tab === 'mask'}
          onClick={() => {
            setTab('mask');
            setError('');
          }}
        >
          {t('Spectral mask')}
        </button>
        {extraTabs.map((item) => (
          <button
            key={item.id}
            type="button"
            aria-pressed={tab === item.id}
            onClick={() => {
              setTab(item.id);
              setError('');
            }}
          >
            {item.title()}
          </button>
        ))}
      </div>

      {!sessionId ? (
        <p className="muted">
          {t(
            'Select a session with recorded sweeps to run archive continuity and period analytics.',
          )}
        </p>
      ) : extra ? (
        <extra.Component
          key={JSON.stringify([extra.id, sessionId, streamId, sweepId])}
          api={api}
          sessionId={sessionId}
          streamId={streamId}
          sweepId={sweepId}
        />
      ) : tab === 'journal' ? (
        <div>
          <div className="analytics-inline-form">
            <label>
              {t('Max gap (s, optional)')}
              <input
                type="number"
                min={0.1}
                step="0.1"
                placeholder={t('Auto (3× median)')}
                value={maxGapInput}
                onChange={(e) => setMaxGapInput(e.target.value)}
              />
            </label>
            <button
              type="button"
              className="primary"
              disabled={busy}
              data-testid="compute-journal-btn"
              onClick={() => void computeJournal()}
            >
              {t('Compute journal')}
            </button>
            {journalData && (
              <button
                type="button"
                onClick={() => downloadJsonFile(`session-journal-${sessionId}.json`, journalData)}
              >
                {t('Export JSON')}
              </button>
            )}
          </div>
          {error && <p className="error-text">{error}</p>}
          {journalData && (
            <div data-testid="journal-results">
              <div className="analytics-summary-grid">
                <div className="storage-metric-card">
                  <small>{t('Sweeps / events')}</small>
                  <strong className="mono">
                    {journalData.journal.conditions.sweeps} /{' '}
                    {journalData.journal.conditions.events}
                  </strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Median cycle')}</small>
                  <strong className="mono">
                    {journalData.journal.conditions.median_cycle_seconds != null
                      ? `${localNumber(journalData.journal.conditions.median_cycle_seconds, 2)} s`
                      : '—'}
                  </strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Recording breaks')}</small>
                  <strong className="mono">{journalData.journal.breaks.count}</strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Break share')}</small>
                  <strong className="mono">
                    {localNumber(journalData.journal.breaks.share * 100, 1)}%
                  </strong>
                </div>
              </div>
              {journalData.journal.breaks.largest.length > 0 && (
                <ul className="marks">
                  {journalData.journal.breaks.largest.map((brk, i) => (
                    <li key={`${brk.from}-${i}`} className="mono">
                      {utc(brk.from)} → {utc(brk.until)} ({localNumber(brk.seconds, 2)} s)
                    </li>
                  ))}
                </ul>
              )}
              <div className="analytics-sha-row mono">
                <div>
                  {t('Journal SHA-256')}: {journalData.source.journal_sha256}
                </div>
                <div>
                  {t('Record SHA-256')}: {journalData.source.record_sha256}
                </div>
              </div>
            </div>
          )}
        </div>
      ) : tab === 'period' ? (
        <div>
          <div className="analytics-inline-form">
            <label>
              {t('Threshold (dBm)')}
              <input
                type="number"
                step="0.5"
                value={thresholdInput}
                onChange={(e) => setThresholdInput(e.target.value)}
              />
            </label>
            <label>
              {t('Hold durations (s)')}
              <input
                type="text"
                value={durationsInput}
                onChange={(e) => setDurationsInput(e.target.value)}
              />
            </label>
            <button
              type="button"
              className="primary"
              disabled={busy}
              data-testid="compute-period-btn"
              onClick={() => void computePeriod()}
            >
              {t('Compute conclusion')}
            </button>
            {periodData && (
              <button
                type="button"
                onClick={() => downloadJsonFile(`period-conclusion-${sessionId}.json`, periodData)}
              >
                {t('Export JSON')}
              </button>
            )}
          </div>
          {error && <p className="error-text">{error}</p>}
          {periodData && (
            <div data-testid="period-results">
              <div className="analytics-summary-grid">
                <div className="storage-metric-card">
                  <small>{t('Constant-grid runs')}</small>
                  <strong className="mono">
                    {periodData.conclusion.conditions.runs} ({periodData.source.sweeps})
                  </strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Exceeding samples')}</small>
                  <strong className="mono">
                    {periodData.conclusion.registered.exceeding_samples} /{' '}
                    {periodData.conclusion.registered.samples}
                  </strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Period peak')}</small>
                  <strong className="mono">
                    {localNumber(periodData.conclusion.peak.level, 1)} dBm ·{' '}
                    {hz(periodData.conclusion.peak.frequency_hz)}
                  </strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Inter-sweep idle')}</small>
                  <strong className="mono">
                    {localNumber(periodData.conclusion.between_sweeps.total_seconds, 1)} s
                  </strong>
                </div>
              </div>
              <div className="analytics-sha-row mono">
                {t('Record SHA-256')}: {periodData.source.record_sha256}
              </div>
            </div>
          )}
        </div>
      ) : tab === 'relative' ? (
        <div>
          <div className="analytics-inline-form">
            <label>
              {t('Window points')}
              <input
                type="number"
                min={3}
                max={101}
                step={2}
                value={windowInput}
                onChange={(e) => setWindowInput(e.target.value)}
              />
            </label>
            <label>
              {t('Margin (dB)')}
              <input
                type="number"
                min={0}
                max={120}
                step="0.5"
                value={marginInput}
                onChange={(e) => setMarginInput(e.target.value)}
              />
            </label>
            <button
              type="button"
              className="primary"
              disabled={busy}
              data-testid="compute-relative-btn"
              onClick={() => void computeRelative()}
            >
              {t('Compute relative period')}
            </button>
            {relativeData && (
              <button
                type="button"
                onClick={() =>
                  downloadJsonFile(
                    `relative-period-${sessionId}.json`,
                    portableArtifact('openradioinspector-relative-threshold', relativeData),
                  )
                }
              >
                {t('Export JSON')}
              </button>
            )}
          </div>
          {error && <p className="error-text">{error}</p>}
          {relativeData && (
            <div data-testid="relative-results">
              <div className="analytics-summary-grid">
                <div className="storage-metric-card">
                  <small>{t('Sweeps in period')}</small>
                  <strong className="mono">{relativeData.relative.conditions.sweeps}</strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Exceeding bins')}</small>
                  <strong className="mono">
                    {relativeData.relative.registered.exceeding_samples} /{' '}
                    {relativeData.relative.registered.samples}
                  </strong>
                </div>
              </div>
              <div className="analytics-sha-row mono">
                {t('Record SHA-256')}: {relativeData.source.record_sha256}
              </div>
            </div>
          )}
        </div>
      ) : (
        <div>
          <div className="analytics-inline-form">
            <label>
              {t('Mask JSON')}
              <textarea rows={8} value={maskInput} onChange={(e) => setMaskInput(e.target.value)} />
            </label>
            <button
              type="button"
              className="primary"
              disabled={busy}
              data-testid="compute-mask-btn"
              onClick={() => void computeMask()}
            >
              {t('Compute mask period')}
            </button>
            {maskData && (
              <button
                type="button"
                onClick={() =>
                  downloadJsonFile(
                    `mask-period-${sessionId}.json`,
                    portableArtifact('openradioinspector-mask-period', maskData),
                  )
                }
              >
                {t('Export JSON')}
              </button>
            )}
          </div>
          {error && <p className="error-text">{error}</p>}
          {maskData && (
            <div data-testid="mask-results">
              <div className="analytics-summary-grid">
                <div className="storage-metric-card">
                  <small>{t('Sweeps in period')}</small>
                  <strong className="mono">{maskData.period.conditions.sweeps}</strong>
                </div>
                <div className="storage-metric-card">
                  <small>{t('Exceeding bins')}</small>
                  <strong className="mono">
                    {maskData.period.registered.exceeding_samples} /{' '}
                    {maskData.period.registered.samples}
                  </strong>
                </div>
              </div>
              <div className="analytics-sha-row mono">
                {t('Record SHA-256')}: {maskData.source.record_sha256}
              </div>
            </div>
          )}
        </div>
      )}
    </Panel>
  );
}
