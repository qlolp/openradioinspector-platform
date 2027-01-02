import { useEffect, useMemo, useState } from 'react';
import type { Api } from './api';
import { useOpsText } from './archive-ops-i18n';
import { Panel, hz, utc } from './components';
import { localNumber } from './i18n';
import type { DisplaySweep, Session } from './types';
import { encodePathSegment, normalizeUTC, stringifyJSON } from './wire';

export const BASELINE_ARTIFACT_FORMAT = 'openradioinspector-baseline-difference';
export const BASELINE_MAX_ARTIFACT_BYTES = 2_100_000;

export interface ArchiveBaselineSource {
  session_id: string;
  stream_id: string;
  from: string | null;
  until: string | null;
  baseline_from: string | null;
  baseline_until: string | null;
  boundary: number;
  sweeps: number;
  baseline_sweeps: number;
  record_sha256: string;
  baseline_sha256: string;
}

export interface ArchiveBaselineBin {
  offset: number;
  frequency_hz: number;
  baseline_dbm: number;
  exceeding: number;
  samples: number;
  increase_db: number;
  level_dbm: number;
  sweep_id: string;
  first_at: string;
  last_at: string;
}

export interface ArchiveBaselineRun {
  started_at: string;
  ended_at: string;
  duration_seconds: number;
  first_sweep_id: string;
  last_sweep_id: string;
  min_hz: number;
  max_hz: number;
  points: number;
  sweeps: number;
  compared: boolean;
  baseline_sweeps: number | null;
  settings_variants: number | null;
  registered: {
    increase_db: number;
    comparison: string;
    exceeding_samples: number;
    samples: number;
    bins_with_exceedance: number;
  } | null;
  baseline_levels: number[] | null;
  bins: ArchiveBaselineBin[] | null;
}

export interface ArchiveBaselinePeak {
  increase_db: number;
  level_dbm: number;
  baseline_dbm: number;
  frequency_hz: number;
  sweep_id: string;
  run: number;
  at?: string;
}

export interface ArchiveBaselineEnvelope {
  source: ArchiveBaselineSource;
  increase_db: number;
  difference: {
    method: string;
    source: ArchiveBaselineSource;
    conditions: {
      session_id: string;
      stream_id: string;
      from: string | null;
      until: string | null;
      started_at: string;
      ended_at: string;
      duration_seconds: number;
      between_seconds: number;
      sweeps: number;
      boundary: number;
      increase_db: number;
      comparison: string;
      baseline: {
        from: string | null;
        until: string | null;
        started_at: string;
        ended_at: string;
        duration_seconds: number;
        sweeps: number;
      };
    };
    runs: ArchiveBaselineRun[];
    registered: {
      increase_db: number;
      comparison: string;
      exceeding_samples: number;
      samples: number;
      runs_compared: number;
      runs_without_baseline: number;
    };
    peak: ArchiveBaselinePeak | null;
    not_established: { code: string; text: string }[];
  };
}

export function normalizeOptionalUtcInput(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const candidate = /(?:Z|[+-]\d{2}:?\d{2})$/.test(trimmed) ? trimmed : trimmed + 'Z';
  return normalizeUTC(candidate);
}

/**
 * Lossless serialization of `openradioinspector-baseline-difference` v1 using `stringifyJSON`,
 * preserving `-0.0`, `Float64`, and 64-bit `bigint` values and enforcing the 2,100,000-byte CLI limit.
 */
export function serializeBaselineArtifact(data: ArchiveBaselineEnvelope): string {
  const serialized =
    stringifyJSON({
      format: BASELINE_ARTIFACT_FORMAT,
      format_version: 1,
      data,
    }) + '\n';
  const byteLength = new TextEncoder().encode(serialized).byteLength;
  if (byteLength > BASELINE_MAX_ARTIFACT_BYTES) {
    throw RangeError('BASELINE_ARTIFACT_TOO_LARGE');
  }
  return serialized;
}

