import { useCallback, useEffect, useRef, useState } from 'react';
import type { Api } from './api';
import { useLocale, type Locale } from './i18n';
import {
  formatScalar,
  listSensors,
  ownsSensor,
  readSensor,
  scalarSensors,
  scalarText,
  sensorState,
  startableDrivers,
  startSensor,
  stopSensor,
  trendPoints,
  type ScalarMeasurement,
  type ScalarSensor,
  type ScalarSnapshot,
  type SensorStream,
} from './scalar-sensors';
import { driverText, parseDriverCatalog, type SensorDriver } from './sensor-drivers';
import type { Session } from './types';
import './ScalarSensors.css';

const POLL_MS = 1500;
const LIST_POLL_MS = 5000;
const stamp = (value: string) =>
  value
    .replace('T', ' ')
    .replace(/(\.\d{3})\d*Z$/, '$1')
    .replace(/Z$/, '');

function Quality({ item, locale }: { item: ScalarMeasurement; locale: Locale }) {
  return (
    <span className={`scalar-quality ${item.quality}`}>{scalarText(locale)(item.quality)}</span>
  );
}

function SensorCard({
  api,
  sensor,
  driver,
  onChanged,
}: {
  api: Api;
  sensor: ScalarSensor;
  driver?: SensorDriver;
  onChanged: () => Promise<void>;
}) {
  const locale = useLocale();
  const text = scalarText(locale);
  const { label } = driverText(locale);
  const [snapshot, setSnapshot] = useState<ScalarSnapshot>();
  const [failed, setFailed] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const sessionId = sensor.session.id,
    streamId = sensor.stream.id;

  useEffect(() => {
    const abort = new AbortController();
    const target = {
      key: '',
      session: { id: sessionId },
      stream: { id: streamId },
    } as ScalarSensor;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      let again = true;
      try {
        const next = await readSensor(api, target, abort.signal);
        if (abort.signal.aborted) return;
        setSnapshot(next);
        setFailed(false);
        again = next.session.state === 'running' || next.session.state === 'draft';
      } catch {
        if (abort.signal.aborted) return;
        setFailed(true);
      }
      if (again) timer = setTimeout(() => void read(), POLL_MS);
    };
    void read();
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [api, sessionId, streamId, revision]);

  async function stop() {
    setBusy(true);
    setError('');
    try {
      await stopSensor(api, sensor);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
    await onChanged().catch(() => undefined);
    setRevision((n) => n + 1);
    setBusy(false);
  }

  const name = (channel: string) =>
    label(driver?.channels.find((item) => item.id === channel)?.title ?? channel);
  const order = (channel: string) => {
    const index = driver?.channels.findIndex((item) => item.id === channel) ?? -1;
    return index < 0 ? Number.MAX_SAFE_INTEGER : index;
  };
  const state = snapshot && sensorState(snapshot);
  const session = snapshot?.session ?? sensor.session;
  const synthetic = sensor.stream.simulated;
  return (
    <article className="scalar-card" aria-label={sensor.stream.device}>
      <div className="scalar-row">
        <h3>{label(sensor.stream.device)}</h3>
        {synthetic && <span className="scalar-tag">{text('synthetic')}</span>}
        {state && (
          <span className={`scalar-state ${state}`} role="status">
            {text(state)}
          </span>
        )}
        {ownsSensor(sensor) && session.state === 'running' && (
          <button type="button" disabled={busy} onClick={() => void stop()}>
            {text('stop')}
          </button>
        )}
      </div>
      {snapshot?.worker.last_error && (state === 'error' || state === 'failing') && (
        <p className="scalar-error">{snapshot.worker.last_error}</p>
      )}
      {error && (
        <p className="scalar-error" role="alert">
          {text('actionFailed')} {error}
        </p>
      )}
      {failed && (
        <p className="scalar-error" role="alert">
          {text('failed')}
        </p>
      )}
      {!snapshot ? (
        !failed && <p className="muted">{text('loading')}</p>
      ) : !snapshot.latest.length ? (
        <p className="muted">{text('empty')}</p>
      ) : (
        <>
          <ul className="scalar-channels">
            {[...snapshot.latest]
              .sort((a, b) => order(a.channel) - order(b.channel))
              .map((item) => {
                const values = snapshot.recent
                  .filter((r) => r.channel === item.channel && r.quality !== 'invalid')
                  .map((r) => r.value);
                const points = trendPoints(values, 240, 48);
                return (
                  <li key={item.channel} data-channel={item.channel}>
                    <div className="scalar-row">
                      <span>{name(item.channel)}</span>
                      <Quality item={item} locale={locale} />
                    </div>
                    <div className={`scalar-value ${item.quality}`} title={String(item.value)}>
                      {formatScalar(item.value, locale)} <small>{item.unit}</small>
                    </div>
                    <svg
                      viewBox="-2 -2 244 52"
                      preserveAspectRatio="none"
                      role="img"
                      aria-label={`${text('trend')}: ${name(item.channel)}`}
                    >
                      {points && <polyline points={points} />}
                    </svg>
                    <div className="scalar-meta">
                      {values.length > 1 && (
                        <span>
                          {formatScalar(Math.min(...values), locale)} –{' '}
                          {formatScalar(Math.max(...values), locale)} {item.unit}
                        </span>
                      )}
                      <time dateTime={item.interval.ended_at}>
                        {stamp(item.interval.ended_at)} UTC
                      </time>
                    </div>
                  </li>
                );
              })}
          </ul>
          <details>
            <summary>
              {text('recent')} ({snapshot.recent.length})
            </summary>
            <div className="scalar-table">
              <table>
                <thead>
                  <tr>
                    <th scope="col">{text('time')}</th>
                    <th scope="col">{text('channel')}</th>
                    <th scope="col">{text('value')}</th>
                    <th scope="col">{text('quality')}</th>
                  </tr>
                </thead>
                <tbody>
                  {[...snapshot.recent].reverse().map((item) => (
                    <tr key={item.id}>
                      <td>{stamp(item.interval.ended_at)}</td>
                      <td>{name(item.channel)}</td>
                      <td>
                        {String(item.value)} {item.unit}
                      </td>
                      <td>
                        <Quality item={item} locale={locale} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        </>
      )}
    </article>
  );
}

export function ScalarSensors({
  api,
  sessions,
  canStart,
  onChanged,
}: {
  api: Api;
  sessions: Session[];
  canStart: boolean;
  onChanged: () => Promise<void>;
}) {
  const locale = useLocale();
  const text = scalarText(locale);
  const { label } = driverText(locale);
  const [drivers, setDrivers] = useState<SensorDriver[] | null>();
  const [attempt, setAttempt] = useState(0);
  const [driverId, setDriverId] = useState('');
  const [chosen, setChosen] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [streams, setStreams] = useState<SensorStream[] | null>();

  const latest = useRef({ sessions, onChanged });
  useEffect(() => {
    latest.current = { sessions, onChanged };
  }, [sessions, onChanged]);
  const reload = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const items = await listSensors(api, signal);
        if (signal?.aborted) return;
        const known = new Set(latest.current.sessions.map((session) => session.id));
        if (items.some((item) => !known.has(item.session_id)))
          await latest.current.onChanged().catch(() => undefined);
        if (!signal?.aborted) setStreams(items);
      } catch {
        // Keep a loaded list through a transient failure.
        if (!signal?.aborted) setStreams((current) => current ?? null);
      }
    },
    [api],
  );
  // Other clients may add sensors while this panel is open.
  useEffect(() => {
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      await reload(abort.signal);
      if (!abort.signal.aborted) timer = setTimeout(() => void poll(), LIST_POLL_MS);
    };
    void poll();
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [reload]);

  useEffect(() => {
    if (!canStart) return;
    const abort = new AbortController();
    api
      .get('/sensor-drivers', abort.signal)
      .then(parseDriverCatalog)
      .then(
        (catalog) => {
          if (!abort.signal.aborted) setDrivers(catalog.drivers);
        },
        () => {
          if (!abort.signal.aborted) setDrivers(null);
        },
      );
    return () => abort.abort();
  }, [api, canStart, attempt]);

  const options = startableDrivers(drivers ?? []);
  const driver = options.find((item) => item.id === driverId) ?? options[0];
  const sensors = scalarSensors(streams ?? [], sessions);
  const sensor = sensors.find((item) => item.key === chosen) ?? sensors[0];

  async function start() {
    if (!driver) return;
    setBusy(true);
    setError('');
    try {
      setChosen(await startSensor(api, driver, driver.title));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
    await Promise.all([onChanged().catch(() => undefined), reload()]);
    setBusy(false);
  }

  return (
    <section className="panel scalar-sensors" aria-label={text('title')}>
      <h2>{text('title')}</h2>
      <p className="muted">{text('intro')}</p>
      {canStart && drivers === null && (
        <div className="scalar-row" role="alert">
          <span>{text('catalogFailed')}</span>
          <button
            type="button"
            onClick={() => {
              setDrivers(undefined);
              setAttempt((n) => n + 1);
            }}
          >
            {text('retry')}
          </button>
        </div>
      )}
      {canStart && drivers && !driver && <p className="muted">{text('noDrivers')}</p>}
      <div className="scalar-row scalar-tools">
        {canStart && driver && (
          <>
            <label>
              {text('driver')}
              <select value={driver.id} onChange={(event) => setDriverId(event.target.value)}>
                {options.map((item) => (
                  <option key={item.id} value={item.id}>
                    {label(item.title)}
                  </option>
                ))}
              </select>
            </label>
            <button type="button" disabled={busy} onClick={() => void start()}>
              {text('start')}
            </button>
          </>
        )}
        {sensors.length > 1 && (
          <label>
            {text('sensor')}
            <select value={sensor.key} onChange={(event) => setChosen(event.target.value)}>
              {sensors.map((item) => {
                const created = item.stream.created_at;
                return (
                  <option key={item.key} value={item.key}>
                    {label(item.stream.device)}
                    {created ? ` · ${stamp(created).slice(0, 19)} UTC` : ` · ${item.session.id}`}
                  </option>
                );
              })}
            </select>
          </label>
        )}
      </div>
      {error && (
        <p className="scalar-error" role="alert">
          {text('actionFailed')} {error}
        </p>
      )}
      {sensor ? (
        <SensorCard
          key={sensor.key}
          api={api}
          sensor={sensor}
          driver={drivers?.find((item) => item.id === sensor.stream.adapter)}
          onChanged={async () => {
            setChosen(sensor.key);
            await Promise.all([onChanged().catch(() => undefined), reload()]);
          }}
        />
      ) : streams === null ? (
        <div className="scalar-row" role="alert">
          <span>{text('listFailed')}</span>
          <button type="button" onClick={() => void reload()}>
            {text('retry')}
          </button>
        </div>
      ) : (
        streams && <p className="muted">{text('none')}</p>
      )}
    </section>
  );
}
