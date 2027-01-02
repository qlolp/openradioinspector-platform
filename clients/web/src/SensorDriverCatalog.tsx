import { useEffect, useState } from 'react';
import type { Api } from './api';
import { useLocale } from './i18n';
import {
  driverText,
  filterDrivers,
  parseDriverCatalog,
  settingDefault,
  settingRange,
  type DriverCatalog,
  type DriverFilter,
  type SensorDriver,
} from './sensor-drivers';
import './SensorDriverCatalog.css';

const filters: DriverFilter[] = ['all', 'available', 'hardware', 'simulated'];
type Words = ReturnType<typeof driverText>;

function DriverCard({ driver, words }: { driver: SensorDriver; words: Words }) {
  const { text, term, label } = words;
  const { connection } = driver;
  return (
    <li className="driver-card" data-driver={driver.id}>
      <div className="driver-card-head">
        <h3>{label(driver.title)}</h3>
        <span className={driver.available ? 'driver-state ready' : 'driver-state'}>
          {text(driver.available ? 'ready' : 'unavailable')}
        </span>
      </div>
      <code>{driver.id}</code>
      {!driver.available && driver.unavailable_reason && (
        <p className="driver-reason">{term('reason', driver.unavailable_reason)}</p>
      )}
      {driver.description && <p className="muted">{label(driver.description)}</p>}
      <dl>
        <dt>{text('role')}</dt>
        <dd>{term('role', driver.role)}</dd>
        <dt>{text('connection')}</dt>
        <dd>
          {term('connection', connection.kind)}
          {connection.default_baud !== undefined && `, ${connection.default_baud} ${text('baud')}`}
        </dd>
        <dt>{text('validation')}</dt>
        <dd>{term('validation', driver.validation)}</dd>
        <dt>{text('channels')}</dt>
        <dd>
          {driver.channels.map((channel) => (
            <div key={channel.id}>
              {label(channel.title)} ({channel.unit}) · {term('channel', channel.kind)}
            </div>
          ))}
        </dd>
        {driver.capabilities.length > 0 && (
          <>
            <dt>{text('capabilities')}</dt>
            <dd>{driver.capabilities.map((c) => term('capability', c)).join(', ')}</dd>
          </>
        )}
        {driver.profiles.length > 0 && (
          <>
            <dt>{text('profiles')}</dt>
            <dd>{driver.profiles.join(', ')}</dd>
          </>
        )}
        {driver.links.length > 0 && (
          <>
            <dt>{text('links')}</dt>
            <dd>
              {driver.links.map((link) => (
                <div key={link.kind}>
                  {label(link.title)} → {link.target_roles.map((r) => term('role', r)).join(', ')}
                </div>
              ))}
            </dd>
          </>
        )}
      </dl>
      {driver.max_instances !== undefined && (
        <p>
          {text('maxInstances')} {driver.max_instances}
        </p>
      )}
      {driver.settings.length > 0 && (
        <details>
          <summary>
            {text('settings')} ({driver.settings.length})
          </summary>
          <div className="driver-settings">
            <table>
              <thead>
                <tr>
                  <th scope="col">{text('setting')}</th>
                  <th scope="col">{text('default')}</th>
                  <th scope="col">{text('range')}</th>
                </tr>
              </thead>
              <tbody>
                {driver.settings.map((setting) => (
                  <tr key={setting.key}>
                    <th scope="row">
                      {label(setting.title)}
                      {setting.required && ` (${text('required')})`}
                      <code>{setting.key}</code>
                    </th>
                    <td>{settingDefault(setting) ?? '—'}</td>
                    <td>{settingRange(setting) ?? term('kind', setting.kind)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {driver.additional_settings && <p className="muted">{text('additional')}</p>}
        </details>
      )}
    </li>
  );
}

export function SensorDriverCatalog({ api }: { api: Api }) {
  const words = driverText(useLocale());
  const { text } = words;
  const [open, setOpen] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [filter, setFilter] = useState<DriverFilter>('all');
  const [loaded, setLoaded] = useState<{ owner: Api; value: DriverCatalog | null }>();
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    api
      .get('/sensor-drivers', controller.signal)
      .then(parseDriverCatalog)
      .then(
        (value) => {
          if (!controller.signal.aborted) setLoaded({ owner: api, value });
        },
        () => {
          if (!controller.signal.aborted) setLoaded({ owner: api, value: null });
        },
      );
    return () => controller.abort();
  }, [api, open, attempt]);
  const catalog = loaded?.owner === api ? loaded.value : undefined;
  const shown = catalog ? filterDrivers(catalog.drivers, filter) : [];
  return (
    <section className="panel driver-catalog" aria-label={text('title')}>
      <div className="driver-catalog-head">
        <h2>{text('title')}</h2>
        <button
          type="button"
          aria-expanded={open}
          onClick={() => {
            setLoaded(undefined);
            setOpen(!open);
          }}
        >
          {text(open ? 'hide' : 'show')}
        </button>
      </div>
      {open && (
        <div>
          <p className="muted">{text('intro')}</p>
          {catalog === undefined ? (
            <p role="status">{text('loading')}</p>
          ) : catalog === null ? (
            <div role="alert">
              <p>{text('failed')}</p>
              <button
                type="button"
                onClick={() => {
                  setLoaded(undefined);
                  setAttempt((n) => n + 1);
                }}
              >
                {text('retry')}
              </button>
            </div>
          ) : (
            <>
              <div className="driver-catalog-tools">
                <label>
                  {text('filter')}
                  <select
                    value={filter}
                    onChange={(event) => setFilter(event.target.value as DriverFilter)}
                  >
                    {filters.map((item) => (
                      <option key={item} value={item}>
                        {text(item)} ({filterDrivers(catalog.drivers, item).length})
                      </option>
                    ))}
                  </select>
                </label>
                <span className="muted">
                  {text('limit')} {catalog.max_instances}
                </span>
              </div>
              {shown.length ? (
                <ul className="driver-list">
                  {shown.map((driver) => (
                    <DriverCard key={driver.id} driver={driver} words={words} />
                  ))}
                </ul>
              ) : (
                <p role="status">{text('empty')}</p>
              )}
            </>
          )}
        </div>
      )}
    </section>
  );
}
