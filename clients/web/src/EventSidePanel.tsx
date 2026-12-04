import { useMemo, type RefObject } from 'react';
import type { Api } from './api';
import { AudioEvidence } from './AudioEvidence';
import { EventSourceLocation, type SourceLocations } from './EventSource';
import { hz, Panel, titleCase, utc } from './components';
import { t } from './i18n';
import { PairedRechecks, supportsPairedRechecks } from './PairedRechecks';
import { formatQuantity } from './station';
import { EventReceiver, SignalHypotheses } from './StationPanels';
import { isUnauthorizedCandidate, sortEventsForGuard, siteAlertPriority } from './signal-id';
import { postAllowedFromEvent, postKnownFromEvent, SignalIdWorkbench } from './SignalIdWorkbench';
import type { MonitoringEvent } from './types';
import type { Desk } from './useDesk';
import type { Connection } from './transport';

export function EventSidePanel({
  desk,
  selected,
  event,
  unread,
  collapsed,
  setCollapsed,
  open,
  close,
  disposition,
  setDisposition,
  comment,
  setComment,
  onReview,
  onOriginal,
  sourceLocation,
  eventSourceError,
  onPlayAudio,
  audioUrl,
  audioError,
  audioRef,
  transport,
  historyOverlayId,
  setHistoryOverlayId,
  decodedVerified,
}: {
  desk: Desk;
  selected?: string;
  event?: MonitoringEvent;
  unread: ReadonlySet<string>;
  collapsed: boolean;
  setCollapsed: (value: boolean) => void;
  open: (item: MonitoringEvent) => void;
  close: () => void;
  disposition: string;
  setDisposition: (value: string) => void;
  comment: string;
  setComment: (value: string) => void;
  onReview: () => void;
  onOriginal: () => void;
  sourceLocation?: SourceLocations;
  eventSourceError?: string;
  onPlayAudio: () => void;
  audioUrl: string;
  audioError: string;
  audioRef: RefObject<HTMLAudioElement | null>;
  transport: Connection;
  historyOverlayId?: string;
  setHistoryOverlayId: (id?: string) => void;
  decodedVerified: boolean;
}) {
  const ordered = useMemo(() => sortEventsForGuard(desk.events), [desk.events]);
  const unauthorizedCount = ordered.filter(isUnauthorizedCandidate).length;

  return (
    <div
      className={'event-side-panel' + (collapsed ? ' collapsed' : '')}
      data-testid="event-side-panel"
    >
      <Panel
        className="event-queue"
        title={t('Detected events')}
        aside={
          <div className="actions">
            {unauthorizedCount > 0 && (
              <span className="badge warn" data-testid="unauthorized-badge">
                {unauthorizedCount}
              </span>
            )}
            <button type="button" onClick={() => setCollapsed(!collapsed)}>
              {collapsed ? t('Expand events') : t('Collapse events')}
            </button>
            <button
              disabled={desk.busy || !desk.project}
              onClick={() =>
                void desk.run('Refresh detected events', () => desk.refresh(['events']), [])
              }
            >
              {t('Refresh events')}
            </button>
          </div>
        }
      >
        <div className="queue-count">
          {desk.events.length} {t('loaded')}
          {unread.size > 0 && (
            <>
              {' · '}
              <span data-testid="unread-count">
                {unread.size} {t('unread')}
              </span>
            </>
          )}
        </div>
        {!collapsed &&
          (ordered.length ? (
            <div className="queue-list" aria-label={t('Detected events')}>
              {ordered.map((item, index) => {
                const priority = siteAlertPriority(item);
                return (
                  <div
                    key={item.id}
                    data-testid="event-row"
                    data-event-id={item.id}
                    data-priority={priority}
                    className="queue-row"
                    data-selected={item.id === selected}
                    data-unread={unread.has(item.id) || undefined}
                  >
                    <div id={'queue-source-' + index}>
                      <strong className="mono">{hz(item.center_frequency_hz)}</strong>
                      <span>
                        {priority === 'unauthorized'
                          ? t('Unauthorized on site')
                          : titleCase(item.kind)}{' '}
                        · {titleCase(item.analysis?.state || 'pending')}
                        {unread.has(item.id) ? ' · ' + t('NEW') : ''}
                      </span>
                      <small className="mono">
                        {utc(item.last_seen)} · {formatQuantity(item.peak_level)}{' '}
                        {t(item.level_unit ?? 'dBm')}
                      </small>
                    </div>
                    <button
                      aria-describedby={'queue-source-' + index}
                      disabled={desk.busy}
                      onClick={() => open(item)}
                    >
                      {t('Details')}
                    </button>
                  </div>
                );
              })}
            </div>
          ) : (
            <p className="empty">
              {t('No detected events. Collection and detection belong to the core.')}
            </p>
          ))}
      </Panel>
      {!collapsed && event && (
        <div role="region" aria-label={t('Event details')} data-testid="event-details">
          <Panel
            title={t('Event card')}
            eyebrow={t('PERSISTENT DETAIL')}
            className="event-detail-panel"
            aside={
              <button type="button" onClick={close}>
                {t('Close event')}
              </button>
            }
          >
            <div className="event-frequency mono">{hz(event.center_frequency_hz)}</div>
            <p>
              {titleCase(event.kind)} · {event.peak_level}
              {' ' + t(event.level_unit ?? 'dBm') + ' · '}
              {event.source_count}
              {' ' +
                t(event.level_unit === 's_meter_count' ? 'source observations' : 'source sweeps')}
            </p>
            <div className="actions">
              <button
                className="primary"
                disabled={
                  desk.busy ||
                  (event.level_unit === 's_meter_count' &&
                    !event.peak_source?.observation_id &&
                    !event.source_refs?.some((s) => s.observation_id))
                }
                onClick={onOriginal}
              >
                {t(
                  sourceLocation
                    ? 'Check source availability'
                    : event.level_unit === 's_meter_count'
                      ? 'Original observation'
                      : 'Original sweep',
                )}
              </button>
              <button
                disabled={
                  !event.peak_source?.sweep_id && !event.source_refs?.some((s) => s.sweep_id)
                }
                onClick={() =>
                  setHistoryOverlayId(
                    event.peak_source?.sweep_id ||
                      event.source_refs?.find((s) => s.sweep_id)?.sweep_id,
                  )
                }
              >
                {t('Show HISTORY on plot')}
              </button>
              <button disabled={desk.busy || !event.analysis?.audio} onClick={onPlayAudio}>
                {t('Play audio')}
              </button>
            </div>
            {historyOverlayId && (
              <p className="muted">
                {t('History overlay source')}: <span className="mono">{historyOverlayId}</span>
              </p>
            )}
            {eventSourceError && (
              <p className="error-text" role="alert">
                {t(eventSourceError)}
              </p>
            )}
            {sourceLocation && <EventSourceLocation report={sourceLocation} />}
            <EventReceiver event={event} api={desk.api} />
            {desk.capabilities?.features.monitoring_signal_catalog === true && (
              <SignalHypotheses api={desk.api} projectId={desk.projectId} event={event} />
            )}
            <form
              onSubmit={(e) => {
                e.preventDefault();
                onReview();
              }}
            >
              <label>
                {t('Disposition')}
                <select value={disposition} onChange={(e) => setDisposition(e.target.value)}>
                  {['unreviewed', 'authorized', 'false_positive', 'investigate'].map((value) => (
                    <option key={value} value={value}>
                      {titleCase(value)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                {t('Operator comment')}
                <textarea
                  maxLength={1000}
                  value={comment}
                  onChange={(e) => setComment(e.target.value)}
                />
              </label>
              <button disabled={desk.busy}>{t('Save review')}</button>
            </form>
            <SignalIdWorkbench
              api={desk.api}
              projectId={desk.projectId}
              event={event}
              busy={desk.busy}
              disposition={disposition}
              setDisposition={setDisposition}
              comment={comment}
              setComment={setComment}
              onReview={onReview}
              decodedVerified={decodedVerified}
              onAddKnown={
                desk.capabilities?.features.monitoring_signal_catalog === true
                  ? async () => {
                      await desk.run(
                        'Add known signal',
                        () =>
                          postKnownFromEvent(
                            desk.api,
                            desk.projectId,
                            event,
                            t('Known from event') + ' ' + hz(event.center_frequency_hz),
                          ),
                        ['events'],
                      );
                    }
                  : undefined
              }
              onAddAllowed={async () => {
                await desk.run(
                  'Add allowed signal',
                  () =>
                    postAllowedFromEvent(
                      desk.api,
                      desk.projectId,
                      event,
                      t('Allowed from event') + ' ' + hz(event.center_frequency_hz),
                    ),
                  ['allowed'],
                );
              }}
            />
            {supportsPairedRechecks(desk, event.run_session_id) && (
              <PairedRechecks
                key={JSON.stringify([desk.connectionVersion, desk.projectId, event.id])}
                desk={desk}
                eventId={event.id}
              />
            )}
            <audio
              ref={audioRef}
              controls
              src={audioUrl || undefined}
              preload="none"
              aria-label={t('Event audio evidence')}
            />
            {audioError && <p className="error-text">{t(audioError)}</p>}
            {event.analysis?.audio && (
              <AudioEvidence
                key={desk.connectionVersion + '\0' + desk.projectId + '\0' + event.id}
                api={desk.api as Api}
                projectId={desk.projectId}
                eventId={event.id}
                available={desk.capabilities?.features.audio_evidence_export === true}
                audio={transport.audio}
              />
            )}
          </Panel>
        </div>
      )}
    </div>
  );
}
