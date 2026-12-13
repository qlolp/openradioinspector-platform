import { useState } from 'react';
import { useMeasurementTime } from './components';
import { t } from './i18n';
import { failedRfWorker, rfDisplayLabel } from './RfRecording';
import { archiveState, preparationReady } from './station';
import { remember, save, type Desk } from './useDesk';
import type { Observation, Sweep, WorkerStatus } from './types';

type Snapshot = Pick<
  Desk,
  'connected' | 'health' | 'guard' | 'storage' | 'projectId' | 'preflight' | 'search'
>;
type Display = {
  analyzer?: WorkerStatus;
  receiver?: WorkerStatus;
  measurement?: Pick<Sweep | Observation, 'id' | 'interval' | 'session_id' | 'stream_id'>;
  transport: string;
  paused: boolean;
};

// Use the same worker and measurement evidence as the plot. A connected event
// stream, a running thread or a saved measurement alone cannot prove freshness.
export function stationSnapshot(desk: Snapshot, display: Display, now: number) {
  const online = !!desk.health && desk.connected;
  const guard =
    online && desk.projectId && desk.guard?.project.id === desk.projectId ? desk.guard : undefined;
  const project = guard?.project;
  const archive = archiveState(guard ? desk.storage : undefined);
  const workers = [display.analyzer, display.receiver];
  const receive = !guard
    ? 'unknown'
    : workers.some(failedRfWorker)
      ? 'interrupted'
      : workers.some((w) => w?.stopping)
        ? 'stopping'
        : workers.some((w) => w?.alive && w.state === 'running')
          ? 'active'
          : workers.some((w) => w?.alive)
            ? 'connecting'
            : 'idle';
  const duty = project?.duty;
  const waiting = duty?.enabled && duty.status === 'waiting';
  const guarding = !guard ? 'unknown' : guard.active ? 'armed' : waiting ? 'scheduled' : 'stopped';
  const worker = project?.primary_source_kind === 'ardv1' ? display.receiver : display.analyzer;
  const row = display.measurement;
  const current =
    !!guard &&
    !!row &&
    row.session_id === project?.active_session_id &&
    row.stream_id === worker?.stream_id &&
    rfDisplayLabel(
      {
        worker,
        sweep: row,
        running: guard.active || !!desk.search?.active || project?.state === 'collecting',
        transport: display.transport,
      },
      now,
    ) === 'Current saved sweep';
  const viewing = display.paused ? 'paused' : current ? 'live' : row ? 'saved' : 'waiting';
  function nextStep(): keyof typeof steps {
    if (!online) return 'offline';
    if (!desk.projectId) return 'project';
    if (!guard) return 'loading';
    if (archive === 'not ready') return 'storage';
    if (receive === 'interrupted' || guard.error) return 'interrupted';
    if (display.paused) return 'paused';
    if (waiting) return 'scheduled';
    if (guard.active) return 'monitor';
    if (duty?.enabled) return 'duty';
    if (desk.search?.active) return 'search';
    if (project?.state === 'collecting') return 'collecting';
    if (!preparationReady(desk.preflight)) return 'checks';
    if (!desk.preflight?.baseline_ready) return 'baseline';
    if (!desk.preflight.ready || archive !== 'ready') return 'checks';
    return 'review';
  }
  return { online, archive, receive, guarding, viewing, next: nextStep() };
}

const steps = {
  offline: ['Waiting for the core. Check the connection before starting.', ''],
  project: ['Choose an existing project or prepare a new one.', ''],
  loading: ['Waiting for the selected project status.', ''],
  storage: ['Check archive space and write access, then run preflight again.', 'Review checks'],
  interrupted: [
    'Acquisition needs attention. Review the reported issue before restarting.',
    'Review checks',
  ],
  paused: ['Only the plot is paused. This does not stop recording.', 'Continue viewing'],
  scheduled: ['The node will run preflight when the scheduled window opens.', ''],
  monitor: ['Guard is armed. Check the display indicator before interpreting saved data.', ''],
  duty: ['Check the duty status and schedule before changing guard settings.', ''],
  search: ['A search is in progress. Check its status before switching tasks.', ''],
  collecting: [
    'Baseline collection is in progress. Review the counts before finishing.',
    'View progress',
  ],
  checks: [
    'Check the receive path, location and archive before collecting a baseline.',
    'Review checks',
  ],
  baseline: [
    'Collect a baseline in the usual radio environment, then confirm it.',
    'Review baseline',
  ],
  review: ['Checks passed. Review the project and arm guard when ready.', 'Go to guard'],
} as const;

export function StationGuide({
  desk,
  display,
  onNew,
  onResume,
  onChecks,
}: {
  desk: Desk;
  display: Display;
  onNew: () => void;
  onResume: () => void;
  onChecks: () => void;
}) {
  const [mode, setMode] = useState(() => remember('station-mode', 'auto'));
  const guided = mode === 'guided' || (mode === 'auto' && !desk.projectId);
  function choose(value: 'guided' | 'pro') {
    setMode(value);
    save('station-mode', value);
  }
  const { online, archive, receive, guarding, viewing, next } = stationSnapshot(
    desk,
    display,
    useMeasurementTime(),
  );
  const [instruction, action] = steps[next];
  const indicators = [
    ['Core', online ? 'online' : 'connecting', online],
    ['Receive', receive, receive === 'active'],
    ['Archive', archive, archive === 'ready'],
    ['Guard', guarding, guarding === 'armed'],
    ['Display', viewing, viewing === 'live'],
  ] as const;
  return (
    <>
      <div className="station-indicators" role="group" aria-label={t('Station indicators')}>
        {indicators.map(([name, value, good]) => (
          <span key={name} className={'indicator ' + (good ? 'ok' : 'warn')}>
            {t(name + ': ' + value)}
          </span>
        ))}
        <div className="station-modes" role="group" aria-label={t('Workspace guidance')}>
          <button aria-pressed={guided} onClick={() => choose('guided')}>
            {t('Quick start')}
          </button>
          <button aria-pressed={!guided} onClick={() => choose('pro')}>
            {t('Pro')}
          </button>
        </div>
      </div>
      {guided && (
        <div className="station-guide" data-testid="station-guide">
          <span role="status">{t(instruction)}</span>
          {next === 'project' ? (
            <button
              disabled={desk.busy}
              onClick={
                desk.projects.length
                  ? () => document.getElementById('station-project')?.focus()
                  : onNew
              }
            >
              {t(desk.projects.length ? 'Choose project' : 'New project')}
            </button>
          ) : (
            action && (
              <button
                disabled={desk.busy}
                onClick={
                  next === 'review'
                    ? () => document.getElementById('station-arm')?.focus()
                    : next === 'paused'
                      ? onResume
                      : onChecks
                }
              >
                {t(action)}
              </button>
            )
          )}
        </div>
      )}
    </>
  );
}
