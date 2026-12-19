import { useEffect, useMemo, useState } from 'react';
import type { Api } from './api';
import { Panel, hz, utc } from './components';
import { localNumber, t } from './i18n';
import { nearestSample } from './signal-changes';
import {
  classifyDossierPattern,
  estimateNoiseThreshold,
  type CandidateDossierEnvelope,
  type SignalActivitySummary,
  type SignalPatternKind,
} from './signal-stats';
import type { DisplaySweep } from './types';
import { encodePathSegment } from './wire';

function patternBadgeText(kind: SignalPatternKind, periodSeconds: number | null): string {
  switch (kind) {
    case 'continuous':
      return t('Continuous carrier');
    case 'periodic':
      return periodSeconds != null
        ? t('Periodic · T ≈ {s}s', { s: localNumber(periodSeconds, 1) })
        : t('Periodic signal');
    case 'quasi_periodic':
      return periodSeconds != null
        ? t('Quasi-periodic · Δt ≈ {s}s', { s: localNumber(periodSeconds, 1) })
        : t('Quasi-periodic');
    case 'transient':
      return t('Single flash');
    case 'bursty':
      return periodSeconds != null
        ? t('Bursty · Δt ≈ {s}s', { s: localNumber(periodSeconds, 1) })
        : t('Bursty / intermittent');
    case 'below_threshold':
      return t('Below threshold');
  }
}

