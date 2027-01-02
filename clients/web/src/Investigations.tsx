import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import type { Api } from './api';
import { hz, titleCase, utc } from './components';
import { localNumber, useLocale } from './i18n';
import { InvestigationPolicy } from './InvestigationPolicies';
import {
  CANDIDATE_STATES,
  PAGE_SIZE,
  POLICIES,
  POLL_MS,
  canFinish,
  candidateBody,
  candidatePath,
  defaultSession,
  investigationPath,
  isActive,
  isOpen,
  message,
  orderInvestigations,
  parseHz,
  parseNumber,
  radioStreams,
  readQueue,
  receivers,
  sessionEnded,
  sessionPath,
  streamName,
  type Candidate,
  type Hz,
  type Investigation,
  type QueueSnapshot,
} from './investigation-queue';
import { label, t } from './investigations-text';
import type { Session, Stream } from './types';
import './Investigations.css';

type Features = Record<string, unknown>;
type Run = (path: string, body?: unknown) => Promise<boolean>;
interface Props {
  api: Api;
  features: Features;
  /** Active session of the selected monitoring project. */
  guarded?: string;
}

const joined = (parts: unknown[]) => parts.filter(Boolean).join(' · ');
const note = (text: string) => <p className="inv-note">{text}</p>;
const readFailure = (error: string) => (
  <p className="inv-error" role="alert">
    {t('Could not refresh: {error}', { error })}
  </p>
);

export function Investigations(props: Props) {
  useLocale();
  const [open, setOpen] = useState(false);
  const title = t('Candidates, queue and automation');
  return (
    <section className="panel investigations" aria-label={title}>
      <div className="inv-row inv-head">
        <h2>{title}</h2>
        <button aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? t('Hide queue') : t('Open queue')}
        </button>
      </div>
      {open && <SessionPicker {...props} />}
    </section>
  );
}

function SessionPicker({ api, features, guarded }: Props) {
  const [sessions, setSessions] = useState<Session[]>();
  const [chosen, setChosen] = useState('');
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    api.get<Session[]>('/sessions', controller.signal).then(
      (list) => {
        if (controller.signal.aborted) return;
        const usable = (Array.isArray(list) ? list : []).filter(
          (session) => radioStreams(session).length > 0,
        );
        setSessions(usable);
        setError('');
        // Pin the choice so a reload never moves the operator to another session.
        setChosen((old) =>
          usable.some((s) => s.id === old) ? old : (defaultSession(usable, guarded)?.id ?? ''),
        );
      },
      (failure) => {
        if (!controller.signal.aborted) setError(message(failure));
      },
    );
    return () => controller.abort();
  }, [api, guarded, revision]);

  return (
    <div className="inv-stack">
      <div className="inv-row">
        {sessions && sessions.length > 0 && (
          <label className="inv-picker">
            {t('Queue session')}
            <select value={chosen} onChange={(event) => setChosen(event.target.value)}>
              {sessions.map((session) => (
                <option key={session.id} value={session.id}>
                  {session.name} · {titleCase(session.state)}
                </option>
              ))}
            </select>
          </label>
        )}
        <button onClick={() => setRevision((value) => value + 1)}>{t('Reload sessions')}</button>
      </div>
      {error && readFailure(error)}
      {!sessions && !error && note(t('Loading…'))}
      {sessions?.length === 0 && note(t('No sessions with radio streams yet.'))}
      {chosen && (
        <SessionQueue
          key={chosen}
          api={api}
          features={features}
          id={chosen}
          guarded={chosen === guarded}
        />
      )}
    </div>
  );
}

