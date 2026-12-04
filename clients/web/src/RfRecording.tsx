import { utc, useMeasurementTime } from './components';
import { t } from './i18n';
import { SourceAge } from './RfExplorerPass';
import type { Sweep, WorkerStatus } from './types';
import { normalizeUTC } from './wire';

type SavedSweep = Pick<Sweep, 'id' | 'interval'>;

function timestamp(at?: string) {
  if (!at) return undefined;
  try {
    return normalizeUTC(at);
  } catch {
    return undefined;
  }
}

export const failedRfWorker = (worker?: WorkerStatus) =>
  worker?.state === 'error' || worker?.state === 'degraded';

export function isWorkerSweepCandidate(row: SavedSweep, worker: WorkerStatus) {
  if (worker.measurements > 0 && worker.last_measurement_id === row.id) return true;
  const start = timestamp(worker.started_at),
    measured = timestamp(row.interval.started_at);
  return !!start && !!measured && measured >= start;
}

function workerLabel(worker?: WorkerStatus, failure = false) {
  if (failure || failedRfWorker(worker)) return 'Acquisition interrupted';
  if (!worker) return 'Worker status unavailable';
  if (worker.stopping) return 'Stopping acquisition';
  if (!worker.alive) return 'Acquisition stopped';
  if (worker.state === 'connecting') return 'Connecting to instrument';
  if (worker.state !== 'running' || !worker.measurements) return 'Awaiting first saved sweep';
  return 'Worker running';
}

type DisplayStatus = {
  worker?: WorkerStatus;
  sweep?: SavedSweep;
  running: boolean;
  transport: string;
  paused?: boolean;
  failure?: boolean;
};

export function rfDisplayLabel(
  { worker, sweep, running, transport, paused, failure }: DisplayStatus,
  now: number,
) {
  if (paused) return 'Display paused';
  if (failure || failedRfWorker(worker)) return 'Acquisition interrupted';
  if (!running || !worker?.alive || worker.stopping)
    return sweep ? 'Archived sweep' : 'No saved sweep';
  if (worker.state !== 'running' || !worker.measurements)
    return sweep && isWorkerSweepCandidate(sweep, worker)
      ? 'Saved window awaiting worker confirmation'
      : 'Awaiting first saved sweep';
  if (transport !== 'Live · committed data')
    return transport === 'Connecting' ? 'Connecting' : 'Event stream interrupted';
  if (!sweep || !isWorkerSweepCandidate(sweep, worker)) return 'Waiting for saved window';
  const measured = timestamp(sweep.interval.ended_at),
    last = timestamp(worker.last_measurement_at);
  if (last && measured && last > measured) return 'Showing an earlier sweep';
  // A different producer may import into this same stream while the worker runs.
  if (sweep.id !== worker.last_measurement_id || (last && last !== measured))
    return 'Saved window awaiting worker confirmation';
  const age = now - Date.parse(measured ?? '');
  if (!Number.isFinite(age) || age < 0) return 'Check measurement time';
  return age <= 30_000 ? 'Current saved sweep' : 'No recent saved sweep';
}

export function SweepDisplayBadge(props: DisplayStatus) {
  const now = useMeasurementTime();
  const label = rfDisplayLabel(props, now);
  return (
    <span className="live-badge" data-testid="sweep-display-state">
      <span className={'dot ' + (label === 'Current saved sweep' ? 'ok' : 'warn')} />
      {t(label)}
    </span>
  );
}

export function RfRecordingFacts({
  worker,
  saved,
  failure,
  starting,
}: {
  worker?: WorkerStatus;
  saved?: SavedSweep;
  failure?: boolean;
  starting?: boolean;
}) {
  const archiveAt = timestamp(saved?.interval.ended_at);
  const workerId = worker && worker.measurements > 0 ? worker.last_measurement_id : undefined;
  const workerAt = workerId
    ? (timestamp(worker?.last_measurement_at) ?? (workerId === saved?.id ? archiveAt : undefined))
    : undefined;
  const fromWorker = worker?.alive || (workerAt && (!archiveAt || workerAt >= archiveAt));
  const at = fromWorker ? workerAt : archiveAt;
  const id = fromWorker ? workerId : saved?.id;
  const first =
    worker && worker.measurements > 0
      ? (timestamp(worker.first_measurement_at) ??
        (worker.measurements === 1 ? timestamp(worker.last_measurement_at) : undefined))
      : undefined;
  return (
    <dl className="rf-recording-facts" aria-label={t('Recording status')}>
      <div>
        <dt>{t('Acquisition')}</dt>
        <dd>{t(starting ? 'Starting acquisition' : workerLabel(worker, failure))}</dd>
      </div>
      <div>
        <dt>{t('First saved this run')}</dt>
        <dd>{first ? utc(first) : t('Unavailable')}</dd>
      </div>
      <div>
        <dt>{t(worker?.alive ? 'Last saved by this worker' : 'Last saved sweep')}</dt>
        <dd>
          {at ? (
            <>
              {utc(at)} · <SourceAge at={at} />
              <small className="mono break">{id}</small>
            </>
          ) : (
            t('No confirmed sweep')
          )}
        </dd>
      </div>
    </dl>
  );
}
