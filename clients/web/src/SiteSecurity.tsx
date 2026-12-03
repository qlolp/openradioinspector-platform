import { useState } from 'react';
import { Panel } from './components';
import { t } from './i18n';
import {
  DISPOSITION_CHECKLIST,
  shiftJournalSummary,
  walkthroughScanPlanDraft,
} from './signal-id';
import type { MonitoringEvent } from './types';
import type { Desk } from './useDesk';

export function SiteProfileCard({ desk }: { desk: Desk }) {
  const project = desk.project;
  return (
    <div data-testid="site-profile">
      <Panel title={t('Site RF control')} eyebrow={t('OBJECT')}>
        <dl className="status-list">
          <div>
            <dt>{t('Site')}</dt>
            <dd>{project?.site || t('Select or prepare a project')}</dd>
          </div>
          <div>
            <dt>{t('Project')}</dt>
            <dd>{project?.name || '—'}</dd>
          </div>
          <div>
            <dt>{t('Allowed catalog')}</dt>
            <dd>
              {desk.allowed.length}
              {' ' + t('ranges')}
            </dd>
          </div>
          <div>
            <dt>{t('Baseline')}</dt>
            <dd>
              {desk.preflight?.baseline_ready
                ? t('Quiet reference ready')
                : t('Baseline not confirmed')}
            </dd>
          </div>
        </dl>
        <p className="muted">
          {t(
            'Escalation label for NewUnknown: unauthorized on site. The software never concludes “bug” or “implant” by itself.',
          )}
        </p>
        <p className="callout">
          {t('What entered the baseline will not alert. A coverage gap is not silence.')}
        </p>
      </Panel>
    </div>
  );
}

export function ShiftJournal({ events }: { events: readonly MonitoringEvent[] }) {
  const summary = shiftJournalSummary(events);
  return (
    <div data-testid="shift-journal">
      <Panel title={t('Shift journal')} eyebrow={t('LOADED EVENTS')}>
        <ul className="check-list">
          <li>
            <strong>{summary.unauthorized_open}</strong>
            <span>{t('unauthorized open')}</span>
          </li>
          <li>
            <strong>{summary.unreviewed}</strong>
            <span>{t('unreviewed')}</span>
          </li>
          <li>
            <strong>{summary.authorized_changed}</strong>
            <span>{t('authorized_changed')}</span>
          </li>
          <li>
            <strong>{summary.investigated}</strong>
            <span>{t('investigate')}</span>
          </li>
          <li>
            <strong>{summary.false_positive}</strong>
            <span>{t('false_positive')}</span>
          </li>
        </ul>
        <p className="muted">
          {t('Total loaded')}: {summary.total}. {t('Refresh events to update the journal.')}
        </p>
      </Panel>
    </div>
  );
}

export function DispositionChecklist({
  disposition,
  setDisposition,
}: {
  disposition: string;
  setDisposition: (value: string) => void;
}) {
  const [checked, setChecked] = useState<Record<number, boolean>>({});
  return (
    <section aria-label={t('Disposition checklist')} data-testid="disposition-checklist">
      <h3>{t('Disposition checklist')}</h3>
      <ol className="check-list">
        {DISPOSITION_CHECKLIST.map((step, index) => (
          <li key={step}>
            <label className="check">
              <input
                type="checkbox"
                checked={!!checked[index]}
                onChange={(e) => setChecked((prev) => ({ ...prev, [index]: e.target.checked }))}
              />
              {t(step)}
            </label>
          </li>
        ))}
      </ol>
      <label>
        {t('Disposition')}
        <select value={disposition} onChange={(e) => setDisposition(e.target.value)}>
          {['unreviewed', 'authorized', 'false_positive', 'investigate'].map((value) => (
            <option key={value} value={value}>
              {t(value)}
            </option>
          ))}
        </select>
      </label>
    </section>
  );
}

export function WalkthroughTemplate({ desk }: { desk: Desk }) {
  const draft = walkthroughScanPlanDraft(desk.project?.site || '');
  return (
    <div data-testid="walkthrough-template">
      <h3>{t('Room walkthrough template')}</h3>
      <p className="muted">{draft.description}</p>
      <ul>
        {draft.bands.map((band) => (
          <li key={band.name}>
            <strong>{band.name}</strong> · {band.start_hz}–{band.stop_hz} Hz · step {band.step_hz}{' '}
            Hz
          </li>
        ))}
      </ul>
      <p className="muted">
        {t(
          'Apply these windows in the scan plan editor. The template does not invent a near-field distance metric.',
        )}
      </p>
      <button
        type="button"
        disabled={desk.busy || !desk.project || !!desk.guard?.active}
        onClick={() => {
          const text = JSON.stringify(draft, null, 2);
          void navigator.clipboard?.writeText(text);
        }}
      >
        {t('Copy walkthrough draft JSON')}
      </button>
    </div>
  );
}
