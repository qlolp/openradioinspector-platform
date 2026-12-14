import { useState } from 'react';
import { ZS407_RECEIVE } from './api';
import { Spectrum } from './charts';
import { Modal, hz, titleCase, utc } from './components';
import { t } from './i18n';
import { decimate } from './pipeline';
import { useArchiveRead } from './RfExplorerOriginals';
import type { Session, Sweep, WorkerStatus } from './types';
import { type Desk, message } from './useDesk';
import { encodePathSegment } from './wire';
import { isZs407Session, zs407Session } from './zs407';

export function Zs407Receive({ desk }: { desk: Desk }) {
  const [open, setOpen] = useState(false);
  const features = desk.capabilities?.features;
  if (features?.explicit_serial_adapters !== true || features.tinysa_zs407_receive !== true)
    return null;
  const sessions = desk.sessions.filter(isZs407Session);
  const running = sessions.find((s) => s.state === 'running');
  return (
    <>
      <button
        type="button"
        aria-haspopup="dialog"
        disabled={desk.busy || !desk.connected}
        onClick={() => setOpen(true)}
      >
        {running ? t('ZS407 · open session') : t('ZS407 receive')}
      </button>
      {open && (
        <ReceiveDialog
          desk={desk}
          sessions={sessions}
          initial={running?.id ?? ''}
          close={() => setOpen(false)}
        />
      )}
    </>
  );
}

function ReceiveDialog({
  desk,
  sessions,
  initial,
  close,
}: {
  desk: Desk;
  sessions: Session[];
  initial: string;
  close: () => void;
}) {
  const [choice, choose] = useState(initial);
  const [created, setCreated] = useState<Session>();
  const [revision, setRevision] = useState(0);
  const [form, setForm] = useState({
    name: 'tinySA ULTRA+ ZS407',
    analyzerPort: '',
    startHz: 88000000,
    stopHz: 108000000,
    points: 201,
    rbwHz: 30000,
  });
  const ports = useArchiveRead<{ ports: string[] }>(
    desk.api,
    !choice && desk.capabilities?.features.serial_port_candidates === true
      ? '/serial-ports'
      : undefined,
  );
  const available =
    created && !sessions.some((s) => s.id === created.id) ? [created, ...sessions] : sessions;
  const session = available.find((s) => s.id === choice);
  const blocked = desk.busy || !desk.connected;
  const graceful = desk.capabilities?.features.graceful_device_stop === true;
  let problem = '';
  try {
    zs407Session(form);
  } catch (e) {
    problem = message(e);
  }
  async function refresh() {
    setRevision((n) => n + 1);
    await desk.reloadSessions();
  }
  async function start() {
    if (blocked || choice || !graceful) return;
    await desk.run(
      'Start ZS407 reception',
      async () => {
        const request = zs407Session(form);
        try {
          const saved = await desk.api.post<Session>('/sessions', request);
          const source = request.streams[0],
            actual = saved.streams[0];
          if (
            !isZs407Session(saved) ||
            saved.state !== 'draft' ||
            actual.port !== source.port ||
            !['start_hz', 'stop_hz', 'points', 'rbw_hz'].every(
              (k) => actual.settings[k] === source.settings[k],
            )
          )
            throw Error('Source evidence mismatch');
          setCreated(saved);
          choose(saved.id);
          const path = '/sessions/' + encodePathSegment(saved.id);
          await desk.api.post(path + '/start');
          setCreated({ ...saved, state: 'running' });
          await desk.api.post(path + '/streams/' + encodePathSegment(actual.id) + '/start');
        } finally {
          await refresh();
        }
      },
      [],
    );
  }
  async function stop() {
    if (blocked || !session || session.state !== 'running' || !graceful) return;
    await desk.run(
      'Stop ZS407 reception',
      async () => {
        const path = '/sessions/' + encodePathSegment(session.id);
        try {
          const result = await desk.api.post<WorkerStatus>(
            path + '/streams/' + encodePathSegment(session.streams[0].id) + '/stop',
            { mode: 'graceful' },
          );
          if (
            result.session_id !== session.id ||
            result.stream_id !== session.streams[0].id ||
            result.alive !== false
          )
            throw Error('Wait for the core to confirm that the stream has stopped.');
          await desk.api.post(path + '/stop');
          setCreated({ ...session, state: 'stopped' });
        } finally {
          await refresh();
        }
      },
      [],
    );
  }
  return (
    <Modal
      label={t('ZS407 receive')}
      wide
      close={() => {
        if (!desk.busy) close();
      }}
    >
      <h2>tinySA ULTRA+ ZS407</h2>
      <p className="muted">
        {t(
          'Single-window reception only. No scan plans, guard or manual control. Closing this window leaves reception running.',
        )}
      </p>
      <label>
        {t('Receive session')}
        <select value={choice} disabled={blocked} onChange={(e) => choose(e.target.value)}>
          <option value="">{t('New ZS407 session')}</option>
          {available.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name} · {s.streams[0].port} · {titleCase(s.state)} · {s.id}
            </option>
          ))}
        </select>
      </label>
      {session ? (
        <>
          <Readings key={session.id + '/' + revision} desk={desk} session={session} />
          {session.state === 'running' && (
            <button type="button" disabled={blocked || !graceful} onClick={() => void stop()}>
              {t('Stop ZS407 reception')}
            </button>
          )}
        </>
      ) : (
        !choice && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void start();
            }}
          >
            <div className="form-grid">
              <label>
                {t('Session name')}
                <input
                  required
                  maxLength={200}
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                />
              </label>
              <label>
                {t('tinySA serial port')}
                <input
                  required
                  list="zs407-ports"
                  placeholder={t('/dev/ttyACM0 or COM3')}
                  value={form.analyzerPort}
                  onChange={(e) => setForm({ ...form, analyzerPort: e.target.value })}
                />
              </label>
              <datalist id="zs407-ports">
                {ports?.value?.ports.map((port) => (
                  <option key={port} value={port} />
                ))}
              </datalist>
              {(['startHz', 'stopHz', 'points'] as const).map((k) => (
                <label key={k}>
                  {t(
                    k === 'points'
                      ? 'Points'
                      : k === 'startHz'
                        ? 'Start frequency (Hz)'
                        : 'Stop frequency (Hz)',
                  )}
                  <input
                    type="number"
                    min={k === 'points' ? 2 : 100000}
                    max={k === 'points' ? 290 : 800000000}
                    step="1"
                    required
                    value={form[k] || ''}
                    onChange={(e) => setForm({ ...form, [k]: Number(e.target.value) })}
                  />
                </label>
              ))}
              <label>
                {t('Requested RBW')}
                <select
                  value={form.rbwHz}
                  onChange={(e) => setForm({ ...form, rbwHz: Number(e.target.value) })}
                >
                  <option value={10000}>{t('10 kHz')}</option>
                  <option value={30000}>{t('30 kHz')}</option>
                </select>
              </label>
            </div>
            <p>
              {t(
                'The core checks the model and firmware before setup. Use 100 kHz–800 MHz and 2–290 points.',
              )}
            </p>
            {form.analyzerPort && problem && (
              <p className="error-text" role="alert">
                {t(problem)}
              </p>
            )}
            <button type="submit" className="primary" disabled={blocked || !!problem || !graceful}>
              {t('Start ZS407 reception')}
            </button>
          </form>
        )
      )}
      {!graceful && <p role="alert">{t('This core does not support graceful stop.')}</p>}
      {desk.action.state === 'Error' && (
        <p role="alert" className="error-text">
          {t(desk.action.text)}
        </p>
      )}
      <div className="actions">
        <button
          type="button"
          disabled={blocked}
          onClick={() => void desk.run('Refresh sessions', refresh, [])}
        >
          {t('Refresh sessions')}
        </button>
        <button type="button" disabled={desk.busy} onClick={close}>
          {t('Close')}
        </button>
      </div>
    </Modal>
  );
}