export function CandidateDossierPanel({
  api,
  sessionId,
  streamId,
  sweep,
  frequencyHz,
  bufferFinding,
  dossierSupported,
  onSelectSweepId,
  onClose,
}: {
  api: Api;
  sessionId?: string;
  streamId?: string;
  sweep?: DisplaySweep;
  frequencyHz: number;
  bufferFinding?: SignalActivitySummary;
  dossierSupported: boolean;
  onSelectSweepId?: (sweepId: string) => void;
  onClose: () => void;
}) {
  const gridSample = useMemo(() => nearestSample(sweep, frequencyHz), [sweep, frequencyHz]);
  const resolvedHz = gridSample?.frequency_hz ?? frequencyHz;
  const isDbm = (sweep?.level_unit ?? 'dBm') === 'dBm';
  const defaultThreshold = useMemo(() => estimateNoiseThreshold(sweep), [sweep?.id]);
  const [thresholdInput, setThresholdInput] = useState<string>(() => String(defaultThreshold));
  const [appliedThreshold, setAppliedThreshold] = useState<number>(() => defaultThreshold);
  const [result, setResult] = useState<CandidateDossierEnvelope | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    const nextThr = estimateNoiseThreshold(sweep);
    setThresholdInput(String(nextThr));
    setAppliedThreshold(nextThr);
  }, [resolvedHz, sessionId, streamId]);

  useEffect(() => {
    setResult(null);
    setError('');
    if (!dossierSupported || !isDbm || !sessionId || !Number.isSafeInteger(resolvedHz)) {
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    void api
      .post<CandidateDossierEnvelope>(
        '/sessions/' + encodePathSegment(sessionId) + '/candidate-dossier',
        {
          stream_id: streamId ?? null,
          frequency_hz: resolvedHz,
          threshold_dbm: appliedThreshold,
        },
        controller.signal,
      )
      .then((envelope) => {
        if (!controller.signal.aborted) {
          setResult(envelope);
          setLoading(false);
        }
      })
      .catch((cause) => {
        if (!controller.signal.aborted) {
          setError(cause instanceof Error ? cause.message : 'Unavailable');
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [api, dossierSupported, isDbm, sessionId, streamId, resolvedHz, appliedThreshold]);

  const dossier = result?.dossier;
  const classified = useMemo(
    () =>
      dossier
        ? classifyDossierPattern(dossier)
        : bufferFinding
          ? { kind: bufferFinding.pattern, periodSeconds: bufferFinding.median_period_s }
          : null,
    [dossier, bufferFinding],
  );

  const maxEpisodeWidth = useMemo(() => {
    if (!dossier?.episodes.list.length) return null;
    let best = dossier.episodes.list[0].width;
    for (const ep of dossier.episodes.list) {
      if (
        ep.width.max_hz - ep.width.min_hz > best.max_hz - best.min_hz ||
        ep.width.bins > best.bins
      ) {
        best = ep.width;
      }
    }
    return best;
  }, [dossier]);

  const occupancyPct = dossier
    ? Math.round(dossier.episodes.share * 1000) / 10
    : (bufferFinding?.occupancy_pct ?? 0);

  const downloadDossier = () => {
    if (!result) return;
    const blob = new Blob([JSON.stringify(result, null, 2) + '\n'], {
      type: 'application/json',
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `candidate-dossier-${resolvedHz}Hz.json`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <Panel
      className="candidate-dossier-panel"
      title={t('Signal dossier & recurrence')}
      eyebrow={t('ARCHIVE + BUFFER TELEMETRY')}
      aside={
        <div className="actions">
          {classified && (
            <span
              className={
                'badge ' +
                (classified.kind === 'periodic' || classified.kind === 'quasi_periodic'
                  ? 'warn'
                  : classified.kind === 'continuous'
                    ? 'good'
                    : '')
              }
              data-testid="dossier-pattern-badge"
            >
              {patternBadgeText(classified.kind, classified.periodSeconds)}
            </span>
          )}
          <button type="button" onClick={onClose}>
            {t('Close')}
          </button>
        </div>
      }
    >
      <div className="dossier-header">
        <div>
          <strong className="event-frequency mono">{hz(resolvedHz)}</strong>
          {gridSample && (
            <span className="mono muted">
              {' · '}
              {t('Current')}: {localNumber(gridSample.level, 1)} {gridSample.unit}
            </span>
          )}
        </div>
        {isDbm && dossierSupported && sessionId && (
          <form
            className="dossier-threshold-form"
            onSubmit={(event) => {
              event.preventDefault();
              const parsed = Number(thresholdInput);
              if (Number.isFinite(parsed)) setAppliedThreshold(parsed);
            }}
          >
            <label className="inline-label">
              {t('Threshold (dBm)')}
              <input
                type="number"
                step="0.5"
                min="-160"
                max="30"
                value={thresholdInput}
                onChange={(e) => setThresholdInput(e.target.value)}
              />
            </label>
            <button type="submit" disabled={loading}>
              {loading ? t('Calculating…') : t('Recalculate')}
            </button>
            {result && (
              <button type="button" onClick={downloadDossier}>
                {t('Export JSON')}
              </button>
            )}
          </form>
        )}
      </div>

      <div className="dossier-occupancy-meter" aria-label={t('Signal presence ratio')}>
        <div className="dossier-occupancy-bar">
          <div
            className="dossier-occupancy-fill"
            style={{ width: `${Math.max(0, Math.min(100, occupancyPct))}%` }}
          />
        </div>
        <span className="mono">
          {t('Presence')}: <strong>{localNumber(occupancyPct, 1)}%</strong>
          {dossier && (
            <>
              {' '}
              ({dossier.levels?.exceeding_sweeps ?? 0}/{dossier.conditions.covering_sweeps}{' '}
              {t('passes')} · {localNumber(dossier.episodes.total_seconds, 1)}s /{' '}
              {localNumber(dossier.conditions.duration_seconds, 1)}s)
            </>
          )}
          {!dossier && bufferFinding && (
            <>
              {' '}
              ({bufferFinding.hits}/{bufferFinding.total} {t('passes')})
            </>
          )}
        </span>
      </div>

      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}

      {dossier ? (
        <>
          <dl className="status-list dossier-grid">
            <div>
              <dt>{t('Bandwidth above threshold')}</dt>
              <dd className="mono">
                {maxEpisodeWidth
                  ? `${hz(Math.max(0, maxEpisodeWidth.max_hz - maxEpisodeWidth.min_hz))} (${maxEpisodeWidth.bins} ${t('bins')}${maxEpisodeWidth.reaches_edge ? ' · ' + t('edge') : ''})`
                  : '—'}
              </dd>
            </div>
            <div>
              <dt>{t('Episodes & duration')}</dt>
              <dd className="mono">
                {dossier.episodes.count} {t('ep.')} ·{' '}
                {localNumber(dossier.episodes.total_seconds, 1)}s{' '}
                {dossier.episodes.single_sweep > 0 &&
                  `(${dossier.episodes.single_sweep} ${t('single-sweep')})`}
              </dd>
            </div>
            <div>
              <dt>{t('Repetition regularity')}</dt>
              <dd className="mono">
                {dossier.schedule
                  ? `Δt ≈ ${localNumber(dossier.schedule.median_seconds, 1)}s (${localNumber(dossier.schedule.min_seconds, 1)}–${localNumber(dossier.schedule.max_seconds, 1)}s · ${dossier.schedule.intervals - dossier.schedule.irregular}/${dossier.schedule.intervals} ±${dossier.schedule.tolerance_percent}%)`
                  : dossier.episodes.count > 1
                    ? t('Insufficient unbroken intervals')
                    : t('Single episode')}
              </dd>
            </div>
            <div>
              <dt>{t('Peak / median level')}</dt>
              <dd className="mono">
                {dossier.levels
                  ? `${localNumber(dossier.levels.max, 1)} / ${localNumber(dossier.levels.median, 1)} dBm`
                  : t('No exceedance')}
              </dd>
            </div>
            <div>
              <dt>{t('Sampling cadence')}</dt>
              <dd className="mono">
                {dossier.conditions.median_cycle_seconds != null
                  ? `${localNumber(dossier.conditions.median_cycle_seconds, 2)}s / ${t('pass')}`
                  : '—'}
              </dd>
            </div>
            <div>
              <dt>{t('Continuity breaks')}</dt>
              <dd className="mono">{dossier.conditions.breaks}</dd>
            </div>
          </dl>

          {dossier.episodes.list.length > 0 && (
            <details className="dossier-episodes">
              <summary>
                {t('Recorded episodes')} ({dossier.episodes.list.length})
              </summary>
              <div className="dossier-episode-list">
                {dossier.episodes.list.slice(0, 8).map((ep, idx) => (
                  <div key={`${ep.first_sweep_id}-${idx}`} className="dossier-episode-row mono">
                    <span>
                      #{idx + 1} · {utc(ep.from)} → {utc(ep.until)} ({localNumber(ep.seconds, 1)}s,{' '}
                      {ep.sweeps} {t('sw.')})
                    </span>
                    <span>
                      {localNumber(ep.max_level, 1)} dBm ·{' '}
                      {hz(Math.max(0, ep.width.max_hz - ep.width.min_hz))} ({ep.width.bins}{' '}
                      {t('bins')})
                    </span>
                    {onSelectSweepId && (
                      <button type="button" onClick={() => onSelectSweepId(ep.peak_sweep_id)}>
                        {t('Open peak sweep')}
                      </button>
                    )}
                  </div>
                ))}
              </div>
            </details>
          )}
        </>
      ) : (
        bufferFinding && (
          <dl className="status-list dossier-grid">
            <div>
              <dt>{t('Estimated bandwidth')}</dt>
              <dd className="mono">{hz(bufferFinding.bandwidth_hz)}</dd>
            </div>
            <div>
              <dt>{t('Buffer episodes')}</dt>
              <dd className="mono">
                {bufferFinding.episodes} · ~{localNumber(bufferFinding.total_duration_s, 1)}s
              </dd>
            </div>
            <div>
              <dt>{t('Repetition period')}</dt>
              <dd className="mono">
                {bufferFinding.median_period_s != null
                  ? `~${localNumber(bufferFinding.median_period_s, 1)}s`
                  : t('Irregular / single')}
              </dd>
            </div>
            <div>
              <dt>{t('Peak in buffer')}</dt>
              <dd className="mono">
                {localNumber(bufferFinding.peak_level, 1)} {bufferFinding.unit}
              </dd>
            </div>
          </dl>
        )
      )}
    </Panel>
  );
}