function Form({
  submit,
  close,
  busy,
  action,
  problem,
  children,
}: {
  submit: () => void;
  close: () => void;
  busy: boolean;
  action: string;
  problem?: string | false;
  children: ReactNode;
}) {
  return (
    <form
      className="inv-form"
      onSubmit={(event: FormEvent) => {
        event.preventDefault();
        if (!busy) submit();
      }}
    >
      <div className="inv-fields">{children}</div>
      {problem && (
        <p className="inv-error" role="alert">
          {problem}
        </p>
      )}
      <div className="inv-row">
        <button type="submit" className="primary" disabled={busy}>
          {action}
        </button>
        <button type="button" onClick={close}>
          {t('Back')}
        </button>
      </div>
    </form>
  );
}

interface FieldProps {
  name: string;
  value: string;
  change: (value: string) => void;
}

function Field({ name, value, change, numeric = true }: FieldProps & { numeric?: boolean }) {
  return (
    <label>
      {name}
      <input
        inputMode={numeric ? 'decimal' : 'text'}
        value={value}
        onChange={(event) => change(event.target.value)}
      />
    </label>
  );
}

function StreamField({
  name,
  session,
  streams,
  value,
  change,
}: FieldProps & { session: Session; streams: Stream[] }) {
  return (
    <label>
      {name}
      <select value={value} onChange={(event) => change(event.target.value)}>
        {streams.map((stream) => (
          <option key={stream.id} value={stream.id}>
            {streamName(session, stream.id)}
          </option>
        ))}
      </select>
    </label>
  );
}

function Heading({
  frequency,
  state,
  children,
}: {
  frequency: Hz;
  state: string;
  children: ReactNode;
}) {
  const locale = useLocale();
  return (
    <div className="inv-row inv-head">
      <div className="inv-row">
        <strong>{hz(frequency)}</strong>
        <span className={`inv-tag ${state}`}>{label(state, locale)}</span>
      </div>
      {children && <div className="inv-row">{children}</div>}
    </div>
  );
}

interface RowProps {
  session: Session;
  run: Run;
  busy: boolean;
}
type FormProps = RowProps & { close: () => void };

function CandidateForm({ session, run, busy, close }: FormProps) {
  const streams = radioStreams(session);
  const [source, setSource] = useState(streams[0].id);
  const [frequency, setFrequency] = useState('');
  const [bandwidth, setBandwidth] = useState('');
  const [level, setLevel] = useState('');
  const [wrong, setWrong] = useState(false);
  const stream = streams.find((item) => item.id === source) ?? streams[0];
  return (
    <Form
      action={t('Save')}
      busy={busy}
      close={close}
      problem={wrong && t('Enter whole positive Hz and a numeric level.')}
      submit={() => {
        const body = candidateBody(stream, { frequency, bandwidth, level });
        setWrong(!body);
        if (body) void run(sessionPath(session.id, 'candidates'), body).then((ok) => ok && close());
      }}
    >
      <StreamField
        name={t('Source stream')}
        session={session}
        streams={streams}
        value={stream.id}
        change={(id) => {
          setSource(id);
          // A level typed in one unit must not be saved under another.
          setLevel('');
        }}
      />
      <Field name={t('Frequency, Hz')} value={frequency} change={setFrequency} />
      <Field name={t('Bandwidth, Hz (optional)')} value={bandwidth} change={setBandwidth} />
      <Field
        name={t('Peak level, {unit} (optional)', { unit: stream.level_unit })}
        value={level}
        change={setLevel}
      />
      <p className="inv-note inv-wide">{t('The candidate is stamped with the current time.')}</p>
    </Form>
  );
}