function Readings({ desk, session }: { desk: Desk; session: Session }) {
  const stream = session.streams[0];
  const path = '/sessions/' + encodePathSegment(session.id);
  const poll = session.state === 'running' ? 1500 : 0;
  const statuses = useArchiveRead<WorkerStatus[]>(desk.api, path + '/workers', poll);
  const data = useArchiveRead<Sweep[]>(
    desk.api,
    path + '/sweeps?' + new URLSearchParams({ stream_id: stream.id, limit: '1' }),
    poll,
  );
  const worker = statuses?.error
    ? undefined
    : statuses?.value?.find((w) => w.stream_id === stream.id && w.session_id === session.id);
  const source = data?.value?.at(-1);
  let plot,
    error = statuses?.error || data?.error || worker?.last_error;
  if (source && !data?.error) {
    try {
      if (
        source.session_id !== session.id ||
        source.stream_id !== stream.id ||
        source.level_unit !== 'dBm' ||
        source.settings?.receive_profile !== ZS407_RECEIVE ||
        source.settings.adapter !== 'tinysa-serial' ||
        source.settings.simulated !== false
      )
        throw Error('Source evidence mismatch');
      plot = decimate(source);
    } catch (e) {
      error = message(e);
    }
  }
  return (
    <>
      <p>
        {stream.port} · {hz(Number(stream.settings.start_hz))} –{' '}
        {hz(Number(stream.settings.stop_hz))} ·{' '}
        {worker
          ? titleCase(worker.state)
          : session.state === 'running'
            ? t('Not reported by the core')
            : titleCase(session.state)}{' '}
        · {t('Sweeps')} {worker?.measurements ?? '—'}
      </p>
      {error && (
        <p role="alert" className="error-text">
          {t(error)}
        </p>
      )}
      {plot && (
        <>
          <p>
            {t('Latest archived sweep')} · {utc(plot.interval.ended_at)}
          </p>
          <Spectrum sweep={plot} />
        </>
      )}
    </>
  );
}
