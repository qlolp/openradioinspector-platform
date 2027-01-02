import {
  Component,
  useEffect,
  useMemo,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from 'react';
import type { Api } from './api';
import { hz } from './components';
import { useLocale, type Locale } from './i18n';
import {
  DeskController,
  deskComposition,
  deskOpen,
  deskProblem,
  deskSessions,
  deskState,
  parseTune,
  receiverTrend,
  sweepSummary,
  type DeskKind,
  type DeskReading,
  type DeskTile,
} from './multi-desk';
import { deskText } from './multi-desk-text';
import { formatScalar, scalarText, trendPoints } from './scalar-sensors';
import { driverText, parseDriverCatalog, type SensorDriver } from './sensor-drivers';
import { sessionLinks, streamDriver } from './sensor-kit';
import type { Session } from './types';
import './ScalarSensors.css';
import './MultiDesk.css';

type Filter = 'all' | DeskKind | 'problems';
const FILTERS: Filter[] = ['all', 'spectrum', 'receiver', 'scalar', 'problems'];

const stamp = (value: string) =>
  value
    .replace('T', ' ')
    .replace(/(\.\d{3})\d*Z$/, '$1')
    .replace(/Z$/, '') + ' UTC';

const troubled = (tile: DeskTile) =>
  ['error', 'failing'].includes(deskState(tile)) ||
  !!(tile.commandError || tile.statusError || tile.readingError);

function Trace({ values, label }: { values: number[]; label: string }) {
  const points = trendPoints(values, 240, 56);
  if (!points) return null;
  return (
    <svg viewBox="0 -2 240 60" preserveAspectRatio="none" role="img" aria-label={label}>
      <polyline points={points} />
    </svg>
  );
}

function Reading({
  reading,
  tile,
  locale,
}: {
  reading: DeskReading;
  tile: DeskTile;
  locale: Locale;
}) {
  const text = deskText(locale);
  const scalar = scalarText(locale);
  const empty = <p className="muted">{scalar('empty')}</p>;
  const time = (value: string) => <time dateTime={value}>{stamp(value)}</time>;
  switch (reading.kind) {
    case 'spectrum': {
      if (!reading.sweep) return empty;
      const { sweep } = reading;
      const sum = sweepSummary(sweep);
      return (
        <div className="desk-reading">
          <span className="muted">{text('peak')}</span>
          <p className="scalar-value">
            {formatScalar(sum.level, locale)} <small>{sweep.level_unit}</small>
          </p>
          <p>{hz(sum.frequency)}</p>
          <Trace values={sum.trace} label={text('trace')} />
          <div className="scalar-meta">
            <span>{hz(sum.low)}</span>
            <span>{hz(sum.high)}</span>
          </div>
          <div className="scalar-meta">{time(sweep.interval.ended_at)}</div>
        </div>
      );
    }
    case 'receiver': {
      const last = reading.observations.at(-1);
      if (!last) return empty;
      return (
        <div className="desk-reading">
          <span className="muted">{text('level')}</span>
          <p className="scalar-value">
            {last.level == null ? '—' : formatScalar(last.level, locale)}{' '}
            <small>{last.level_unit}</small>
          </p>
          <p>
            {hz(last.frequency_hz)} · {last.decoded_mode || last.mode}
            {last.squelch_open != null &&
              ` · ${text(last.squelch_open ? 'squelchOpen' : 'squelchClosed')}`}
          </p>
          <Trace values={receiverTrend(reading.observations)} label={scalar('trend')} />
          <div className="scalar-meta">{time(last.interval.ended_at)}</div>
        </div>
      );
    }
    case 'scalar': {
      if (!reading.latest.length) return empty;
      const channels = tile.member.driver?.channels ?? [];
      const { label } = driverText(locale);
      const order = (id: string) => {
        const index = channels.findIndex((channel) => channel.id === id);
        return index < 0 ? channels.length : index;
      };
      return (
        <ul className="desk-channels">
          {[...reading.latest]
            .sort((a, b) => order(a.channel) - order(b.channel))
            .map((item) => (
              <li key={item.channel} className="desk-reading">
                <div className="scalar-row">
                  <span>
                    {label(channels.find((c) => c.id === item.channel)?.title ?? item.channel)}
                  </span>
                  <span className={`scalar-quality ${item.quality}`}>{scalar(item.quality)}</span>
                </div>
                <p className={`scalar-value ${item.quality}`}>
                  {formatScalar(item.value, locale)} <small>{item.unit}</small>
                </p>
                <Trace
                  values={reading.recent
                    .filter(
                      (r) =>
                        r.channel === item.channel &&
                        r.unit === item.unit &&
                        r.quality !== 'invalid',
                    )
                    .map((r) => r.value)}
                  label={scalar('trend')}
                />
                <div className="scalar-meta">{time(item.interval.ended_at)}</div>
              </li>
            ))}
        </ul>
      );
    }
    default: {
      const never: never = reading;
      return never;
    }
  }
}

interface BoundaryProps {
  reading: DeskReading;
  fallback: ReactNode;
  children: ReactNode;
}
class TileBoundary extends Component<BoundaryProps, { failed: boolean; reading?: DeskReading }> {
  state: { failed: boolean; reading?: DeskReading } = { failed: false };
  static getDerivedStateFromProps(props: BoundaryProps, state: { reading?: DeskReading }) {
    return props.reading === state.reading ? null : { failed: false, reading: props.reading };
  }
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

function Tile({
  tile,
  desk,
  links,
  control,
  blocked,
}: {
  tile: DeskTile;
  desk: DeskController;
  links: string[];
  control: boolean;
  blocked: boolean;
}) {
  const locale = useLocale();
  const text = deskText(locale);
  const scalar = scalarText(locale);
  const { term, label } = driverText(locale);
  const [tune, setTune] = useState('');
  const [badTune, setBadTune] = useState(false);
  const { stream, driver, simulated, kind } = tile.member;
  const id = stream.id;
  const state = deskState(tile);
  const problem = deskProblem(tile);
  const alive = !!tile.worker?.alive;
  const busy = !!tile.command;
  const reason = (value: string) => (value === 'timeout' ? text('timeout') : value);
  const name = label(stream.device);
  const readFailure = (value: string) => (
    <div className="scalar-error" role="alert">
      {text('readFailed')}: {reason(value)}{' '}
      <button type="button" onClick={() => desk.refresh(id)}>
        {text('refresh')}
      </button>
    </div>
  );
  return (
    <article
      className={`scalar-card desk-tile ${state}`}
      aria-label={name}
      data-stream={id}
      data-kind={kind}
    >
      <div className="scalar-row">
        <h3>{name}</h3>
        {(tile.worker || busy) && (
          <span className={`scalar-state ${state}`} role="status">
            {text(state)}
          </span>
        )}
        {simulated && <span className="scalar-tag">{scalar('synthetic')}</span>}
      </div>
      <p className="muted desk-about">
        {term('role', stream.role)} · <code>{streamDriver(stream)}</code>
        {stream.port && ` · ${stream.port}`} · {text('count')}: {tile.worker?.measurements ?? 0}
      </p>
      {links.length > 0 && (
        <p className="muted desk-about">
          {text('links')}: {links.join(', ')}
        </p>
      )}
      {problem && (
        <p className="scalar-error" role="alert">
          {reason(problem)}
        </p>
      )}
      {tile.statusError && (
        <p className="scalar-error" role="alert">
          {text('statusFailed')}: {reason(tile.statusError)}
        </p>
      )}
      {tile.readingError && readFailure(tile.readingError)}
      {tile.reading && tile.readingError && <p className="muted">{text('stale')}</p>}
      <div className={tile.readingError || !alive ? 'desk-body idle' : 'desk-body'}>
        {tile.reading ? (
          <TileBoundary reading={tile.reading} fallback={readFailure('—')}>
            <Reading reading={tile.reading} tile={tile} locale={locale} />
          </TileBoundary>
        ) : (
          !tile.readingError && <p className="muted">{text('loading')}</p>
        )}
      </div>
      {control && alive && driver?.capabilities.includes('tune') && kind === 'receiver' && (
        <form
          className="scalar-row"
          onSubmit={(event) => {
            event.preventDefault();
            const frequency = parseTune(tune);
            setBadTune(frequency === undefined);
            if (frequency !== undefined) void desk.run(id, 'tune', frequency);
          }}
        >
          <input
            inputMode="numeric"
            aria-label={text('frequency')}
            placeholder={text('frequency')}
            value={tune}
            onChange={(event) => setTune(event.target.value)}
          />
          <button type="submit" disabled={busy}>
            {text('tune')}
          </button>
          {badTune && (
            <span className="scalar-error" role="alert">
              {text('badFrequency')}
            </span>
          )}
        </form>
      )}
      {control && (tile.worker || busy) && (
        <div className="scalar-row desk-controls">
          {alive ? (
            <>
              <button
                type="button"
                disabled={busy || state === 'stopping'}
                onClick={() => void desk.run(id, 'stop')}
              >
                {text('stop')}
              </button>
              <button
                type="button"
                disabled={busy || blocked || state === 'stopping'}
                onClick={() => void desk.run(id, 'restart')}
              >
                {text('restart')}
              </button>
            </>
          ) : (
            <button
              type="button"
              disabled={busy || blocked}
              onClick={() => void desk.run(id, 'start')}
            >
              {text(state === 'error' ? 'again' : 'start')}
            </button>
          )}
        </div>
      )}
    </article>
  );
}

function Desk({
  api,
  session,
  drivers,
  sensors,
  readOnly,
  onChanged,
}: {
  api: Api;
  session: Session;
  drivers: SensorDriver[];
  sensors: boolean;
  readOnly: boolean;
  onChanged: () => Promise<void>;
}) {
  const locale = useLocale();
  const text = deskText(locale);
  const { label } = driverText(locale);
  // The controller follows the session itself after it is created.
  const [desk] = useState(
    () =>
      new DeskController(api, session, drivers, sensors, () => {
        void onChanged().catch(() => undefined);
      }),
  );
  useEffect(() => {
    void desk.open();
    return () => desk.close();
  }, [desk]);
  const snapshot = useSyncExternalStore(desk.subscribe, desk.get);
  const [filter, setFilter] = useState<Filter>('all');
  const [confirmed, setConfirmed] = useState(false);
  const { tiles } = snapshot;
  const open = deskOpen(snapshot.session);
  const control = open && !readOnly;
  const hardware = tiles.some((tile) => !tile.member.simulated);
  const blocked = hardware && !confirmed;
  const active = tiles.filter((tile) => tile.worker?.alive).length;
  const failed = tiles.filter((tile) => deskState(tile) === 'error').length;
  const shown = tiles.filter((tile) =>
    filter === 'all' ? true : filter === 'problems' ? troubled(tile) : tile.member.kind === filter,
  );
  const links = useMemo(() => sessionLinks(deskComposition(snapshot)), [snapshot]);
  const nameOf = (id: string) =>
    label(tiles.find((tile) => tile.member.stream.id === id)?.member.stream.device ?? id);
  if (!snapshot.loaded) return <p role="status">{text('loading')}</p>;
  return (
    <>
      <div className="scalar-row scalar-tools">
        <span data-testid="desk-summary">
          {text('active')}: {active} / {tiles.length}
          {failed > 0 && (
            <span className="scalar-error">
              {' '}
              · {text('failed')}: {failed}
            </span>
          )}
        </span>
        <label>
          {text('filter')}
          <select value={filter} onChange={(event) => setFilter(event.target.value as Filter)}>
            {FILTERS.map((value) => (
              <option key={value} value={value}>
                {text(value)}
              </option>
            ))}
          </select>
        </label>
        {control && (
          <>
            <button
              type="button"
              className="primary"
              disabled={blocked || !tiles.some((t) => t.worker && !t.worker.alive && !t.command)}
              onClick={() => void desk.runAll('start')}
            >
              {text('startAll')}
            </button>
            <button
              type="button"
              disabled={!tiles.some((t) => t.worker?.alive && !t.command)}
              onClick={() => void desk.runAll('stop')}
            >
              {text('stopAll')}
            </button>
          </>
        )}
      </div>
      {control && hardware && (
        <label className="desk-confirm">
          <input
            type="checkbox"
            checked={confirmed}
            onChange={(event) => setConfirmed(event.target.checked)}
          />
          {text('confirm')}
        </label>
      )}
      {!open && <p className="muted">{text('finishedNote')}</p>}
      {snapshot.hidden > 0 && (
        <p className="muted">
          {text('hidden')}: {snapshot.hidden}
        </p>
      )}
      {snapshot.sensorsError && (
        <div className="scalar-error" role="alert">
          {text('sensorsFailed')}:{' '}
          {snapshot.sensorsError === 'timeout' ? text('timeout') : snapshot.sensorsError}{' '}
          <button type="button" onClick={() => void desk.retrySensors()}>
            {scalarText(locale)('retry')}
          </button>
        </div>
      )}
      {!shown.length && <p className="muted">{text(tiles.length ? 'nothing' : 'emptyKit')}</p>}
      <div className="desk-grid">
        {shown.map((tile) => {
          const id = tile.member.stream.id;
          return (
            <Tile
              key={id}
              tile={tile}
              desk={desk}
              control={control}
              blocked={blocked && !tile.member.simulated}
              links={links
                .filter((link) => link.from === id || link.to === id)
                .map((link) => nameOf(link.from === id ? link.to : link.from))}
            />
          );
        })}
      </div>
    </>
  );
}

function DeskPanel(props: {
  api: Api;
  sessions: Session[];
  sensors: boolean;
  readOnly: boolean;
  onChanged: () => Promise<void>;
}) {
  const { api, sessions } = props;
  const locale = useLocale();
  const text = deskText(locale);
  const [drivers, setDrivers] = useState<SensorDriver[] | null>();
  const [attempt, setAttempt] = useState(0);
  const [chosen, setChosen] = useState<string>();
  useEffect(() => {
    const abort = new AbortController();
    api
      .get('/sensor-drivers', abort.signal)
      .then(parseDriverCatalog)
      .then(
        (catalog) => !abort.signal.aborted && setDrivers(catalog.drivers),
        () => !abort.signal.aborted && setDrivers(null),
      );
    return () => abort.abort();
  }, [api, attempt]);
  const options = deskSessions(sessions);
  const session = options.find((item) => item.id === chosen) ?? options[0];
  // Keep the opened combination even if another one starts running.
  if (session && chosen !== session.id) setChosen(session.id);
  const sessionState = (state: string) =>
    text(state === 'running' ? 'running' : state === 'draft' ? 'draft' : 'finished');
  return (
    <>
      <p className="muted">{text('intro')}</p>
      {drivers === null && (
        <div className="scalar-error" role="alert">
          {text('catalogFailed')}{' '}
          <button
            type="button"
            onClick={() => {
              setDrivers(undefined);
              setAttempt((n) => n + 1);
            }}
          >
            {scalarText(locale)('retry')}
          </button>
        </div>
      )}
      {!session ? (
        <p>{text('none')}</p>
      ) : drivers === undefined ? (
        <p role="status">{text('loading')}</p>
      ) : (
        <>
          <div className="scalar-row scalar-tools">
            <label>
              {text('session')}
              <select value={session.id} onChange={(event) => setChosen(event.target.value)}>
                {options.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name} · {sessionState(item.state)}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <Desk
            {...props}
            key={`${session.id}:${attempt}`}
            session={session}
            drivers={drivers ?? []}
          />
        </>
      )}
    </>
  );
}

export function MultiDesk(props: {
  api: Api;
  sessions: Session[];
  sensors: boolean;
  readOnly: boolean;
  onChanged: () => Promise<void>;
}) {
  const text = deskText(useLocale());
  const [open, setOpen] = useState(false);
  return (
    <section className="panel scalar-sensors multi-desk" aria-label={text('title')}>
      <div className="scalar-row desk-head">
        <h2>{text('title')}</h2>
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
          {text(open ? 'hide' : 'show')}
        </button>
      </div>
      {open && <DeskPanel {...props} />}
    </section>
  );
}