function QueueForm({ session, run, busy, close, candidate }: FormProps & { candidate: Candidate }) {
  const targets = receivers(session);
  const [target, setTarget] = useState(targets[0].id);
  const [frequency, setFrequency] = useState(String(candidate.center_frequency_hz));
  const [mode, setMode] = useState('');
  const [priority, setPriority] = useState('0');
  const [wrong, setWrong] = useState(false);
  return (
    <Form
      action={t('Queue')}
      busy={busy}
      close={close}
      problem={wrong && t('Enter whole positive Hz and a whole priority from 0.')}
      submit={() => {
        const targetHz = parseHz(frequency);
        const rank = parseNumber(priority, 0, Number.MAX_SAFE_INTEGER, true);
        setWrong(targetHz === undefined || rank === undefined);
        if (targetHz === undefined || rank === undefined) return;
        const body = {
          target_stream_id: target,
          target_frequency_hz: targetHz,
          priority: rank,
          ...(mode.trim() ? { mode: mode.trim() } : {}),
        };
        void run(candidatePath(session.id, candidate.id, 'investigations'), body).then(
          (ok) => ok && close(),
        );
      }}
    >
      <StreamField
        name={t('Receiver')}
        session={session}
        streams={targets}
        value={target}
        change={setTarget}
      />
      <Field name={t('Frequency, Hz')} value={frequency} change={setFrequency} />
      <Field name={t('Mode (optional)')} value={mode} change={setMode} numeric={false} />
      <Field name={t('Priority')} value={priority} change={setPriority} />
    </Form>
  );
}

function CandidateRow({
  candidate,
  free,
  ...row
}: RowProps & { candidate: Candidate; free: boolean }) {
  const { session, run, busy } = row;
  const [mode, setMode] = useState<'idle' | 'queue' | 'dismiss'>('idle');
  const close = () => setMode('idle');
  const canQueue = free && !sessionEnded(session) && receivers(session).length > 0;
  const { peak_level: peak, bandwidth_hz: bandwidth, score } = candidate;
  return (
    <li className="inv-item" data-candidate-id={candidate.id}>
      <Heading frequency={candidate.center_frequency_hz} state={candidate.state}>
        {free &&
          mode !== 'queue' &&
          (mode === 'dismiss' ? (
            <>
              <button
                disabled={busy}
                onClick={() =>
                  void run(candidatePath(session.id, candidate.id, 'dismiss')).then(close)
                }
              >
                {t('Confirm dismissal')}
              </button>
              <button onClick={close}>{t('Back')}</button>
            </>
          ) : (
            <>
              {canQueue && (
                <button disabled={busy} onClick={() => setMode('queue')}>
                  {t('Queue')}
                </button>
              )}
              <button disabled={busy} onClick={() => setMode('dismiss')}>
                {t('Dismiss')}
              </button>
            </>
          ))}
      </Heading>
      {note(
        joined([
          streamName(session, candidate.source_stream_id),
          utc(candidate.interval.started_at),
          peak != null && `${t('Peak')}: ${localNumber(peak)} ${candidate.level_unit}`,
          bandwidth != null && `${t('Bandwidth')}: ${hz(bandwidth)}`,
          score != null && `${t('Score')}: ${localNumber(score)}`,
        ]),
      )}
      {canQueue && mode === 'queue' && <QueueForm {...row} candidate={candidate} close={close} />}
    </li>
  );
}

const jobSummary = (session: Session, job: Investigation) =>
  joined([
    streamName(session, job.target_stream_id),
    job.mode,
    `${t('Priority')}: ${job.priority}`,
  ]);

