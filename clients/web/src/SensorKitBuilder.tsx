import { useEffect, useId, useMemo, useRef, useState } from 'react';
import type { Api } from './api';
import { utc } from './components';
import { useLocale } from './i18n';
import { useArchiveRead } from './RfExplorerOriginals';
import {
  driverText,
  parseDriverCatalog,
  settingRange,
  type DriverCatalog,
  type DriverSetting,
  type SensorDriver,
} from './sensor-drivers';
import {
  addInstance,
  blocking,
  canAdd,
  checkKit,
  driverFields,
  duplicateInstance,
  emptyKit,
  fieldChoices,
  fieldKind,
  findDriver,
  isKitSession,
  kitFromSession,
  kitLimit,
  kitStatusApi,
  createKit,
  isSensor,
  sensorKeys,
  usableCatalog,
  withSensors,
  type KitStatus,
  linkTargets,
  needsEndpoint,
  removeInstance,
  sessionLinks,
  sessionPath,
  startKit,
  startStream,
  streamDriver,
  stopStream,
  type Kit,
  type KitInstance,
  type KitIssue,
} from './sensor-kit';
import { kitText } from './sensor-kit-text';
import type { Session, Stream, WorkerStatus } from './types';
import './SensorDriverCatalog.css';
import './SensorKitBuilder.css';

type Words = ReturnType<typeof driverText> &
  ReturnType<typeof kitText> & { reason: (code: string) => string };
const message = (cause: unknown) => (cause instanceof Error ? cause.message : String(cause));
const PRIMARY_FIELDS = 6;

function Issues({ issues, words }: { issues: KitIssue[]; words: Words }) {
  return issues.map((issue, index) => (
    <small key={index} className={issue.advisory ? 'warning-text' : 'error-text'}>
      {words.issue(issue)}
      {issue.advisory && ' ' + words.say('advisory')}
    </small>
  ));
}

function Field({
  driver,
  setting,
  value,
  issues,
  change,
  words,
}: {
  driver: SensorDriver;
  setting: DriverSetting;
  value: string;
  issues: KitIssue[];
  change: (value: string) => void;
  words: Words;
}) {
  const listId = useId();
  const { say, label } = words;
  const kind = fieldKind(setting);
  const choices = fieldChoices(setting);
  const title =
    label(setting.title) +
    (setting.unit ? `, ${setting.unit}` : '') +
    (setting.required ? ' *' : '');
  const invalid = blocking(issues).length > 0;
  const common = {
    name: setting.key,
    value,
    'aria-invalid': invalid,
    onChange: (event: { target: { value: string } }) => change(event.target.value),
  };
  const select = (options: [string, string][]) => (
    <select {...common}>
      {(!setting.required || !value) && <option value="">{say('unset')}</option>}
      {value && !options.some(([option]) => option === value) && (
        <option value={value}>{value}</option>
      )}
      {options.map(([option, text]) => (
        <option key={option} value={option}>
          {text}
        </option>
      ))}
    </select>
  );
  const free = driver.additional_settings && setting.key !== 'baud';
  const range = settingRange(setting);
  let input;
  switch (kind) {
    case 'boolean':
      input = select([
        ['true', say('yes')],
        ['false', say('no')],
      ]);
      break;
    case 'object':
    case 'list':
      input = (
        <textarea
          {...common}
          className="mono"
          rows={3}
          spellCheck={false}
          placeholder={kind === 'list' ? '[…]' : '{…}'}
        />
      );
      break;
    case 'integer':
    case 'number':
    case 'text':
      input =
        choices.length && !free ? (
          select(choices.map((choice) => [choice, choice]))
        ) : (
          <input
            {...common}
            list={choices.length ? listId : undefined}
            inputMode={kind === 'integer' ? 'numeric' : kind === 'number' ? 'decimal' : undefined}
            placeholder={setting.required ? undefined : say('unset')}
          />
        );
      break;
    case undefined:
      return (
        <div className="kit-field">
          <span>{title}</span>
          <small>{say('unsupported')}</small>
          <Issues issues={issues} words={words} />
        </div>
      );
    default: {
      const unknown: never = kind;
      throw Error('Unknown setting kind ' + String(unknown));
    }
  }
  const wide = kind === 'object' || kind === 'list';
  return (
    <label className={wide ? 'kit-field wide' : 'kit-field'} title={setting.key}>
      <span>{title}</span>
      {input}
      {free && choices.length > 0 && (
        <datalist id={listId}>
          {choices.map((choice) => (
            <option key={choice} value={choice} />
          ))}
        </datalist>
      )}
      {wide ? (
        <small>{say('json')}</small>
      ) : (
        range &&
        (setting.min != null || setting.max != null || (free && choices.length > 0)) && (
          <small>{range}</small>
        )
      )}
      <Issues issues={issues} words={words} />
    </label>
  );
}

