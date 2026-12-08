import { useState } from 'react';
import type { Api } from './api';
import { hz, titleCase, utc } from './components';
import { t } from './i18n';
import { SignalHypotheses } from './StationPanels';
import {
  buildEventCardExport,
  downloadEventCardJson,
  isUnauthorizedCandidate,
  signalPassportId,
  siteAlertPriority,
} from './signal-id';
import { DispositionChecklist } from './SiteSecurity';
import type { MonitoringEvent } from './types';
import { matchingWifiChannels } from './wifi-inventory';
import { encodePathSegment } from './wire';

export function SignalIdWorkbench({
  api,
  projectId,
  event,
  busy,
  disposition,
  setDisposition,
  comment,
  setComment,
  onReview,
  onAddKnown,
  onAddAllowed,
  decodedVerified,
}: {
  api: Api;
  projectId: string;
  event: MonitoringEvent;
  busy: boolean;
  disposition: string;
  setDisposition: (value: string) => void;
  comment: string;
  setComment: (value: string) => void;
  onReview: () => void;
  onAddKnown?: () => Promise<void>;
  onAddAllowed?: () => Promise<void>;
  decodedVerified: boolean;
}) {
  const [tab, setTab] = useState<'params' | 'hypotheses' | 'review' | 'export'>('params');
  const priority = siteAlertPriority(event);
  const bandwidth = Math.max(0, Number(event.end_frequency_hz) - Number(event.start_frequency_hz));
  const decoded = event.analysis?.decoded_mode;
  const wifiChannels = matchingWifiChannels(Number(event.center_frequency_hz));

  return (
    <section
      className="signal-id-workbench"
      aria-label={t('Signal ID Workbench')}
      data-testid="signal-id-workbench"
    >
      <div className="workbench-heading">
        <div>
          <small>{t('SIGNAL ID')}</small>
          <strong className="mono">{hz(event.center_frequency_hz)}</strong>
        </div>
        <span
          className={
            'badge ' +
            (priority === 'unauthorized' ? 'warn' : priority === 'reviewed' ? 'good' : '')
          }
        >
          {priority === 'unauthorized'
            ? t('Unauthorized on site')
            : priority === 'authorized_change'
              ? t('Authorized change')
              : priority === 'reviewed'
                ? t('Reviewed')
                : titleCase(event.kind)}
        </span>
      </div>
      <nav className="workbench-tabs" aria-label={t('Identification tabs')}>
        {(
          [
            ['params', t('Parameters')],
            ['hypotheses', t('Hypotheses')],
            ['review', t('Review')],
            ['export', t('Export')],
          ] as const
        ).map(([id, label]) => (
          <button key={id} type="button" aria-pressed={tab === id} onClick={() => setTab(id)}>
            {label}
          </button>
        ))}
      </nav>
      {tab === 'params' && (
        <div>
          <dl className="status-list">
            <div>
              <dt>{t('Passport')}</dt>
              <dd className="mono break">{signalPassportId(event)}</dd>
            </div>
            <div>
              <dt>{t('Kind')}</dt>
              <dd>{titleCase(event.kind)}</dd>
            </div>
            <div>
              <dt>{t('Bandwidth')}</dt>
              <dd className="mono">{hz(bandwidth)}</dd>
            </div>
            <div>
              <dt>{t('Peak')}</dt>
              <dd className="mono">
                {event.peak_level} {t(event.level_unit ?? 'dBm')}
              </dd>
            </div>
            <div>
              <dt>{t('First seen')}</dt>
              <dd className="mono">{utc(event.first_seen)}</dd>
            </div>
            <div>
              <dt>{t('Last seen')}</dt>
              <dd className="mono">{utc(event.last_seen)}</dd>
            </div>
            <div>
              <dt>{t('Sources')}</dt>
              <dd>{event.source_count}</dd>
            </div>
            <div>
              <dt>{t('Decoded mode')}</dt>
              <dd>
                {decodedVerified && decoded
                  ? decoded
                  : t('Mode not verified on this receiver path')}
              </dd>
            </div>
            {wifiChannels.length > 0 && (
              <div>
                <dt>{t('2.4 / 5 GHz Wi-Fi channels')}</dt>
                <dd className="mono" data-testid="workbench-wifi-channels">
                  {wifiChannels
                    .slice(0, 4)
                    .map((item) => `ch ${item.channel} (${hz(item.center_hz)})`)
                    .join(', ')}
                </dd>
              </div>
            )}
          </dl>
          {isUnauthorizedCandidate(event) && (
            <p className="callout">
              {t(
                'Treat as a possible unauthorized emitter on the object until disposition is saved.',
              )}
            </p>
          )}
          <p className="muted">
            {t(
              'Identification uses measurable parameters and operator catalogs. Crypto decryption is not available.',
            )}
          </p>
        </div>
      )}
      {tab === 'hypotheses' && (
        <div>
          <SignalHypotheses api={api} projectId={projectId} event={event} />
          <div className="actions">
            {onAddKnown && (
              <button disabled={busy} onClick={() => void onAddKnown()}>
                {t('Add to known-signals')}
              </button>
            )}
            {onAddAllowed && (
              <button disabled={busy} onClick={() => void onAddAllowed()}>
                {t('Add center to allowed')}
              </button>
            )}
          </div>
        </div>
      )}
      {tab === 'review' && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            onReview();
          }}
        >
          <DispositionChecklist disposition={disposition} setDisposition={setDisposition} />
          <label>
            {t('Operator comment')}
            <textarea
              maxLength={1000}
              value={comment}
              onChange={(e) => setComment(e.target.value)}
            />
          </label>
          <button disabled={busy}>{t('Save review')}</button>
        </form>
      )}
      {tab === 'export' && (
        <div>
          <p className="muted">{t('Export a shift card as JSON for the handoff journal.')}</p>
          <pre className="event-card-preview mono">
            {JSON.stringify(buildEventCardExport(event), null, 2)}
          </pre>
          <button type="button" onClick={() => downloadEventCardJson(event)}>
            {t('Download event card JSON')}
          </button>
        </div>
      )}
    </section>
  );
}

export async function postKnownFromEvent(
  api: Api,
  projectId: string,
  event: MonitoringEvent,
  name: string,
  kind = 'unknown',
): Promise<void> {
  await api.project(projectId, 'known-signals', {
    event_id: event.id,
    name,
    kind,
  });
}

export async function postAllowedFromEvent(
  api: Api,
  projectId: string,
  event: MonitoringEvent,
  name: string,
): Promise<void> {
  const pad = Math.max(
    1000,
    Math.floor((Number(event.end_frequency_hz) - Number(event.start_frequency_hz)) / 2),
  );
  await api.project(projectId, 'allowed', {
    name,
    start_hz: Number(event.center_frequency_hz) - pad,
    end_hz: Number(event.center_frequency_hz) + pad,
    watch_changes: true,
  });
}

export function knownSignalsPath(projectId: string, eventId: string): string {
  return (
    'events/' +
    encodePathSegment(eventId) +
    '/recognition · project ' +
    encodePathSegment(projectId)
  );
}