function JobRow({
  job,
  manual,
  occupied,
  session,
  run,
  busy,
}: RowProps & { job: Investigation; manual: boolean; occupied: boolean }) {
  const [failing, setFailing] = useState(false);
  const [reason, setReason] = useState('');
  const act = (action: string, body?: unknown) =>
    void run(investigationPath(session.id, job.id, action), body);
  const results = job.result_observation_ids?.length ?? 0;
  return (
    <li className="inv-item" data-investigation-id={job.id}>
      <Heading frequency={job.target_frequency_hz} state={job.state}>
        {isOpen(job) && (
          <>
            {job.state === 'queued' && manual && (
              <button
                className="primary"
                disabled={busy || occupied || session.state !== 'running'}
                onClick={() => act('start')}
              >
                {t('Start')}
              </button>
            )}
            {canFinish(job) && (
              <button className="primary" disabled={busy} onClick={() => act('complete')}>
                {t('Complete')}
              </button>
            )}
            <button disabled={busy} onClick={() => act('cancel')}>
              {t('Cancel')}
            </button>
            <button disabled={busy} onClick={() => setFailing(true)}>
              {t('Mark failed')}
            </button>
          </>
        )}
      </Heading>
      {note(
        joined([
          jobSummary(session, job),
          utc(job.started_at ?? job.created_at) + (job.ended_at ? ` — ${utc(job.ended_at)}` : ''),
          results > 0 && `${t('Observations')}: ${results}`,
          job.state === 'queued' && occupied && t('Receiver is busy'),
        ]),
      )}
      {job.error && <p className="inv-error">{job.error}</p>}
      {failing && isOpen(job) && (
        <Form
          action={t('Mark failed')}
          busy={busy}
          close={() => setFailing(false)}
          submit={() => {
            if (reason.trim()) act('fail', { error: reason.trim() });
          }}
        >
          <Field name={t('Failure reason')} value={reason} change={setReason} numeric={false} />
        </Form>
      )}
    </li>
  );
}