function InstanceCard({
  catalog,
  kit,
  instance,
  issues,
  portsId,
  update,
  words,
}: {
  catalog: DriverCatalog;
  kit: Kit;
  instance: KitInstance;
  issues: KitIssue[];
  portsId: string;
  update: (change: (kit: Kit) => Kit) => void;
  words: Words;
}) {
  const { say, text, term, label, reason } = words;
  const [expanded, setExpanded] = useState(false);
  const driver = findDriver(catalog, instance.driverId);
  const edit = (change: (item: KitInstance) => KitInstance) =>
    update((now) => ({
      ...now,
      instances: now.instances.map((item) => (item.id === instance.id ? change(item) : item)),
    }));
  const general = issues.filter((issue) => issue.key === undefined);
  const remove = (
    <button type="button" onClick={() => update((now) => removeInstance(now, instance.id))}>
      {say('remove')}
    </button>
  );
  if (!driver)
    return (
      <li className="driver-card" data-instance={instance.id}>
        <div className="driver-card-head">
          <h3>{instance.name}</h3>
          {remove}
        </div>
        <Issues issues={general} words={words} />
      </li>
    );
  const fields = driverFields(driver);
  const fieldIssues = (key: string) => issues.filter((issue) => issue.key === key);
  const simple = fields.filter((s) => s.kind !== 'object' && s.kind !== 'list');
  const primary = simple.filter((s, i) => i < PRIMARY_FIELDS || s.required);
  const rest = fields.filter((s) => !primary.includes(s));
  const render = (setting: DriverSetting) => (
    <Field
      key={setting.key}
      driver={driver}
      setting={setting}
      value={instance.values[setting.key] ?? ''}
      issues={fieldIssues(setting.key)}
      change={(value) =>
        edit((item) => ({ ...item, values: { ...item.values, [setting.key]: value } }))
      }
      words={words}
    />
  );
  const restInvalid = [...rest.map((s) => s.key), ''].some((key) => fieldIssues(key).length);
  const kind = driver.connection.kind;
  return (
    <li className="driver-card kit-card" data-instance={instance.id} data-driver={driver.id}>
      <div className="driver-card-head">
        <h3>{label(driver.title)}</h3>
        <div className="actions">
          <button
            type="button"
            disabled={!canAdd(catalog, kit, driver)}
            onClick={() => update((now) => duplicateInstance(now, instance.id))}
          >
            {say('duplicate')}
          </button>
          {remove}
        </div>
      </div>
      <p className="muted">
        {term('role', driver.role)} · {driver.unit} · {term('validation', driver.validation)}
      </p>
      {!driver.available && driver.unavailable_reason && (
        <p className="driver-reason">{reason(driver.unavailable_reason)}</p>
      )}
      <div className="kit-issues">
        <Issues issues={general} words={words} />
      </div>
      <div className="kit-fields">
        <label className="kit-field">
          <span>{say('instanceName')}</span>
          <input
            name="instance-name"
            maxLength={200}
            value={instance.name}
            onChange={(e) => {
              const name = e.target.value;
              edit((item) => ({ ...item, name }));
            }}
          />
        </label>
        {needsEndpoint(driver) && (
          <label className="kit-field">
            <span>{say(kind === 'serial' || kind === 'network' ? kind : 'endpoint')} *</span>
            <input
              name="endpoint"
              maxLength={1000}
              list={kind === 'serial' ? portsId : undefined}
              value={instance.endpoint}
              onChange={(e) => {
                const endpoint = e.target.value;
                edit((item) => ({ ...item, endpoint }));
              }}
            />
          </label>
        )}
        {primary.map(render)}
      </div>
      {(rest.length > 0 || driver.additional_settings) && (
        <details open={expanded || restInvalid} onToggle={(e) => setExpanded(e.currentTarget.open)}>
          <summary>
            {say('advanced')}
            {rest.length > 0 && ` (${rest.length})`}
          </summary>
          <div className="kit-fields">
            {rest.map(render)}
            {driver.additional_settings && (
              <label className="kit-field wide">
                <span>{say('extra')}</span>
                <textarea
                  name="extra"
                  className="mono"
                  rows={3}
                  spellCheck={false}
                  placeholder="{…}"
                  value={instance.extra}
                  onChange={(e) => {
                    const extra = e.target.value;
                    edit((item) => ({ ...item, extra }));
                  }}
                />
                <Issues issues={fieldIssues('')} words={words} />
              </label>
            )}
          </div>
        </details>
      )}
      {driver.links.map((declared) => {
        const targets = linkTargets(catalog, kit, instance, declared);
        const chosen = kit.links.filter((l) => l.from === instance.id && l.kind === declared.kind);
        return (
          <fieldset key={declared.kind} className="kit-links">
            <legend>
              {text('links')}: {label(declared.title)} ({chosen.length}/{declared.max_links})
            </legend>
            {!targets.length && <small>{say('noTargets')}</small>}
            {targets.map((target) => {
              const on = chosen.some((l) => l.to === target.id);
              const link = { kind: declared.kind, from: instance.id, to: target.id };
              return (
                <label key={target.id} className="check">
                  <input
                    type="checkbox"
                    checked={on}
                    disabled={!on && chosen.length >= declared.max_links}
                    onChange={() =>
                      update((now) => ({
                        ...now,
                        links: on
                          ? now.links.filter(
                              (l) =>
                                !(l.kind === link.kind && l.from === link.from && l.to === link.to),
                            )
                          : [...now.links, link],
                      }))
                    }
                  />
                  {target.name}
                </label>
              );
            })}
          </fieldset>
        );
      })}
    </li>
  );
}

