import { useEffect, useState } from 'react';
import { Modal, Panel } from './components';
import { t } from './i18n';
import { coverageBands } from './scan-plan';
import { remember, save, type Desk } from './useDesk';
import { ShiftJournal, SiteProfileCard, WalkthroughTemplate } from './SiteSecurity';
import { useOpsText } from './archive-ops-i18n';
import { SessionArchiveExportCard } from './SessionArchiveExportCard';
import { StorageOptimizerCard } from './SessionAnalyticsPanel';
import { TaskSchedulerPanel } from './TaskSchedulerPanel';

type Section =
  | 'connection'
  | 'instruments'
  | 'range'
  | 'baseline'
  | 'catalog'
  | 'notifications'
  | 'audio'
  | 'display'
  | 'site'
  | 'tasks'
  | 'storage';

import { DecodeCapabilitiesCard, WifiInventoryHelper } from './WifiInventoryHelper';

export function SettingsHub({
  desk,
  open,
  close,
  theme,
  setTheme,
  displayPaused,
  setDisplayPaused,
  soundEnabled,
  setSoundEnabled,
  onConnectionSettings,
  onDutySetup,
  onFocusPreparation,
  onFocusAllowed,
  onFocusScanPlan,
}: {
  desk: Desk;
  open: boolean;
  close: () => void;
  theme: string;
  setTheme: (value: string) => void;
  displayPaused: boolean;
  setDisplayPaused: (value: boolean) => void;
  soundEnabled: boolean;
  setSoundEnabled: (value: boolean) => void;
  onConnectionSettings?: () => void;
  onDutySetup: () => void;
  onFocusPreparation: () => void;
  onFocusAllowed: () => void;
  onFocusScanPlan: () => void;
}) {
  const tr = useOpsText();
  const isNative = typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
  const [section, setSection] = useState<Section>(
    () => (remember('settings-section', 'display') as Section) || 'display',
  );
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key === ',') {
        event.preventDefault();
        close();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, close]);
  if (!open) return null;

  const sections: { id: Section; label: string }[] = [
    { id: 'display', label: t('Display') },
    { id: 'connection', label: t('Connection') },
    { id: 'instruments', label: t('Instruments') },
    { id: 'range', label: t('Range / Scan plan') },
    { id: 'baseline', label: t('Baseline') },
    { id: 'catalog', label: t('Allowed / Known') },
    { id: 'notifications', label: t('Notifications / Duty') },
    { id: 'audio', label: t('Audio') },
    { id: 'site', label: t('Site profile') },
    { id: 'tasks', label: tr('tasks_tab') },
    { id: 'storage', label: t('Storage & database') },
  ];

  return (
    <Modal label={t('Settings')} close={close} wide>
      <div className="settings-hub" data-testid="settings-hub">
        <div className="settings-nav" role="tablist" aria-label={t('Settings')}>
          {sections.map((item) => (
            <button
              key={item.id}
              role="tab"
              aria-selected={section === item.id}
              className={section === item.id ? 'active' : undefined}
              onClick={() => {
                setSection(item.id);
                save('settings-section', item.id);
              }}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div className="settings-body" role="tabpanel">
          <h2>{t('Settings')}</h2>
          <p className="muted">
            {t(
              'First-duty wizard remains onboarding. Standing controls live here so Monitoring stays measurement-first.',
            )}
          </p>
          {section === 'display' && (
            <Panel title={t('Display')} eyebrow={t('CLIENT ONLY')}>
              <label>
                {t('Theme')}
                <select value={theme} onChange={(e) => setTheme(e.target.value)}>
                  <option value="system">{t('System')}</option>
                  <option value="dark">{t('Dark')}</option>
                  <option value="light">{t('Light')}</option>
                </select>
              </label>
              <label className="check">
                <input
                  type="checkbox"
                  checked={displayPaused}
                  onChange={(e) => setDisplayPaused(e.target.checked)}
                />
                {t('Pause display (receive and guard continue)')}
              </label>
              <label className="check">
                <input
                  type="checkbox"
                  checked={soundEnabled}
                  onChange={(e) => {
                    setSoundEnabled(e.target.checked);
                    save('alert-sound', e.target.checked ? '1' : '0');
                  }}
                />
                {t('Sound cue for unauthorized alerts')}
              </label>
              <p className="muted">
                {t('Pause display freezes the live plot only. It does not stop the core.')}
              </p>
            </Panel>
          )}
          {section === 'connection' && (
            <Panel title={t('Connection')} eyebrow={t('NODE')}>
              <p className="muted">{desk.connected ? t('Core online') : t('Connecting core')}</p>
              {onConnectionSettings ? (
                <button
                  className="primary"
                  onClick={() => {
                    close();
                    onConnectionSettings();
                  }}
                >
                  {t('Connection settings')}
                </button>
              ) : (
                <p>{t('This browser uses the same-origin core.')}</p>
              )}
            </Panel>
          )}
          {section === 'instruments' && (
            <Panel title={t('Instruments')} eyebrow={t('DUTY')}>
              <p className="muted">
                {t('Prepare ports, archive budget and the first measurement in Duty setup.')}
              </p>
              <button
                className="primary"
                disabled={desk.busy}
                onClick={() => {
                  close();
                  onDutySetup();
                }}
              >
                {t('Duty setup')}
              </button>
            </Panel>
          )}
          {section === 'range' && (
            <Panel title={t('Range / Scan plan')} eyebrow={t('PROJECT')}>
              <WalkthroughTemplate desk={desk} />
              <button
                onClick={() => {
                  close();
                  onFocusScanPlan();
                }}
              >
                {t('Open scan plan on Monitoring')}
              </button>
            </Panel>
          )}
          {section === 'baseline' && (
            <Panel title={t('Baseline')} eyebrow={t('PREFLIGHT')}>
              <p className="muted">
                {desk.preflight?.baseline_ready
                  ? t('Quiet reference ready')
                  : t('Baseline not confirmed')}
              </p>
              <button
                className="primary"
                onClick={() => {
                  close();
                  onFocusPreparation();
                }}
              >
                {t('Open receive preparation')}
              </button>
            </Panel>
          )}
          {section === 'catalog' && (
            <Panel title={t('Allowed / Known')} eyebrow={t('SITE CATALOG')}>
              <p className="muted">
                {desk.allowed.length}
                {' ' + t('allowed ranges loaded')}
              </p>
              <button
                className="primary"
                onClick={() => {
                  close();
                  onFocusAllowed();
                }}
              >
                {t('Open allowed signals')}
              </button>
              <p className="muted">
                {t(
                  'Known-signals and disposition stay on the event card. Catalog matches are operator aids, not automatic authorization.',
                )}
              </p>
            </Panel>
          )}
          {section === 'notifications' && (
            <Panel title={t('Notifications / Duty')} eyebrow={t('OUTBOX')}>
              <p className="muted">
                {t(
                  'Telegram and webhook channels are configured in Duty setup. Unauthorized alerts also raise an in-UI banner.',
                )}
              </p>
              <button
                className="primary"
                disabled={desk.busy}
                onClick={() => {
                  close();
                  onDutySetup();
                }}
              >
                {t('Duty setup')}
              </button>
            </Panel>
          )}
          {section === 'audio' && (
            <>
              <Panel title={t('Audio')} eyebrow={t('AF EVIDENCE')}>
                <p>
                  {t('Current input:') + ' '}
                  {desk.project?.audio?.name || t('Not configured')}
                </p>
                <button
                  onClick={() => {
                    close();
                    onFocusPreparation();
                  }}
                >
                  {t('Open receive preparation')}
                </button>
                <p className="muted">
                  {t(
                    'Decoded mode appears only when the receiver path is verified. Crypto decryption is not provided.',
                  )}
                </p>
                <WifiInventoryHelper projectId={desk.project?.id} site={desk.project?.site} />
              </Panel>
              <DecodeCapabilitiesCard capabilities={desk.capabilities} />
            </>
          )}
          {section === 'site' && (
            <>
              <SiteProfileCard desk={desk} />
              <ShiftJournal
                events={desk.events}
                coverage={coverageBands(
                  desk.guard?.workers.find(
                    (entry) => entry.stream_id === desk.project?.analyzer_stream_id,
                  ),
                )}
                project={desk.project}
              />
            </>
          )}
          {section === 'tasks' && (
            <TaskSchedulerPanel api={desk.api} features={desk.capabilities?.features} />
          )}
          {section === 'storage' && (
            <>
              <StorageOptimizerCard api={desk.api} autoLoad />
              <SessionArchiveExportCard
                api={desk.api}
                sessions={desk.sessions}
                native={isNative}
                ndjsonSupported={
                  desk.capabilities?.features.session_archive_export_ndjson !== false
                }
                defaultSessionId={desk.project?.active_session_id}
                defaultStreamId={desk.project?.analyzer_stream_id ?? undefined}
              />
            </>
          )}
          <div className="actions">
            <button type="button" onClick={close}>
              {t('Close settings')}
            </button>
          </div>
        </div>
      </div>
    </Modal>
  );
}