function SessionQueue({
  api,
  features,
  id,
  guarded,
}: {
  api: Api;
  features: Features;
  id: string;
  guarded: boolean;
}) {
  const locale = useLocale();
  const [snapshot, setSnapshot] = useState<QueueSnapshot>();
  const [filter, setFilter] = useState('');
  const [page, setPage] = useState(0);
  const [readError, setReadError] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState(false);
  const [all, setAll] = useState(false);
  const [next, setNext] = useState<Investigation | null>();
  const [revision, setRevision] = useState(0);
  const working = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const value = await readQueue(api, id, filter, page, controller.signal);
        if (!controller.signal.aborted && !working.current) {
          if (page > 0 && value.candidates.length === 0) return setPage(page - 1);
          setSnapshot(value);
          setReadError('');
        }
      } catch (failure) {
        if (!controller.signal.aborted) setReadError(message(failure));
      }
      if (!controller.signal.aborted) timer = setTimeout(poll, POLL_MS);
    };
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [api, id, filter, page, revision]);

  const work = async (task: () => Promise<void>) => {
    if (working.current) return false;
    working.current = true;
    setBusy(true);
    setError('');
    setNext(undefined);
    try {
      await task();
      return true;
    } catch (failure) {
      setError(message(failure));
      return false;
    } finally {
      working.current = false;
      setBusy(false);
      setRevision((value) => value + 1);
    }
  };
  const run: Run = (path, body) =>
    work(async () => {
      const result = await api.post<Partial<Investigation> | null>(path, body);
      // A failed tune is a successful request that returns the failed investigation.
      if (result?.state === 'failed' && !path.endsWith('/fail'))
        setError(t('Investigation failed: {error}', { error: result.error ?? '' }));
    });
  const suggest = () =>
    work(async () =>
      setNext(await api.get<Investigation | null>(sessionPath(id, 'investigations/next'))),
    );

  if (!snapshot) return readError ? readFailure(readError) : note(t('Loading…'));

  const { session, candidates, more, investigations } = snapshot;
  const row = { session, run, busy };
  const open = investigations.filter(isOpen);
  const taken = new Set(open.map((job) => job.candidate_id));
  const occupied = new Set(open.filter(isActive).map((job) => job.target_stream_id));
  const ordered = orderInvestigations(investigations);
  const shown = all ? ordered : ordered.slice(0, Math.max(PAGE_SIZE, open.length));
  const policies = POLICIES.filter((spec) => features[spec.feature] === true);
  const running = session.state === 'running';
  const ended = sessionEnded(session);
  const warning = running
    ? guarded && t('While guard holds this session, the core may refuse starts and automation.')
    : ended
      ? t('The session has ended. History is available.')
      : t('Start the session to run investigations.');

  return (
    <div className="inv-stack">
      {readError && readFailure(readError)}
      {error && (
        <p className="inv-error inv-banner" role="alert">
          {error}
        </p>
      )}
      {warning && <p className="inv-warning">{warning}</p>}
      <div className="inv-columns">
        <section className="inv-card" aria-label={t('Candidates')}>
          <div className="inv-row inv-head">
            <h3>{t('Candidates')}</h3>
            <div className="inv-row">
              <select
                aria-label={t('Candidate state')}
                value={filter}
                onChange={(event) => {
                  setFilter(event.target.value);
                  setPage(0);
                }}
              >
                <option value="">{t('All')}</option>
                {CANDIDATE_STATES.map((state) => (
                  <option key={state} value={state}>
                    {label(state, locale)}
                  </option>
                ))}
              </select>
              {!ended && !adding && (
                <button onClick={() => setAdding(true)}>{t('Add candidate')}</button>
              )}
            </div>
          </div>
          {adding && !ended && <CandidateForm {...row} close={() => setAdding(false)} />}
          {receivers(session).length === 0 && note(t('This session has no receiver.'))}
          {candidates.length === 0 && note(t('No candidates.'))}
          <ul className="inv-list">
            {candidates.map((candidate) => (
              <CandidateRow
                key={candidate.id}
                {...row}
                candidate={candidate}
                free={
                  (candidate.state === 'new' || candidate.state === 'queued') &&
                  !taken.has(candidate.id)
                }
              />
            ))}
          </ul>
          {(page > 0 || more) && (
            <div className="inv-row">
              <button disabled={page === 0} onClick={() => setPage(page - 1)}>
                {t('Earlier page')}
              </button>
              <span>{t('Page {page}', { page: page + 1 })}</span>
              <button disabled={!more} onClick={() => setPage(page + 1)}>
                {t('Later page')}
              </button>
            </div>
          )}
        </section>
        <section className="inv-card" aria-label={t('Investigations')}>
          <div className="inv-row inv-head">
            <h3>{t('Investigations')}</h3>
            {features.semi_automatic_handoff === true && (
              <button disabled={busy || !running} onClick={() => void suggest()}>
                {t('Suggest next')}
              </button>
            )}
          </div>
          {next === null && note(t('The queue is empty.'))}
          {next && (
            <div className="inv-form" role="group" aria-label={t('Next in queue')}>
              <p>
                {t('Next in queue')}: <strong>{hz(next.target_frequency_hz)}</strong>
              </p>
              {note(jobSummary(session, next))}
              <div className="inv-row">
                <button
                  className="primary"
                  disabled={busy}
                  onClick={() =>
                    void run(sessionPath(id, 'investigations/start-next'), {
                      investigation_id: next.id,
                      confirm: true,
                    })
                  }
                >
                  {t('Confirm and tune')}
                </button>
                <button onClick={() => setNext(undefined)}>{t('Back')}</button>
              </div>
            </div>
          )}
          {ordered.length === 0 && note(t('No investigations.'))}
          <ul className="inv-list">
            {shown.map((job) => (
              <JobRow
                key={job.id}
                {...row}
                job={job}
                manual={features.manual_investigation_handoff === true}
                occupied={occupied.has(job.target_stream_id)}
              />
            ))}
          </ul>
          {shown.length < ordered.length && (
            <button onClick={() => setAll(true)}>
              {t('Show all ({count})', { count: ordered.length })}
            </button>
          )}
        </section>
      </div>
      {policies.length > 0 && (
        <>
          <h3>{t('Automation')}</h3>
          {note(t('Policies apply to this session only and reset when the core restarts.'))}
          <div className="inv-policies">
            {policies.map((spec) => (
              <InvestigationPolicy key={spec.kind} api={api} session={session} spec={spec} />
            ))}
          </div>
        </>
      )}
    </div>
  );
}