export function ArchiveBaselinePanel({
  api,
  sessions,
  sessionId: externalSessionId,
  streamId: externalStreamId,
  selectedSweep,
  supported,
  onInspectFrequency,
  onSelectSweepId,
}: {
  api: Api;
  sessions: Session[];
  sessionId?: string;
  streamId?: string;
  selectedSweep?: DisplaySweep;
  supported: boolean;
  onInspectFrequency?: (frequencyHz: number) => void;
  onSelectSweepId?: (sweepId: string) => void;
}) {
  const tr = useOpsText();
  const [chosenSessionId, setChosenSessionId] = useState<string>(externalSessionId ?? '');
  const [chosenStreamId, setChosenStreamId] = useState<string>(externalStreamId ?? '');
  const [increaseInput, setIncreaseInput] = useState<string>('6');
  const [baselineFrom, setBaselineFrom] = useState<string>('');
  const [baselineUntil, setBaselineUntil] = useState<string>('');
  const [obsFrom, setObsFrom] = useState<string>('');
  const [obsUntil, setObsUntil] = useState<string>('');
  const [result, setResult] = useState<ArchiveBaselineEnvelope | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (externalSessionId) {
      setChosenSessionId(externalSessionId);
    } else if (!chosenSessionId && sessions.length > 0) {
      setChosenSessionId(sessions[0].id);
    }
  }, [externalSessionId, sessions, chosenSessionId]);

  useEffect(() => {
    if (externalStreamId !== undefined) {
      setChosenStreamId(externalStreamId);
    }
  }, [externalStreamId]);

  useEffect(() => {
    setResult(null);
    setError('');
  }, [chosenSessionId, chosenStreamId]);

  const activeSession = useMemo(
    () => sessions.find((item) => item.id === chosenSessionId),
    [sessions, chosenSessionId],
  );
  const analyzerStreams = useMemo(
    () =>
      (activeSession?.streams ?? []).filter(
        (stream) => stream.role === 'spectrum_analyzer' || stream.level_unit === 'dBm',
      ),
    [activeSession],
  );

  const rankedBins = useMemo(() => {
    if (!result) return [];
    const collected: { runIndex: number; bin: ArchiveBaselineBin }[] = [];
    result.difference.runs.forEach((run, index) => {
      if (!run.compared || !run.bins) return;
      for (const bin of run.bins) {
        collected.push({ runIndex: index + 1, bin });
      }
    });
    collected.sort(
      (left, right) =>
        right.bin.exceeding - left.bin.exceeding ||
        right.bin.increase_db - left.bin.increase_db ||
        left.bin.frequency_hz - right.bin.frequency_hz,
    );
    return collected.slice(0, 12);
  }, [result]);

  if (!supported) return null;

  async function compute(event: React.FormEvent) {
    event.preventDefault();
    setError('');
    const targetSession = chosenSessionId.trim();
    if (!targetSession) {
      setError(tr('err_choose_session'));
      return;
    }
    const parsedIncrease = Number(increaseInput);
    if (
      increaseInput.trim() === '' ||
      !Number.isFinite(parsedIncrease) ||
      parsedIncrease < 0 ||
      parsedIncrease > 120
    ) {
      setError(tr('err_increase_bounds'));
      return;
    }

    let normBaseFrom: string | null = null;
    let normBaseUntil: string | null = null;
    let normFrom: string | null = null;
    let normUntil: string | null = null;
    try {
      normBaseFrom = normalizeOptionalUtcInput(baselineFrom);
    } catch {
      setError(tr('err_invalid_utc', { field: 'baseline_from' }));
      return;
    }
    try {
      normBaseUntil = normalizeOptionalUtcInput(baselineUntil);
    } catch {
      setError(tr('err_invalid_utc', { field: 'baseline_until' }));
      return;
    }
    try {
      normFrom = normalizeOptionalUtcInput(obsFrom);
    } catch {
      setError(tr('err_invalid_utc', { field: 'from' }));
      return;
    }
    try {
      normUntil = normalizeOptionalUtcInput(obsUntil);
    } catch {
      setError(tr('err_invalid_utc', { field: 'until' }));
      return;
    }

    if (!normBaseUntil && !normFrom) {
      setError(tr('err_period_cutoff_required'));
      return;
    }

    const payload: Record<string, unknown> = {
      increase_db: parsedIncrease === 0 ? 0 : parsedIncrease,
    };
    if (chosenStreamId.trim()) payload.stream_id = chosenStreamId.trim();
    if (normBaseFrom) payload.baseline_from = normBaseFrom;
    if (normBaseUntil) payload.baseline_until = normBaseUntil;
    if (normFrom) payload.from = normFrom;
    if (normUntil) payload.until = normUntil;

    setLoading(true);
    try {
      const data = await api.post<ArchiveBaselineEnvelope>(
        '/sessions/' + encodePathSegment(targetSession) + '/archive-baseline',
        payload,
      );
      setResult(data);
    } catch (cause) {
      setResult(null);
      setError(cause instanceof Error ? cause.message : 'Unavailable');
    } finally {
      setLoading(false);
    }
  }

  function exportArtifact() {
    if (!result) return;
    setError('');
    try {
      const content = serializeBaselineArtifact(result);
      const blob = new Blob([content], { type: 'application/json;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `archive-baseline-${result.source.session_id}.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    } catch (cause) {
      if (cause instanceof RangeError && cause.message === 'BASELINE_ARTIFACT_TOO_LARGE') {
        setError(tr('err_artifact_too_large'));
      } else {
        setError(cause instanceof Error ? cause.message : 'Export failed');
      }
    }
  }

  const diff = result?.difference;

  return (
    <Panel
      title={tr('baseline_title')}
      eyebrow={tr('baseline_eyebrow')}
      data-testid="archive-baseline-panel"
    >
      <p className="muted">{tr('baseline_intro')}</p>
      <form onSubmit={(e) => void compute(e)}>
        <div className="form-grid">
          <label>
            {tr('session_label')}
            <select
              value={chosenSessionId}
              onChange={(e) => {
                setChosenSessionId(e.target.value);
                setChosenStreamId('');
              }}
            >
              <option value="">{tr('choose_session')}</option>
              {sessions.map((session) => (
                <option key={session.id} value={session.id}>
                  {session.name} ({session.id})
                </option>
              ))}
            </select>
          </label>
          <label>
            {tr('stream_label')}
            <select value={chosenStreamId} onChange={(e) => setChosenStreamId(e.target.value)}>
              <option value="">{tr('auto_baseline_stream')}</option>
              {analyzerStreams.map((stream) => (
                <option key={stream.id} value={stream.id}>
                  {stream.device} · {stream.id}
                </option>
              ))}
            </select>
          </label>
          <label>
            {tr('increase_db_label')}
            <input
              type="number"
              min={0}
              max={120}
              step="0.5"
              required
              value={increaseInput}
              onChange={(e) => setIncreaseInput(e.target.value)}
            />
          </label>
          <label>
            {tr('baseline_from_label')}
            <input
              type="text"
              placeholder="2026-12-07T08:00:00Z"
              value={baselineFrom}
              onChange={(e) => setBaselineFrom(e.target.value)}
            />
          </label>
          <label>
            {tr('baseline_until_label')}
            <input
              type="text"
              placeholder="2026-12-07T08:00:12Z"
              value={baselineUntil}
              onChange={(e) => setBaselineUntil(e.target.value)}
            />
          </label>
          <label>
            {tr('obs_from_label')}
            <input
              type="text"
              placeholder="2026-12-07T08:00:12Z"
              value={obsFrom}
              onChange={(e) => setObsFrom(e.target.value)}
            />
          </label>
          <label>
            {tr('obs_until_label')}
            <input
              type="text"
              placeholder="2026-12-07T08:00:30Z"
              value={obsUntil}
              onChange={(e) => setObsUntil(e.target.value)}
            />
          </label>
        </div>
        <div className="actions">
          {selectedSweep && (
            <button
              type="button"
              onClick={() => {
                setChosenSessionId(selectedSweep.session_id);
                setChosenStreamId(selectedSweep.stream_id);
                setBaselineUntil(selectedSweep.interval.started_at);
              }}
            >
              {tr('use_selected_sweep_cutoff')}
            </button>
          )}
          <button className="primary" type="submit" disabled={loading}>
            {loading ? tr('computing') : tr('compute_difference')}
          </button>
          {result && (
            <button
              type="button"
              onClick={exportArtifact}
              data-testid="archive-baseline-export-btn"
            >
              {tr('export_lossless_json')}
            </button>
          )}
        </div>
      </form>

      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}

      {result && diff && (
        <div className="baseline-difference-results" data-testid="archive-baseline-results">
          <dl className="status-list">
            <div>
              <dt>{tr('baseline_sweeps_dt')}</dt>
              <dd className="mono">
                {result.source.baseline_sweeps} / {result.source.sweeps}
              </dd>
            </div>
            <div>
              <dt>{tr('exceeding_samples_dt')}</dt>
              <dd className="mono">
                <strong>{diff.registered.exceeding_samples}</strong> / {diff.registered.samples} (≥
                +{localNumber(result.increase_db, 1)} dB)
              </dd>
            </div>
            <div>
              <dt>{tr('compared_runs_dt')}</dt>
              <dd className="mono">
                {diff.registered.runs_compared} / {diff.registered.runs_without_baseline}
              </dd>
            </div>
            <div>
              <dt>{tr('between_periods_dt')}</dt>
              <dd className="mono">{localNumber(diff.conditions.between_seconds, 2)} s</dd>
            </div>
            <div>
              <dt>{tr('peak_rise_dt')}</dt>
              <dd className="mono">
                {diff.peak ? (
                  <>
                    +{localNumber(diff.peak.increase_db, 1)} dB @ {hz(diff.peak.frequency_hz)} (
                    {localNumber(diff.peak.level_dbm, 1)} dBm)
                    {onSelectSweepId && (
                      <>
                        {' '}
                        <button type="button" onClick={() => onSelectSweepId(diff.peak!.sweep_id)}>
                          {tr('open_sweep')}
                        </button>
                      </>
                    )}
                  </>
                ) : (
                  tr('no_exceedances')
                )}
              </dd>
            </div>
          </dl>

          {rankedBins.length > 0 && (
            <div className="baseline-bins-section">
              <h4>
                {tr('differing_frequencies')} ({rankedBins.length})
              </h4>
              <div className="dossier-episode-list">
                {rankedBins.map(({ runIndex, bin }) => (
                  <div
                    key={`${runIndex}-${bin.offset}-${bin.frequency_hz}`}
                    className="dossier-episode-row mono"
                    data-testid="archive-baseline-bin-row"
                  >
                    <span>
                      <strong>{hz(bin.frequency_hz)}</strong> · +{localNumber(bin.increase_db, 1)}{' '}
                      dB ({localNumber(bin.baseline_dbm, 1)} → {localNumber(bin.level_dbm, 1)} dBm)
                    </span>
                    <span>
                      {bin.exceeding}/{bin.samples} · {utc(bin.first_at)} → {utc(bin.last_at)}
                    </span>
                    <span className="actions">
                      {onInspectFrequency && (
                        <button type="button" onClick={() => onInspectFrequency(bin.frequency_hz)}>
                          {tr('open_dossier')}
                        </button>
                      )}
                      {onSelectSweepId && (
                        <button type="button" onClick={() => onSelectSweepId(bin.sweep_id)}>
                          {tr('open_sweep')}
                        </button>
                      )}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {diff.not_established.length > 0 && (
            <details className="dossier-episodes">
              <summary>
                {tr('not_established_summary', { count: diff.not_established.length })}
              </summary>
              <ul>
                {diff.not_established.map((item) => (
                  <li key={item.code}>{item.text}</li>
                ))}
              </ul>
            </details>
          )}

          <p className="muted mono" style={{ wordBreak: 'break-all' }}>
            {tr('sha_baseline_label')}: {result.source.baseline_sha256.slice(0, 16)}… ·{' '}
            {tr('sha_observation_label')}: {result.source.record_sha256.slice(0, 16)}…
          </p>
        </div>
      )}
    </Panel>
  );
}
