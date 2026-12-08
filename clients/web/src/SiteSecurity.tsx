import { useState } from 'react';
import { Panel } from './components';
import { t, useLocale } from './i18n';
import {
  DISPOSITION_CHECKLIST,
  downloadShiftJournalJson,
  shiftJournalSummary,
  walkthroughScanPlanDraft,
  walkthroughTinySaScanPlan,
} from './signal-id';
import type { BandCoverage, MonitoringEvent, Project } from './types';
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

export function ShiftJournal({
  events,
  coverage = [],
  project,
}: {
  events: readonly MonitoringEvent[];
  coverage?: readonly BandCoverage[];
  project?: Pick<Project, 'id' | 'name' | 'site'>;
}) {
  useLocale();
  const summary = shiftJournalSummary(events, coverage);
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
          <li>
            <strong>{summary.coverage_gaps}</strong>
            <span>{t('coverage gaps')}</span>
          </li>
        </ul>
        {summary.overdue_bands.length > 0 && (
          <p className="callout" data-testid="shift-journal-gaps">
            {t('Coverage gaps')}: {summary.overdue_bands.join(', ')}
          </p>
        )}
        <p className="muted">
          {t('Total loaded')}: {summary.total}. {t('Refresh events to update the journal.')}
        </p>
        <div className="actions">
          <button
            type="button"
            onClick={() =>
              downloadShiftJournalJson(events, coverage, {
                project_id: project?.id,
                project_name: project?.name,
                site: project?.site,
              })
            }
          >
            {t('Download shift journal JSON')}
          </button>
        </div>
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
  useLocale();
  const project = desk.project;
  const draft = walkthroughScanPlanDraft(project?.site || '');
  const canApplyGrid =
    !!project &&
    !desk.busy &&
    !desk.guard?.active &&
    project.state !== 'collecting' &&
    project.primary_source_kind !== 'ardv1' &&
    project.primary_source_kind !== 'rf_explorer' &&
    desk.capabilities?.features.monitoring_scan_plans === true &&
    desk.capabilities?.features.scan_plan_grid_10khz === true;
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
      <div className="actions">
        <button
          type="button"
          disabled={!canApplyGrid}
          onClick={() =>
            void desk.command('scan-plan', walkthroughTinySaScanPlan(project?.site || ''), [
              'status',
              'preflight',
            ])
          }
        >
          {t('Apply 10 kHz walkthrough plan')}
        </button>
        <button
          type="button"
          disabled={desk.busy || !project || !!desk.guard?.active}
          onClick={() => {
            const text = JSON.stringify(draft, null, 2);
            void navigator.clipboard?.writeText(text);
          }}
        >
          {t('Copy walkthrough draft JSON')}
        </button>
      </div>
    </div>
  );
}
