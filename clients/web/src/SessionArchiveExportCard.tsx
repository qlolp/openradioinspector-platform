import { useEffect, useMemo, useState } from 'react';
import type { Api } from './api';
import { useOpsText } from './archive-ops-i18n';
import { Panel } from './components';
import { formatByteSize } from './SessionAnalyticsPanel';
import type { Observation, Session, Sweep } from './types';
import { encodePathSegment, originalJSON, originalObservationJSON } from './wire';

export interface SessionArchiveSnapshot {
  format: string;
  format_version: number;
  sweeps: Sweep[];
  observations: Observation[];
}

function safeFilenameToken(value: string): string {
  const cleaned = value.replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^_+|_+$/g, '');
  return (cleaned || 'session').slice(0, 80);
}

/**
 * Reconstructs `openradioinspector-archive` v1 JSON preserving raw integer Hz,
 * raw `dBm` / `s_meter_count` units, `-0.0` float64 tokens, and 64-bit integer settings.
 */
export function serializeArchiveSnapshotLossless(snapshot: SessionArchiveSnapshot): string {
  if (
    !snapshot ||
    snapshot.format !== 'openradioinspector-archive' ||
    snapshot.format_version !== 1 ||
    !Array.isArray(snapshot.sweeps) ||
    !Array.isArray(snapshot.observations)
  ) {
    throw Error('INVALID_ARCHIVE_SNAPSHOT');
  }
  const sweepsJson = snapshot.sweeps.map((item) => originalJSON(item)).join(',');
  const observationsJson = snapshot.observations
    .map((item) => originalObservationJSON(item))
    .join(',');
  return (
    '{"format":"openradioinspector-archive","format_version":1,"sweeps":[' +
    sweepsJson +
    '],"observations":[' +
    observationsJson +
    ']}\n'
  );
}

export function buildNdjsonExportHref(sessionId: string, streamId?: string): string {
  const base = '/api/v1/sessions/' + encodePathSegment(sessionId) + '/archive/export.ndjson';
  if (!streamId) return base;
  return base + '?' + new URLSearchParams({ stream_id: streamId }).toString();
}

export function SessionArchiveExportCard({
  api,
  sessions,
  native,
  ndjsonSupported,
  defaultSessionId,
  defaultStreamId,
}: {
  api: Api;
  sessions: Session[];
  native: boolean;
  ndjsonSupported: boolean;
  defaultSessionId?: string;
  defaultStreamId?: string;
}) {
  const tr = useOpsText();
  const [sessionId, setSessionId] = useState<string>(defaultSessionId ?? '');
  const [streamId, setStreamId] = useState<string>(defaultStreamId ?? '');
  const [busy, setBusy] = useState(false);
  const [receipt, setReceipt] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    if (defaultSessionId) {
      setSessionId(defaultSessionId);
    } else if (!sessionId && sessions.length > 0) {
      setSessionId(sessions[0].id);
    }
  }, [defaultSessionId, sessions, sessionId]);

  useEffect(() => {
    if (defaultStreamId !== undefined) {
      setStreamId(defaultStreamId);
    }
  }, [defaultStreamId]);

  useEffect(() => {
    setReceipt('');
    setError('');
  }, [sessionId, streamId]);

  const activeSession = useMemo(
    () => sessions.find((item) => item.id === sessionId),
    [sessions, sessionId],
  );

  const validStreamId = useMemo(() => {
    if (!streamId) return '';
    if (!activeSession) return streamId;
    return activeSession.streams.some((s) => s.id === streamId) ? streamId : '';
  }, [activeSession, streamId]);

  const hasSession = sessionId.trim().length > 0;
  const baseFile =
    safeFilenameToken(sessionId) + (validStreamId ? '-' + safeFilenameToken(validStreamId) : '');

  async function downloadJsonSnapshot() {
    if (!hasSession || busy) return;
    setBusy(true);
    setError('');
    setReceipt('');
    try {
      const query = validStreamId
        ? '?' + new URLSearchParams({ stream_id: validStreamId }).toString()
        : '';
      const snapshot = await api.get<SessionArchiveSnapshot>(
        '/sessions/' + encodePathSegment(sessionId) + '/archive/export' + query,
      );
      const serialized = serializeArchiveSnapshotLossless(snapshot);
      const bytes = new TextEncoder().encode(serialized).byteLength;
      const blob = new Blob([serialized], { type: 'application/json;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `${baseFile}-archive.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      setReceipt(
        tr('export_receipt', {
          sweeps: snapshot.sweeps.length,
          observations: snapshot.observations.length,
          size: formatByteSize(bytes),
        }),
      );
    } catch (cause) {
      if (cause instanceof Error && cause.message === 'INVALID_ARCHIVE_SNAPSHOT') {
        setError(tr('err_invalid_archive_snapshot'));
      } else {
        setError(cause instanceof Error ? cause.message : 'Export failed');
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <Panel
      title={tr('export_card_title')}
      eyebrow={tr('export_card_eyebrow')}
      data-testid="session-archive-export-card"
    >
      <p className="muted">{tr('export_card_intro')}</p>
      <div className="form-grid">
        <label>
          {tr('session_label')}
          <select
            value={sessionId}
            onChange={(e) => {
              setSessionId(e.target.value);
              setStreamId('');
            }}
          >
            <option value="">{tr('choose_session')}</option>
            {sessions.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name} ({item.id})
              </option>
            ))}
          </select>
        </label>
        <label>
          {tr('stream_label')}
          <select value={validStreamId} onChange={(e) => setStreamId(e.target.value)}>
            <option value="">{tr('all_session_streams')}</option>
            {(activeSession?.streams ?? []).map((stream) => (
              <option key={stream.id} value={stream.id}>
                {stream.device} · {stream.level_unit} ({stream.id})
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="actions">
        <button
          type="button"
          className="primary"
          disabled={!hasSession || busy}
          onClick={() => void downloadJsonSnapshot()}
          data-testid="archive-export-json-btn"
        >
          {busy ? tr('downloading_snapshot') : tr('download_json_snapshot')}
        </button>
        {!native && ndjsonSupported && (
          <a
            className="button"
            href={hasSession ? buildNdjsonExportHref(sessionId, validStreamId || undefined) : '#'}
            download={hasSession ? `${baseFile}-archive.ndjson` : undefined}
            aria-disabled={!hasSession}
            data-testid="archive-export-ndjson-link"
            onClick={(event) => {
              if (!hasSession) event.preventDefault();
            }}
          >
            {tr('download_ndjson_stream')}
          </a>
        )}
      </div>
      {receipt && (
        <p className="good-text" role="status">
          {receipt}
        </p>
      )}
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
    </Panel>
  );
}
