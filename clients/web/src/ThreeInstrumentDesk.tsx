import { RoomComparisonPanel } from './RoomComparison';
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Float64 } from '../../../contracts/generated/typescript/index';
import { Spectrum, Waterfall } from './charts';
import { hz, Modal, utc } from './components';
import { t } from './i18n';
import { useDutyWaterfall } from './duty-waterfall';
import { prepareSweep } from './pipeline';
import { useArchiveRead } from './RfExplorerOriginals';
import {
  evidenceMatches,
  isDutySession,
  sourcePath,
  verifyOriginal,
  type DutyEvidence,
  type DutyReading,
} from './three-instrument';
import { ThreeInstrumentSetup, planLabel } from './ThreeInstrumentSetup';
import type { Observation, Session, Sweep, WorkerStatus } from './types';
import { remember, save, message, type Desk } from './useDesk';
import { encodePathSegment, normalizeUTC, originalJSON, originalObservationJSON } from './wire';
import { PeakCheck } from './PeakCheck';
import './ThreeInstrumentDesk.css';

const labels: Record<string, string> = {
  corroborated_candidate: 'Corroborated candidate',
  candidate: 'Candidate',
  observed: 'Observed',
  insufficient_evidence: 'Insufficient evidence',
  missing: 'No archived sample',
  unmeasured: 'Unmeasured frequency',
  stale: 'Stale sample',
  unqualified: 'Unqualified measurement',
  insufficient_baseline: 'Insufficient baseline',
  measured: 'Measured',
  unverified_readback: 'Unverified receiver readback',
};
const label = (value: string) => t(labels[value] ?? value);
const base = (id: string) => '/sessions/' + encodePathSegment(id);
type Cursor = { at: string; frequency_hz: number };
function useOriginal(desk: Desk, session: Session, row?: DutyReading) {
  const read = useArchiveRead<Sweep | Observation>(desk.api, row && sourcePath(session.id, row));
  return useMemo(() => {
    if (!read || !row) return {};
    if (read.error) return { error: read.error };
    try {
      return { record: read.value && verifyOriginal(session.id, row, read.value) };
    } catch (cause) {
      return { error: message(cause) };
    }
  }, [read, row, session.id]);
}
function Original({
  desk,
  session,
  row,
  close,
}: {
  desk: Desk;
  session: Session;
  row: DutyReading;
  close: () => void;
}) {
  const { record, error } = useOriginal(desk, session, row);
  return (
    <Modal wide label="Archived original" close={close}>
      <h2>{t('Archived original')}</h2>
      <p>
        {row.device} · {row.source_id} · {t('Stream')} {row.stream_id}
      </p>
      {error ? (
        <p role="alert">{t(error)}</p>
      ) : record ? (
        <pre className="raw-observation">
          {'frequencies_hz' in record ? originalJSON(record) : originalObservationJSON(record)}
        </pre>
      ) : (
        <p role="status">{t('Loading')}</p>
      )}
      <button onClick={close}>{t('Close')}</button>
    </Modal>
  );
}
function CursorForm({ cursor, set }: { cursor?: Cursor; set: (cursor?: Cursor) => void }) {
  const [at, setAt] = useState(cursor?.at ?? ''),
    [frequency, setFrequency] = useState(cursor ? String(cursor.frequency_hz) : ''),
    [error, setError] = useState('');
  function apply(event: FormEvent) {
    event.preventDefault();
    try {
      if (
        !/^\d+$/.test(frequency) ||
        !Number.isSafeInteger(Number(frequency)) ||
        Number(frequency) <= 0
      )
        throw Error('Frequency must be integer Hz');
      if (!/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(at))
        throw Error('Enter a UTC timestamp ending in Z.');
      set({ at: normalizeUTC(at), frequency_hz: Number(frequency) });
      setError('');
    } catch (cause) {
      setError(message(cause));
    }
  }
  return (
    <form className="duty-cursor" onSubmit={apply}>
      <label>
        {t('Cursor UTC')}
        <input
          required
          value={at}
          placeholder="2026-11-20T12:00:01Z"
          onChange={(e) => setAt(e.target.value)}
        />
      </label>
      <label>
        {t('Cursor frequency (Hz)')}
        <input
          required
          inputMode="numeric"
          value={frequency}
          onChange={(e) => setFrequency(e.target.value)}
        />
      </label>
      <button>{t('Apply cursor')}</button>
      {cursor && (
        <button type="button" onClick={() => set()}>
          {t('Follow latest')}
        </button>
      )}
      {error && <p role="alert">{t(error)}</p>}
    </form>
  );
}
function SourcePlot({
  desk,
  session,
  row,
  at,
  frequency,
  pinned,
  pinnedHistory,
  select,
}: {
  desk: Desk;
  session: Session;
  row: DutyReading;
  at: string;
  frequency: number | null;
  pinned: boolean;
  pinnedHistory: ReturnType<typeof useDutyWaterfall>;
  select: (cursor: Cursor) => void;
}) {
  const { record, error } = useOriginal(desk, session, row);
  const history = useArchiveRead<Sweep[]>(
    desk.api,
    pinned
      ? undefined
      : base(session.id) +
          '/sweeps?' +
          new URLSearchParams({ stream_id: row.stream_id, limit: '24' }),
    pinned ? 0 : 5000,
  );
  const { sweep, rows } = useMemo(() => {
    const original = record && 'frequencies_hz' in record ? record : undefined;
    if (pinned)
      return {
        sweep: original ? prepareSweep(original).sweep : undefined,
        rows: pinnedHistory?.value?.rows ?? [],
      };
    const rows = new Map<string, Sweep>();
    for (const s of history?.value ?? []) {
      if (
        s.session_id === session.id &&
        s.stream_id === row.stream_id &&
        s.level_unit === 'dBm' &&
        normalizeUTC(s.interval.ended_at) <= normalizeUTC(at)
      )
        rows.set(s.id, s);
    }
    if (original) rows.set(original.id, original);
    return {
      sweep: original ? prepareSweep(original).sweep : undefined,
      rows: [...rows.values()]
        .sort((a, b) =>
          normalizeUTC(a.interval.ended_at).localeCompare(normalizeUTC(b.interval.ended_at)),
        )
        .slice(-24)
        .flatMap((s) => prepareSweep(s).sweep ?? []),
    };
  }, [record, history?.value, row.stream_id, session.id, at, pinned, pinnedHistory]);
  const settings = session.streams.find((s) => s.id === row.stream_id)?.settings;
  const band =
    typeof settings?.start_hz === 'number' && typeof settings.stop_hz === 'number'
      ? { low: settings.start_hz, high: settings.stop_hz }
      : undefined;
  return (
    <div className="duty-chart">
      <h3>
        {t('Spectrum window')} · {row.device}
      </h3>
      {error && <p role="alert">{t(error)}</p>}
      {sweep ? (
        <Spectrum
          sweep={sweep}
          cursorHz={frequency}
          onSelectPoint={(s, i) =>
            select({ at: s.interval.ended_at, frequency_hz: s.frequencies_hz[i] })
          }
        />
      ) : (
        <p className="duty-gap">{t('No verified sweep at this cursor')}</p>
      )}
      <h3>{t('Waterfall')}</h3>
      {(pinnedHistory?.error || history?.error) && (
        <p role="alert">{t(pinnedHistory?.error ?? history!.error!)}</p>
      )}
      {pinnedHistory?.value?.partial && (
        <p role="status">{t('Some archived sweeps exceed the waterfall read budget.')}</p>
      )}
      {rows.length > 0 ? (
        <>
          <Waterfall rows={rows} cursorHz={frequency} band={band} />
          <small>
            {utc(rows[0].interval.started_at)} – {utc(rows.at(-1)!.interval.ended_at)}
          </small>
          <details>
            <summary>{t('Select a waterfall row')}</summary>
            <ul className="duty-rows">
              {[...rows].reverse().map((s) => (
                <li key={s.id}>
                  <button
                    onClick={() =>
                      select({ at: s.interval.ended_at, frequency_hz: s.peak.frequency_hz })
                    }
                  >
                    {utc(s.interval.ended_at)} · {hz(s.peak.frequency_hz)}
                  </button>
                </li>
              ))}
            </ul>
          </details>
        </>
      ) : (
        <p className="duty-gap">
          {t(pinned && !pinnedHistory ? 'Loading' : 'No archived rows in the recent window')}
        </p>
      )}
    </div>
  );
}
const acquisitionPhases: Record<string, string> = {
  poll: 'Waiting for instrument response',
  commit: 'Saving measurement',
  preparing: 'Preparing instrument',
  idle: 'Worker idle',
  stopped: 'Worker stopped',
};
function ageText(raw: unknown) {
  const value = raw instanceof Float64 ? raw.value : raw;
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? value.toFixed(1) + ' ' + t('s')
    : undefined;
}
function workerAcquisition(worker: WorkerStatus | undefined) {
  const value = worker?.current?.acquisition;
  if (!value || typeof value !== 'object') return;
  const fields = value as Record<string, unknown>;
  const phase = fields.phase;
  if (typeof phase !== 'string' || !Object.hasOwn(acquisitionPhases, phase)) return;
  const freshness = fields.freshness;
  return {
    phase: t(acquisitionPhases[phase]),
    elapsed: ageText(fields.phase_elapsed_seconds),
    freshness:
      typeof freshness === 'string' && ['fresh', 'stale', 'missing'].includes(freshness)
        ? freshness
        : undefined,
    lastCommitAge: ageText(fields.last_commit_age_seconds),
  };
}
function workerLabel(
  worker: WorkerStatus | undefined,
  failed: boolean,
  loaded: boolean,
  acquisition: ReturnType<typeof workerAcquisition>,
) {
  if (failed) return t('Worker status unavailable');
  if (!loaded) return t('Loading');
  const fault =
    worker?.last_error ||
    ['error', 'degraded', 'disconnected', 'failed'].includes(worker?.state ?? '');
  if (acquisition)
    return [t(fault ? 'Instrument fault' : 'Worker now'), acquisition.phase, acquisition.elapsed]
      .filter(Boolean)
      .join(' · ');
  if (fault) return t('Instrument fault');
  return worker?.alive ? t('Receiving') : worker?.state ? t(worker.state) : t('Idle');
}
function Study({ desk, session, readOnly }: { desk: Desk; session: Session; readOnly: boolean }) {
  const path = base(session.id),
    replay = session.metadata?.replay === true;
  const [cursor, setCursor] = useState<Cursor>(),
    [original, setOriginal] = useState<DutyReading>(),
    [plot, setPlot] = useState('');
  const [evidenceRevision, setEvidenceRevision] = useState(0);
  const [queue, setQueue] = useState<DutyEvidence[]>([]),
    [revision, refresh] = useState(0);
  const query = cursor
    ? '?' + new URLSearchParams({ at: cursor.at, frequency_hz: String(cursor.frequency_hz) })
    : '';
  const evidence = useArchiveRead<DutyEvidence>(
    desk.api,
    path + '/duty-evidence' + query,
    cursor ? 0 : 3000,
    false,
    evidenceRevision,
  );
  useEffect(() => {
    if (
      !cursor ||
      !evidence?.code ||
      !['duty_evidence_busy', 'acquisition_pressure', 'archive_queue_full'].includes(evidence.code)
    )
      return;
    const timer = setTimeout(() => setEvidenceRevision((n) => n + 1), 1500);
    return () => clearTimeout(timer);
  }, [cursor, evidence]);
  const workers = useArchiveRead<WorkerStatus[]>(
    desk.api,
    replay || readOnly ? undefined : path + '/workers',
    4000,
    false,
    revision,
  );
  const report =
    evidence?.value && evidenceMatches(session, evidence.value, cursor)
      ? evidence.value
      : undefined;
  const analysisBusy = report?.analysis_state === 'deferred_analysis_busy';
  const deferred = analysisBusy || report?.analysis_state === 'deferred_acquisition_pressure';
  const plotStream =
    session.streams.find((s) => s.id === plot && s.role === 'spectrum_analyzer') ??
    session.streams.find((s) => s.role === 'spectrum_analyzer');
  const row = report?.sources.find((s) => s.stream_id === plotStream?.id);
  const pinnedHistory = useDutyWaterfall(desk.api, session.id, plotStream?.id, cursor?.at);
  const active = workers?.value?.some((w) => w.alive);
  const lastArchived = report?.sources
    .flatMap((r) => (r.interval ? [normalizeUTC(r.interval.ended_at)] : []))
    .sort()
    .at(-1);
  useEffect(() => {
    if (
      !report ||
      deferred ||
      evidence?.error ||
      !['candidate', 'corroborated_candidate'].includes(report.classification) ||
      report.frequency_hz === null
    )
      return;
    setQueue((previous) => {
      const identity = (r: DutyEvidence) =>
        JSON.stringify([
          r.frequency_hz,
          r.classification,
          r.sources.map((s) => [s.stream_id, s.source_id]),
        ]);
      if (previous.some((r) => identity(r) === identity(report))) return previous;
      return [report, ...previous].slice(0, 16);
    });
  }, [report, evidence?.error, deferred]);
  async function command(suffix: string, label: string) {
    await desk.run(label, () => desk.api.post(path + suffix, {}), []);
    refresh((r) => r + 1);
    await desk.reloadSessions().catch(() => {});
  }
  return (
    <>
      <div className="duty-plan">
        <div>
          <strong>{session.name}</strong> · {planLabel(session.metadata?.duty_plan)} ·{' '}
          {t(session.state)} {replay && <> · {t('Archive replay')}</>}
        </div>
        {!readOnly && !replay && physicalDutyAvailable(desk) && (
          <div className="actions">
            {session.state === 'draft' && (
              <button disabled={desk.busy} onClick={() => void command('/start', 'Start session')}>
                {t('Start session')}
              </button>
            )}
            {session.state === 'running' && (
              <>
                <button
                  disabled={
                    desk.busy ||
                    !workers?.value ||
                    session.streams.every((s) =>
                      workers.value?.some((w) => w.stream_id === s.id && w.alive),
                    )
                  }
                  onClick={() => void command('/workers/start', 'Start recording')}
                >
                  {t('Start recording')}
                </button>
                <button
                  disabled={desk.busy || !active}
                  onClick={() => void command('/workers/stop', 'Stop recording')}
                >
                  {t('Stop recording')}
                </button>
                <button
                  disabled={desk.busy}
                  onClick={() => void command('/stop', 'Finish session')}
                >
                  {t('Finish session')}
                </button>
              </>
            )}
          </div>
        )}
      </div>
      <section className="panel duty-location">
        <h2>{t('Measurement cursor')}</h2>
        <p className="duty-position">
          {report ? (
            <>
              {hz(report.frequency_hz)} <span>{utc(report.as_of)}</span>
            </>
          ) : (
            t('Awaiting archive measurements')
          )}
        </p>
        {!readOnly && !replay && desk.capabilities?.features.peak_checks === true && (
          <PeakCheck key={session.id} api={desk.api} session={session.id} evidence={report} />
        )}
        {lastArchived && report?.frequency_hz != null && (
          <button
            onClick={() => setCursor({ at: lastArchived, frequency_hz: report.frequency_hz! })}
          >
            {t('Use last archived time')}
          </button>
        )}
        <CursorForm key={JSON.stringify(cursor)} cursor={cursor} set={setCursor} />
        {evidence?.error && (
          <p role="alert">
            {t('Evidence refresh failed')} · {t(evidence.error)}{' '}
            <button onClick={() => setEvidenceRevision((n) => n + 1)}>{t('Retry')}</button>
          </p>
        )}
        {!!evidence?.value && !report && <p role="alert">{t('Source evidence mismatch')}</p>}
      </section>
      {report && (
        <>
          {deferred && (
            <section className="callout" role="status">
              <h3>{t('Baseline analysis deferred')}</h3>
              <p>
                {t(
                  analysisBusy
                    ? 'The analysis service is busy. Candidate assessment is pending.'
                    : 'Acquisition is busy. The core will assess candidates when baseline analysis resumes.',
                )}
              </p>
              {report.evidence_source === 'live_committed_heads' && (
                <p>
                  {t(
                    'The source cards show the latest committed originals available from each instrument.',
                  )}
                </p>
              )}
            </section>
          )}
          {report.acquisition_timing && (
            <p>
              {t('Gap between acquisition intervals')}{' '}
              {(report.acquisition_timing.gap_us / 1000).toFixed(3)} {t('ms')}
              {' · '}
              {t('Spread of interval midpoints')}{' '}
              {(report.acquisition_timing.midpoint_spread_us / 1000).toFixed(3)} {t('ms')}
              <br />
              {t('An analyzer interval covers a whole sweep.')}
            </p>
          )}
          <div className="duty-source-grid">
            {report.sources.map((r) => {
              const w = workers?.value?.find(
                (w) =>
                  w.stream_id === r.stream_id && (!w.session_id || w.session_id === session.id),
              );
              const acquisition = !workers?.error ? workerAcquisition(w) : undefined;
              const ar = r.source_kind === 'observation',
                stream = session.streams.find((s) => s.id === r.stream_id)!;
              return (
                <section className="panel duty-source" key={r.stream_id}>
                  <h3>{r.device}</h3>
                  {r.physical_profile?.firmware && (
                    <small>
                      {t('Firmware')} {r.physical_profile.firmware}
                      {r.physical_profile.input && <> · SMA {t(r.physical_profile.input)}</>}
                      {r.physical_profile.detector && (
                        <>
                          {' '}
                          · {t('Detector')} {r.physical_profile.detector}
                        </>
                      )}
                      {r.physical_profile.mode && <> · {r.physical_profile.mode}</>}
                    </small>
                  )}
                  <p>
                    {replay || readOnly
                      ? t('Archived source')
                      : workerLabel(w, !!workers?.error, !!workers?.value, acquisition)}{' '}
                    · {label(r.coverage)}
                  </p>
                  {acquisition?.freshness && (
                    <small>
                      {t('Last commit')} · {t(acquisition.freshness)}
                      {acquisition.lastCommitAge && <> · {acquisition.lastCommitAge}</>}
                    </small>
                  )}
                  {w?.last_error && <p role="alert">{w.last_error}</p>}
                  <strong className="duty-level">
                    {r.level ?? '—'} <small>{t(r.level_unit)}</small>
                  </strong>
                  <p>
                    {label(r.quality)}
                    {r.age_seconds != null && (
                      <>
                        {' '}
                        · {t('Age at cursor')} {r.age_seconds.toFixed(1)} {t('s')}
                      </>
                    )}
                  </p>
                  <p>{hz(r.frequency_hz)}</p>
                  {r.interval && (
                    <small>
                      {utc(r.interval.started_at)} – {utc(r.interval.ended_at)}
                    </small>
                  )}
                  {r.simulated === true && <small>{t('Training data')}</small>}
                  <small>
                    {t('Planned range')} ·{' '}
                    {ar ? (
                      hz(Number(stream.settings.frequency_hz))
                    ) : (
                      <>
                        {hz(Number(stream.settings.start_hz))} –{' '}
                        {hz(Number(stream.settings.stop_hz))}
                      </>
                    )}
                  </small>
                  {ar ? (
                    <small>{t('Lower raw S-meter counts indicate stronger reception.')}</small>
                  ) : (
                    <>
                      <small>
                        {t(r.settings_readback === true ? 'Reported RBW' : 'Recorded RBW')}{' '}
                        {hz(r.rbw_hz)}
                        {r.rbw_applied_state && (
                          <>
                            {' '}
                            · {t('Applied RBW')} {t(r.rbw_applied_state)}
                          </>
                        )}{' '}
                        · {t('Bin spacing')} {hz(r.step_hz)}
                      </small>
                      <small>
                        {t('Above neighbours')} {r.local_excess_db?.toFixed(1) ?? '—'} dB ·{' '}
                        {t('Neighbour bins')} {r.neighbor_bins ?? '—'} · {t('Flat sweep')}{' '}
                        {r.flat_sweep == null ? '—' : r.flat_sweep ? '✓' : '0'}
                      </small>
                      {!deferred && (
                        <small>
                          {t('Baseline P95')} {r.baseline_p95_dbm ?? '—'} dBm · MAD{' '}
                          {r.mad_db ?? '—'} dB · {t('Excess')} {r.excess_db ?? '—'} dB
                        </small>
                      )}
                    </>
                  )}
                  {r.threshold_db != null && (
                    <small>
                      {t('Threshold')} {r.threshold_db} dB · {r.region_kind && t(r.region_kind)}
                    </small>
                  )}
                  {!!r.baseline_source_ids?.length && (
                    <details>
                      <summary>
                        {t('Baseline sources')} · {r.baseline_source_ids.length}
                      </summary>
                      <ul className="duty-baseline-ids">
                        {r.baseline_source_ids.map((id) => (
                          <li key={id}>
                            <code>{id}</code>
                          </li>
                        ))}
                      </ul>
                    </details>
                  )}
                  <button disabled={!sourcePath(session.id, r)} onClick={() => setOriginal(r)}>
                    {t('Open original')} · {r.device}
                  </button>
                </section>
              );
            })}
          </div>
          <div className="duty-work">
            <section className="panel">
              <label>
                {t('Displayed analyzer')}
                <select value={row?.stream_id ?? ''} onChange={(e) => setPlot(e.target.value)}>
                  {report.sources
                    .filter((s) => s.source_kind === 'sweep')
                    .map((s) => (
                      <option value={s.stream_id} key={s.stream_id}>
                        {s.device}
                      </option>
                    ))}
                </select>
              </label>
              {row && (
                <SourcePlot
                  desk={desk}
                  session={session}
                  row={row}
                  at={report.as_of}
                  frequency={report.frequency_hz}
                  pinned={!!cursor}
                  pinnedHistory={pinnedHistory}
                  select={setCursor}
                />
              )}
            </section>
            <section className="panel duty-queue">
              <h2>{t('Recent review queue')}</h2>
              <p>
                {t('Core assessment')} ·{' '}
                <strong>
                  {deferred ? t('Candidate assessment pending') : label(report.classification)}
                </strong>
              </p>
              <small>
                {t(
                  'Up to 16 candidate results seen on this desk. Select one to revisit its UTC and frequency.',
                )}
              </small>
              {queue.length ? (
                <ol>
                  {queue.map((entry, i) => (
                    <li key={i}>
                      <button
                        onClick={() =>
                          setCursor({ at: entry.as_of, frequency_hz: entry.frequency_hz! })
                        }
                      >
                        {label(entry.classification)} · {hz(entry.frequency_hz)}
                        <small>{utc(entry.as_of)}</small>
                      </button>
                    </li>
                  ))}
                </ol>
              ) : (
                !deferred && <p>{t('No candidates in this view')}</p>
              )}
            </section>
          </div>
        </>
      )}
      {original && (
        <Original
          desk={desk}
          session={session}
          row={original}
          close={() => setOriginal(undefined)}
        />
      )}
    </>
  );
}
export function physicalDutyAvailable(desk: Desk) {
  const features = desk.capabilities?.features;
  return (
    features?.explicit_serial_adapters === true &&
    features?.rf_explorer_3g_spectrum === true &&
    features?.rf_explorer_10khz_survey === true
  );
}
export function ThreeInstrumentDesk({
  desk,
  prepare = false,
  readOnly = false,
}: {
  desk: Desk;
  prepare?: boolean;
  readOnly?: boolean;
}) {
  const [id, setId] = useState(() => remember('three-instrument-session', '')),
    [wizard, setWizard] = useState(prepare);
  const physical = !readOnly && physicalDutyAvailable(desk);
  const [receipt, setReceipt] = useState<Session>();
  const sessions = desk.sessions.filter(isDutySession);
  if (receipt && !sessions.some((s) => s.id === receipt.id)) sessions.unshift(receipt);
  useEffect(() => {
    if (receipt && desk.sessions.some((s) => s.id === receipt.id)) setReceipt(undefined);
  }, [desk.sessions, receipt]);
  const session = sessions.find((s) => s.id === id);
  function select(id: string) {
    setId(id);
    save('three-instrument-session', id);
  }
  return (
    <main id="main" className="three-instrument">
      <div className="page-heading">
        <h1 data-testid="workspace-heading">{t('Three-instrument desk')}</h1>
        {physical && (
          <button
            className="primary"
            disabled={!desk.connected || desk.busy}
            onClick={() => setWizard(true)}
          >
            {t('Prepare three instruments')}
          </button>
        )}
      </div>
      <label>
        {t('Three-instrument session')}
        <select
          value={session?.id ?? ''}
          onChange={(e) => select(e.target.value)}
          disabled={desk.busy}
        >
          <option value="">{t('Select a session')}</option>
          {sessions.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name} · {planLabel(s.metadata?.duty_plan)}
            </option>
          ))}
        </select>
      </label>
      <div className="actions">
        <button
          disabled={desk.busy}
          onClick={() => void desk.run('Refresh sessions', desk.reloadSessions, [])}
        >
          {t('Refresh sessions')}
        </button>
      </div>
      {desk.action.state === 'Error' && <p role="alert">{t(desk.action.text)}</p>}
      {session &&
        session.metadata?.room_visit != null &&
        desk.capabilities?.features.room_visit_comparison === true && (
          <RoomComparisonPanel
            key={'survey:' + session.id}
            desk={desk}
            current={session}
            sessions={sessions}
          />
        )}
      {session ? (
        <Study key={session.id} desk={desk} session={session} readOnly={readOnly} />
      ) : (
        <p>
          {t(
            physical
              ? 'Choose a saved session or prepare tinySA Ultra, RF Explorer 3G Combo and AR-DV1.'
              : 'Select a three-instrument archive replay on this core.',
          )}
        </p>
      )}
      {wizard && physical && (
        <ThreeInstrumentSetup
          desk={desk}
          close={() => setWizard(false)}
          created={(s) => {
            setReceipt(s);
            select(s.id);
            setWizard(false);
          }}
        />
      )}
    </main>
  );
}