function Confirm({
  checked,
  change,
  words,
}: {
  checked: boolean;
  change: (value: boolean) => void;
  words: Words;
}) {
  return (
    <label className="check callout">
      <input
        type="checkbox"
        name="confirm"
        checked={checked}
        onChange={(e) => change(e.target.checked)}
      />
      {words.say('confirm')}
    </label>
  );
}

function KitEditor({
  catalog,
  kit,
  update,
  ports,
  busy,
  submit,
  words,
}: {
  catalog: DriverCatalog;
  kit: Kit;
  update: (change: (kit: Kit) => Kit) => void;
  ports: string[];
  busy: boolean;
  submit: (start: boolean) => void;
  words: Words;
}) {
  const { say, text, term, label, reason } = words;
  const portsId = useId();
  const [chosen, setChosen] = useState('');
  const [tried, setTried] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const issues = checkKit(catalog, kit);
  const shown = tried
    ? issues
    : issues.filter(
        (i) => !['nameRequired', 'empty', 'required', 'endpointRequired'].includes(i.code),
      );
  const driver =
    findDriver(catalog, chosen) ?? catalog.drivers.find((d) => d.available) ?? catalog.drivers[0];
  const hardware = kit.instances.some((i) => findDriver(catalog, i.driverId)?.simulated === false);
  const linked = kit.instances.some((i) => findDriver(catalog, i.driverId)?.links.length);
  const send = (start: boolean) => {
    setTried(true);
    if (!blocking(issues).length) submit(start);
  };
  return (
    <form
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        if (!hardware || confirmed) send(true);
      }}
    >
      <fieldset className="kit-plain" disabled={busy}>
        <div className="kit-toolbar">
          <label className="kit-field">
            <span>{say('name')} *</span>
            <input
              name="kit-name"
              maxLength={200}
              value={kit.name}
              onChange={(e) => {
                const name = e.target.value;
                update((now) => ({ ...now, name }));
              }}
            />
          </label>
          <label className="kit-field">
            <span>{say('driver')}</span>
            <select
              name="driver"
              value={driver?.id ?? ''}
              onChange={(e) => setChosen(e.target.value)}
            >
              {catalog.drivers.map((d) => (
                <option key={d.id} value={d.id}>
                  {label(d.title)} · {term('role', d.role)}
                  {!d.available && ` (${text('unavailable')})`}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            name="add"
            disabled={!driver || !canAdd(catalog, kit, driver)}
            onClick={() => driver && update((now) => addInstance(now, driver, label(driver.title)))}
          >
            {say('add')}
          </button>
          <span className="muted">
            {say('count')}: {kit.instances.length} / {kitLimit(catalog)}
          </span>
        </div>
        {driver && !driver.available && (
          <p className="driver-reason">
            {driver.unavailable_reason ? reason(driver.unavailable_reason) : text('unavailable')}
          </p>
        )}
        {driver?.available && !canAdd(catalog, kit, driver) && (
          <p className="driver-reason">
            {kit.instances.length >= kitLimit(catalog)
              ? words.issue({ code: 'tooMany', detail: String(kitLimit(catalog)) })
              : words.issue({ code: 'tooManyOfDriver', detail: String(driver.max_instances) })}
          </p>
        )}
        {driver?.description && <p className="muted">{label(driver.description)}</p>}
        <datalist id={portsId}>
          {ports.map((port) => (
            <option key={port} value={port} />
          ))}
        </datalist>
        {kit.instances.length ? (
          <ul className="driver-list kit-list">
            {kit.instances.map((instance) => (
              <InstanceCard
                key={instance.id}
                catalog={catalog}
                kit={kit}
                instance={instance}
                issues={shown.filter((i) => i.instance === instance.id)}
                portsId={portsId}
                update={update}
                words={words}
              />
            ))}
          </ul>
        ) : (
          <p className="empty">{say('none')}</p>
        )}
        {linked && <p className="muted">{say('linksNote')}</p>}
        {hardware && <Confirm checked={confirmed} change={setConfirmed} words={words} />}
        {tried && blocking(issues).length > 0 && (
          <div role="alert" className="kit-issues">
            <small className="error-text">{say('fix')}</small>
            <Issues
              issues={issues.filter(
                (i) => !i.instance || !kit.instances.some((item) => item.id === i.instance),
              )}
              words={words}
            />
          </div>
        )}
        <div className="actions kit-actions">
          <button className="primary" name="launch" disabled={hardware && !confirmed}>
            {say('launch')}
          </button>
          <button type="button" name="save" onClick={() => send(false)}>
            {say('save')}
          </button>
          <button
            type="button"
            onClick={() => {
              update(emptyKit);
              setTried(false);
              setConfirmed(false);
            }}
          >
            {say('clear')}
          </button>
          {busy && <span role="status">{say('working')}</span>}
        </div>
      </fieldset>
    </form>
  );
}

interface Launch {
  session: string;
  pending: string[];
  failures: Record<string, string>;
}

function KitRun({
  api,
  catalog,
  session: stored,
  launch,
  setLaunch,
  changed,
  copy,
  visible,
  words,
}: {
  visible: boolean;
  api: Api;
  catalog: DriverCatalog;
  session: Session;
  launch: Launch;
  setLaunch: (change: (now: Launch) => Launch) => void;
  changed: (session: Session) => void;
  copy: (session: Session) => void;
  words: Words;
}) {
  const { say, term, label } = words;
  const path = sessionPath(stored.id);
  const hasSensors = sensorKeys(stored).length > 0;
  const statusApi = useMemo(
    () => kitStatusApi(api, stored.id, hasSensors),
    [api, stored.id, hasSensors],
  );
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const live = stored.state === 'running';
  const pending = launch.session === stored.id ? launch.pending : [];
  const read = useArchiveRead<KitStatus>(
    statusApi,
    path + '/workers',
    live && visible ? 1500 : 0,
    false,
    revision * 2 + (pending.length ? 1 : 0),
  );
  const workers = read?.value?.workers ?? [];
  const session = withSensors(stored, read?.value?.sensors ?? []);
  const unloaded = hasSensors && !read?.value;
  const worker = (stream: Stream) => workers.find((w) => w.stream_id === stream.id);
  const alive = session.streams.filter((s) => worker(s)?.alive).length;
  const idle = session.streams.filter((s) => !worker(s)?.alive).map((s) => s.id);
  const failures = launch.session === session.id ? launch.failures : {};
  const hardware = session.streams.some(
    (s) => findDriver(catalog, streamDriver(s))?.simulated !== true,
  );
  const open = session.state === 'draft' || live;
  const locked = busy || pending.length > 0;
  const blocked = locked || unloaded || (hardware && !confirmed);
  const links = sessionLinks(session);
  const nameOf = (id: string) => session.streams.find((s) => s.id === id)?.device ?? id;

  async function act(action: () => Promise<unknown>) {
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (cause) {
      setError(message(cause));
    } finally {
      setBusy(false);
      setRevision((n) => n + 1);
    }
  }
  const run = (ids: string[], start: () => Promise<WorkerStatus[]>) =>
    act(() => track(session.id, ids, setLaunch, start));
  const linkTitle = (from: string, kind: string) => {
    const stream = session.streams.find((s) => s.id === from);
    const declared =
      stream && findDriver(catalog, streamDriver(stream))?.links.find((l) => l.kind === kind);
    return declared ? label(declared.title) : kind;
  };

  return (
    <div className="kit-run">
      <div className="driver-card-head">
        <h3>{session.name}</h3>
        <span role="status">
          {words.state(session.state)} · {say('running')}: {alive} / {session.streams.length}
        </span>
      </div>
      {open && hardware && <Confirm checked={confirmed} change={setConfirmed} words={words} />}
      {!open && <p className="muted">{say('finished')}</p>}
      <div className="actions kit-actions">
        {open && idle.length > 0 && (
          <button
            type="button"
            className="primary"
            name="start-all"
            disabled={blocked}
            onClick={() => void run(idle, () => startKit(api, session, workers, changed))}
          >
            {say(alive ? 'startIdle' : 'startAll')}
          </button>
        )}
        {live && (
          <>
            <button
              type="button"
              name="stop-all"
              disabled={locked || !alive}
              onClick={() => void act(() => api.post(path + '/workers/stop', { mode: 'graceful' }))}
            >
              {say('stopAll')}
            </button>
            <button
              type="button"
              name="finish"
              disabled={busy}
              onClick={() =>
                void act(async () => changed(await api.post<Session>(path + '/stop', {})))
              }
            >
              {say('finish')}
            </button>
          </>
        )}
        <button
          type="button"
          name="copy"
          disabled={locked || unloaded}
          onClick={() => copy(session)}
        >
          {say('copy')}
        </button>
        {locked && <span role="status">{say('working')}</span>}
      </div>
      {error && (
        <p role="alert" className="error-text">
          {error}
        </p>
      )}
      {read?.error && (
        <p role="alert" className="error-text">
          {say('statusFailed')}: {read.error}
        </p>
      )}
      <ul className="driver-list">
        {session.streams.map((stream) => {
          const status = worker(stream);
          const failure = status?.alive ? undefined : failures[stream.id];
          const starting = !status?.alive && pending.includes(stream.id);
          const state = failure ? 'error' : (status?.state ?? 'disconnected');
          const problem = failure ?? status?.last_error;
          return (
            <li key={stream.id} className="driver-card" data-stream={stream.id}>
              <div className="driver-card-head">
                <h3>{stream.device}</h3>
                <span className={'kit-state ' + (starting ? 'starting' : state)}>
                  {starting ? say('starting') : words.state(state)}
                </span>
              </div>
              <p className="muted">
                <code>{streamDriver(stream)}</code> · {term('role', stream.role)} ·{' '}
                {stream.level_unit}
                {stream.port && ` · ${stream.port}`}
              </p>
              <dl>
                <dt>{say('measurements')}</dt>
                <dd>{status?.measurements ?? 0}</dd>
                {!isSensor(stream) && (
                  <>
                    <dt>{say('last')}</dt>
                    <dd>{utc(status?.last_measurement_at)}</dd>
                  </>
                )}
              </dl>
              {links
                .filter((l) => l.from === stream.id)
                .map((l) => (
                  <p key={l.kind + l.to}>
                    {linkTitle(l.from, l.kind)} → {nameOf(l.to)}
                  </p>
                ))}
              {problem && !starting && <p className="error-text">{problem}</p>}
              {live && (
                <div className="actions">
                  {status?.alive ? (
                    <button
                      type="button"
                      disabled={busy || status.stopping}
                      onClick={() => void act(() => stopStream(api, session.id, stream))}
                    >
                      {say('stop')}
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={blocked}
                      onClick={() =>
                        void run([stream.id], async () => [
                          await startStream(api, session.id, stream),
                        ])
                      }
                    >
                      {say('start')}
                    </button>
                  )}
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** Startup failures are returned once by the core, so the panel keeps them. */
async function track(
  session: string,
  ids: string[],
  setLaunch: (change: (now: Launch) => Launch) => void,
  start: () => Promise<WorkerStatus[]>,
) {
  setLaunch((now) => {
    const failures = now.session === session ? { ...now.failures } : {};
    for (const id of ids) delete failures[id];
    return { session, pending: ids, failures };
  });
  let result: WorkerStatus[] = [];
  try {
    result = await start();
  } finally {
    setLaunch((now) => {
      if (now.session !== session) return now;
      const failures = { ...now.failures };
      for (const w of Array.isArray(result) ? result : [])
        if (!w.alive && w.state === 'error') failures[w.stream_id] = w.last_error || 'error';
      return { session, pending: [], failures };
    });
  }
}

function KitPanel({
  api,
  catalog,
  sessions,
  reload,
  serialPorts,
  visible,
  words,
}: {
  visible: boolean;
  api: Api;
  catalog: DriverCatalog;
  sessions: Session[];
  reload: () => Promise<void>;
  serialPorts: boolean;
  words: Words;
}) {
  const [kit, setKit] = useState(emptyKit);
  const [known, setKnown] = useState<Record<string, Session>>({});
  const [selected, setSelected] = useState(
    () => sessions.filter((s) => isKitSession(s) && s.state === 'running').at(-1)?.id ?? '',
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [launch, setLaunch] = useState<Launch>({ session: '', pending: [], failures: {} });
  const inFlight = useRef(false);
  const ports = useArchiveRead<{ ports: string[] }>(
    api,
    serialPorts && !selected ? '/serial-ports' : undefined,
  );
  const merged = new Map(sessions.filter(isKitSession).map((s) => [s.id, s]));
  for (const s of Object.values(known)) {
    const listed = merged.get(s.id);
    if (!listed || listed.state === 'draft' || s.state === 'stopped') merged.set(s.id, s);
  }
  const session = merged.get(selected);
  const changed = (next: Session) => {
    setKnown((now) => ({ ...now, [next.id]: next }));
    void reload().catch(() => {});
  };
  async function submit(start: boolean) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try {
      const created = await createKit(api, catalog, kit);
      changed({ ...created, streams: created.streams.filter((s) => !isSensor(s)) });
      setKit(emptyKit());
      setSelected(created.id);
      if (start)
        await track(
          created.id,
          created.streams.map((s) => s.id),
          setLaunch,
          () => startKit(api, created, [], changed),
        );
    } catch (cause) {
      setError(message(cause));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  return (
    <>
      {merged.size > 0 && (
        <div className="driver-catalog-tools">
          <label>
            {words.say('pick')}
            <select
              name="kit"
              value={session ? selected : ''}
              disabled={busy}
              onChange={(e) => {
                setSelected(e.target.value);
                setError('');
              }}
            >
              <option value="">{words.say('fresh')}</option>
              {[...merged.values()].reverse().map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name} · {words.state(s.state)}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}
      {error && (
        <p role="alert" className="error-text">
          {error}
        </p>
      )}
      {session ? (
        <KitRun
          key={session.id}
          visible={visible}
          api={api}
          catalog={catalog}
          session={session}
          launch={launch}
          setLaunch={setLaunch}
          changed={changed}
          copy={(full) => {
            setKit(kitFromSession(catalog, full));
            setSelected('');
            setError('');
          }}
          words={words}
        />
      ) : (
        <KitEditor
          catalog={catalog}
          kit={kit}
          update={setKit}
          ports={Array.isArray(ports?.value?.ports) ? ports.value.ports : []}
          busy={busy}
          submit={(start) => void submit(start)}
          words={words}
        />
      )}
    </>
  );
}

export function SensorKitBuilder({
  api,
  sessions,
  reload,
  serialPorts = false,
  sensors = false,
}: {
  api: Api;
  sessions: Session[];
  reload: () => Promise<void>;
  serialPorts?: boolean;
  sensors?: boolean;
}) {
  const locale = useLocale();
  const base = { ...driverText(locale), ...kitText(locale) };
  const words = {
    ...base,
    reason: (code: string) =>
      code === 'sensors_unsupported' ? base.say('noSensors') : base.term('reason', code),
  };
  const [open, setOpen] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [catalog, setCatalog] = useState<DriverCatalog | null>();
  const wanted = open && !catalog;
  useEffect(() => {
    if (!wanted) return;
    const controller = new AbortController();
    api
      .get('/sensor-drivers', controller.signal)
      .then(parseDriverCatalog)
      .then((value) => usableCatalog(value, sensors))
      .then(
        (value) => {
          if (!controller.signal.aborted) setCatalog(value);
        },
        () => {
          if (!controller.signal.aborted) setCatalog(null);
        },
      );
    return () => controller.abort();
  }, [api, wanted, attempt, sensors]);
  return (
    <section className="panel driver-catalog kit-builder" aria-label={words.say('title')}>
      <div className="driver-catalog-head">
        <h2>{words.say('title')}</h2>
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
          {words.say(open ? 'hide' : 'show')}
        </button>
      </div>
      {open && !catalog && (
        <>
          <p className="muted">{words.say('intro')}</p>
          {catalog === undefined ? (
            <p role="status">{words.text('loading')}</p>
          ) : (
            <div role="alert">
              <p>{words.text('failed')}</p>
              <button
                type="button"
                onClick={() => {
                  setCatalog(undefined);
                  setAttempt((n) => n + 1);
                }}
              >
                {words.text('retry')}
              </button>
            </div>
          )}
        </>
      )}
      {/* Kept mounted while hidden so that a draft survives collapsing the panel. */}
      {catalog && (
        <div hidden={!open}>
          <p className="muted">{words.say('intro')}</p>
          <KitPanel
            visible={open}
            api={api}
            catalog={catalog}
            sessions={sessions}
            reload={reload}
            serialPorts={serialPorts}
            words={words}
          />
        </div>
      )}
    </section>
  );
}
