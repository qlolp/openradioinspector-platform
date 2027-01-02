import { Api } from './api';
import type { DriverCatalog, DriverSetting, SensorDriver } from './sensor-drivers';
import type { Session, Stream, WorkerStatus } from './types';
import { encodePathSegment, parseWire, stringifyJSON } from './wire';

/** Limit of `ori_sensors::Combination`. */
export const KIT_LIMIT = 32;
const HOST_KEYS = ['adapter', 'period_s', 'max_consecutive_errors'];
const KINDS = ['integer', 'number', 'boolean', 'text', 'object', 'list'] as const;
export type FieldKind = (typeof KINDS)[number];

export interface KitInstance {
  id: string;
  driverId: string;
  name: string;
  endpoint: string;
  /** Raw form input per setting key; an empty string leaves the setting unset. */
  values: Record<string, string>;
  extra: string;
}
export interface KitLink {
  kind: string;
  from: string;
  to: string;
}
export interface Kit {
  name: string;
  instances: KitInstance[];
  links: KitLink[];
}
export type KitIssueCode =
  | 'nameRequired'
  | 'empty'
  | 'tooMany'
  | 'tooManyOfDriver'
  | 'unknownDriver'
  | 'unavailable'
  | 'instanceName'
  | 'endpointRequired'
  | 'endpointInvalid'
  | 'endpointTwice'
  | 'required'
  | 'integer'
  | 'number'
  | 'range'
  | 'choice'
  | 'tooLong'
  | 'json'
  | 'object'
  | 'list'
  | 'unsupported'
  | 'reserved'
  | 'link';
export interface KitIssue {
  code: KitIssueCode;
  /** Advisory issues are left to the driver's own validation. */
  advisory?: boolean;
  instance?: string;
  key?: string;
  detail?: string;
}

export const emptyKit = (): Kit => ({ name: '', instances: [], links: [] });

export function fieldKind(setting: DriverSetting): FieldKind | undefined {
  return KINDS.find((kind) => kind === setting.kind);
}
const structured = (kind?: FieldKind) => kind === 'object' || kind === 'list';
const bytes = (text: string) => new TextEncoder().encode(text).length;
const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/** Stream identifiers are unique across the whole archive. */
export function newId(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, '0'),
  ).join('');
}

export const findDriver = (catalog: DriverCatalog, id: string) =>
  catalog.drivers.find((driver) => driver.id === id);
export const kitLimit = (catalog: DriverCatalog) => Math.min(KIT_LIMIT, catalog.max_instances);
export const needsEndpoint = (driver: SensorDriver) => driver.connection.kind !== 'internal';

/** Schema fields, plus the line rate the core reads for every serial driver. */
export function driverFields(driver: SensorDriver): DriverSetting[] {
  const fields = driver.settings.filter((setting) => setting.key !== 'adapter');
  const { kind, default_baud, allowed_baud } = driver.connection;
  if (
    kind === 'serial' &&
    Array.isArray(allowed_baud) &&
    allowed_baud.length &&
    !fields.some((setting) => setting.key === 'baud')
  )
    fields.push({
      key: 'baud',
      title: 'Baud rate',
      kind: 'integer',
      required: false,
      integer_choices: allowed_baud,
      default_number: default_baud,
    });
  return fields;
}

export function fieldChoices(setting: DriverSetting): string[] {
  const choices = setting.kind === 'text' ? setting.text_choices : setting.integer_choices;
  return Array.isArray(choices) ? choices.map(String) : [];
}

function defaultInput(setting: DriverSetting): string {
  const value = setting.default_number ?? setting.default_text ?? setting.default_boolean;
  return value === undefined || value === null ? '' : String(value);
}

export function canAdd(catalog: DriverCatalog, kit: Kit, driver: SensorDriver): boolean {
  const used = kit.instances.filter((item) => item.driverId === driver.id).length;
  return (
    driver.available &&
    kit.instances.length < kitLimit(catalog) &&
    (driver.max_instances == null || used < driver.max_instances)
  );
}

function freeName(kit: Kit, base: string) {
  const taken = new Set(kit.instances.map((item) => item.name));
  let name = base;
  for (let n = 2; taken.has(name); n++) name = `${base} ${n}`;
  return name;
}

export function addInstance(kit: Kit, driver: SensorDriver, title = driver.title): Kit {
  const values = Object.fromEntries(
    driverFields(driver).map((setting) => [setting.key, defaultInput(setting)]),
  );
  const instance = {
    id: newId(),
    driverId: driver.id,
    name: freeName(kit, title),
    endpoint: '',
    values,
    extra: '',
  };
  return { ...kit, instances: [...kit.instances, instance] };
}

export function duplicateInstance(kit: Kit, id: string): Kit {
  const source = kit.instances.find((item) => item.id === id);
  if (!source) return kit;
  const copy = {
    ...source,
    id: newId(),
    name: freeName(kit, source.name),
    endpoint: '',
    values: { ...source.values },
  };
  return { ...kit, instances: [...kit.instances, copy] };
}

export function removeInstance(kit: Kit, id: string): Kit {
  return {
    ...kit,
    instances: kit.instances.filter((item) => item.id !== id),
    links: kit.links.filter((link) => link.from !== id && link.to !== id),
  };
}

export function linkTargets(
  catalog: DriverCatalog,
  kit: Kit,
  from: KitInstance,
  declared: SensorDriver['links'][number],
) {
  return kit.instances.filter((item) => {
    const role = findDriver(catalog, item.driverId)?.role;
    return item.id !== from.id && role !== undefined && declared.target_roles.includes(role);
  });
}

type Parsed = { value?: unknown; issue?: KitIssueCode; advisory?: boolean };

function parseStructured(text: string): { value: unknown } | undefined {
  try {
    return { value: parseWire(text) };
  } catch {
    return undefined;
  }
}

export function parseField(driver: SensorDriver, setting: DriverSetting, raw: string): Parsed {
  const kind = fieldKind(setting);
  const text = raw.trim();
  if (!kind) return setting.required ? { issue: 'unsupported' } : {};
  if (!text) return setting.required ? { issue: 'required' } : {};
  const hostKey = HOST_KEYS.includes(setting.key) || setting.key === 'baud';
  const advisory = driver.additional_settings === true && !hostKey;
  const outside = (value: unknown, issue: KitIssueCode): Parsed =>
    advisory ? { value, issue, advisory } : { issue };
  const inRange = (value: number) =>
    (setting.min == null || value >= setting.min) && (setting.max == null || value <= setting.max);
  const choices = fieldChoices(setting);
  switch (kind) {
    case 'integer': {
      const value = Number(text);
      if (!/^\d+$/.test(text) || !Number.isSafeInteger(value)) return { issue: 'integer' };
      if (choices.length && !choices.includes(String(value))) return outside(value, 'choice');
      return inRange(value) ? { value } : outside(value, 'range');
    }
    case 'number': {
      const normal = text.replace(',', '.');
      const value = Number(normal);
      if (!/^[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(normal) || !Number.isFinite(value))
        return { issue: 'number' };
      return inRange(value) ? { value } : outside(value, 'range');
    }
    case 'boolean':
      return text === 'true' || text === 'false' ? { value: text === 'true' } : { issue: 'choice' };
    case 'text':
      if (bytes(text) > 4096) return { issue: 'tooLong' };
      return choices.length && !choices.includes(text) ? outside(text, 'choice') : { value: text };
    case 'object':
    case 'list': {
      const parsed = parseStructured(text);
      if (!parsed) return { issue: 'json' };
      const fits = kind === 'list' ? Array.isArray(parsed.value) : isRecord(parsed.value);
      return fits ? { value: parsed.value } : { issue: kind };
    }
    default: {
      const unknown: never = kind;
      throw Error('Unknown setting kind ' + String(unknown));
    }
  }
}

function instanceSettings(driver: SensorDriver, instance: KitInstance) {
  const issues: KitIssue[] = [];
  const entries: [string, unknown][] = [];
  const fields = driverFields(driver);
  for (const setting of fields) {
    const raw = instance.values[setting.key] ?? '';
    const parsed = parseField(driver, setting, raw);
    if (parsed.issue)
      issues.push({
        code: parsed.issue,
        advisory: parsed.advisory,
        instance: instance.id,
        key: setting.key,
      });
    if (parsed.value !== undefined) entries.push([setting.key, parsed.value]);
  }
  const settings: Record<string, unknown> = Object.fromEntries(entries);
  // The core derives its own cadence for scan plans and fast scans when none is given.
  const period = fields.find((setting) => setting.key === 'period_s');
  if (
    driver.additional_settings &&
    period &&
    !period.required &&
    (instance.values.period_s ?? '').trim() === defaultInput(period) &&
    fields.some((s) => structured(fieldKind(s)) && Object.hasOwn(settings, s.key))
  )
    delete settings.period_s;
  if (driver.additional_settings && instance.extra.trim()) {
    const parsed = parseStructured(instance.extra);
    const at = { instance: instance.id, key: '' };
    if (!parsed) issues.push({ code: 'json', ...at });
    else if (!isRecord(parsed.value)) issues.push({ code: 'object', ...at });
    else
      for (const [key, value] of Object.entries(parsed.value)) {
        if (key === 'adapter' || fields.some((setting) => setting.key === key))
          issues.push({ code: 'reserved', detail: key, ...at });
        else Object.defineProperty(settings, key, { value, enumerable: true, configurable: true });
      }
  }
  return { settings: { ...settings, adapter: driver.id }, issues };
}

function endpointKey(driver: SensorDriver, endpoint: string) {
  if (driver.connection.kind !== 'serial') return endpoint;
  const plain = endpoint.replace(/^\\\\[.?]\\/, '');
  return /^com\d+$/i.test(plain) ? plain.toUpperCase() : endpoint;
}

function linkValid(catalog: DriverCatalog, kit: Kit, link: KitLink, index: number) {
  const from = kit.instances.find((item) => item.id === link.from);
  const declared =
    from && findDriver(catalog, from.driverId)?.links.find((l) => l.kind === link.kind);
  if (!from || !declared) return false;
  if (!linkTargets(catalog, kit, from, declared).some((item) => item.id === link.to)) return false;
  const earlier = kit.links
    .slice(0, index)
    .filter((other) => other.from === link.from && other.kind === link.kind);
  return earlier.length < declared.max_links && !earlier.some((other) => other.to === link.to);
}

export function checkKit(catalog: DriverCatalog, kit: Kit): KitIssue[] {
  const issues: KitIssue[] = [];
  if (!kit.name.trim()) issues.push({ code: 'nameRequired' });
  if (!kit.instances.length) issues.push({ code: 'empty' });
  if (kit.instances.length > kitLimit(catalog))
    issues.push({ code: 'tooMany', detail: String(kitLimit(catalog)) });
  const counts = new Map<string, number>();
  const endpoints = new Set<string>();
  for (const instance of kit.instances) {
    const at = { instance: instance.id };
    const driver = findDriver(catalog, instance.driverId);
    if (!driver) {
      issues.push({ code: 'unknownDriver', detail: instance.driverId, ...at });
      continue;
    }
    if (!driver.available) issues.push({ code: 'unavailable', ...at });
    const count = (counts.get(driver.id) ?? 0) + 1;
    counts.set(driver.id, count);
    if (driver.max_instances != null && count > driver.max_instances)
      issues.push({ code: 'tooManyOfDriver', detail: String(driver.max_instances), ...at });
    if (!instance.name.trim() || bytes(instance.name.trim()) > 200)
      issues.push({ code: 'instanceName', ...at });
    if (needsEndpoint(driver)) {
      const endpoint = instance.endpoint.trim();
      const key = endpointKey(driver, endpoint);
      if (!endpoint) issues.push({ code: 'endpointRequired', ...at });
      else if (bytes(endpoint) > 1000 || endpoint.includes('\0'))
        issues.push({ code: 'endpointInvalid', ...at });
      else if (endpoints.has(key)) issues.push({ code: 'endpointTwice', ...at });
      if (endpoint) endpoints.add(key);
    }
    issues.push(...instanceSettings(driver, instance).issues);
  }
  kit.links.forEach((link, index) => {
    if (!linkValid(catalog, kit, link, index))
      issues.push({ code: 'link', instance: link.from, detail: link.kind });
  });
  return issues;
}

export const blocking = (issues: KitIssue[]) => issues.filter((issue) => !issue.advisory);

/** `sensor` streams live in their own collection, outside `session.streams`. */
export const isSensor = (item: { role: string }) => item.role === 'sensor';

/** Hide `sensor` drivers from a core that cannot store them. */
export function usableCatalog(catalog: DriverCatalog, sensors: boolean): DriverCatalog {
  if (sensors) return catalog;
  return {
    ...catalog,
    drivers: catalog.drivers.map((driver) =>
      isSensor(driver) && driver.available
        ? { ...driver, available: false, unavailable_reason: 'sensors_unsupported' }
        : driver,
    ),
  };
}

/**
 * Body for `POST /api/v1/sessions` and the sensor streams attached to it afterwards.
 * The core assigns sensor identifiers, so links name sensors by the keys listed in
 * `sensor_kit.sensors` in creation order. Fresh identifiers allow resubmission.
 */
export function kitSession(catalog: DriverCatalog, kit: Kit) {
  if (blocking(checkKit(catalog, kit)).length) throw Error('Invalid sensor combination');
  const ids = new Map(kit.instances.map((item) => [item.id, newId()]));
  const members = kit.instances.map((instance) => {
    const driver = findDriver(catalog, instance.driverId)!;
    return {
      id: ids.get(instance.id)!,
      device: instance.name.trim(),
      role: driver.role,
      level_unit: driver.unit,
      ...(needsEndpoint(driver) && { port: instance.endpoint.trim() }),
      capabilities: driver.capabilities,
      settings: instanceSettings(driver, instance).settings,
    };
  });
  const sensors = members.filter(isSensor);
  return {
    session: {
      name: kit.name.trim(),
      metadata: {
        receive_only: true,
        hardware_validation: 'not_run',
        sensor_kit: {
          version: 1,
          start: 'parallel',
          links: kit.links.map((link) => ({
            kind: link.kind,
            from: ids.get(link.from)!,
            to: ids.get(link.to)!,
          })),
          ...(sensors.length > 0 && { sensors: sensors.map((s) => s.id) }),
        },
      },
      streams: members.filter((member) => !isSensor(member)),
    },
    sensors: sensors.map(({ device, settings: { adapter, ...settings }, ...member }) => ({
      adapter,
      device,
      ...('port' in member && { port: member.port }),
      settings,
    })),
  };
}

export const isKitSession = (session: Session) => isRecord(session.metadata?.sensor_kit);
export const streamDriver = (stream: Stream) => String(stream.settings?.adapter ?? '');

export function sensorKeys(session: Session): string[] {
  const kit = session.metadata?.sensor_kit;
  return isRecord(kit) && Array.isArray(kit.sensors) ? kit.sensors.map(String) : [];
}

/** Links resolved to stream identifiers; sensors follow the ordinary streams. */
export function sessionLinks(session: Session): KitLink[] {
  const kit = session.metadata?.sensor_kit;
  if (!isRecord(kit) || !Array.isArray(kit.links)) return [];
  const sensors = session.streams.filter(isSensor);
  const ids = new Map(sensorKeys(session).map((key, i) => [key, sensors[i]?.id ?? key]));
  return kit.links
    .filter(
      (link): link is KitLink =>
        isRecord(link) && ['kind', 'from', 'to'].every((key) => typeof link[key] === 'string'),
    )
    .map((link) => ({
      kind: link.kind,
      from: ids.get(link.from) ?? link.from,
      to: ids.get(link.to) ?? link.to,
    }));
}

const pretty = (value: unknown) => stringifyJSON(value as Parameters<typeof stringifyJSON>[0]);

/** Reopen the composition of an earlier session as a new draft. */
export function kitFromSession(catalog: DriverCatalog, session: Session): Kit {
  const instances = session.streams.map((stream): KitInstance => {
    const driverId = streamDriver(stream);
    const driver = findDriver(catalog, driverId);
    const fields = driver ? driverFields(driver) : [];
    const settings = stream.settings ?? {};
    const values = Object.fromEntries(
      fields.map((setting) => {
        const value = Object.hasOwn(settings, setting.key) ? settings[setting.key] : null;
        if (value === null || value === undefined) return [setting.key, ''];
        return [setting.key, structured(fieldKind(setting)) ? pretty(value) : String(value)];
      }),
    );
    const extra = Object.entries(settings).filter(
      ([key]) => key !== 'adapter' && !fields.some((setting) => setting.key === key),
    );
    return {
      id: stream.id,
      driverId,
      name: stream.device,
      endpoint: stream.port ?? '',
      values,
      extra: extra.length ? pretty(Object.fromEntries(extra)) : '',
    };
  });
  return { name: session.name, instances, links: sessionLinks(session) };
}

export const sessionPath = (id: string) => '/sessions/' + encodePathSegment(id);
const sensorPath = (id: string) => '/sensor-streams/' + encodePathSegment(id);
const streamPath = (session: string, stream: Stream) =>
  isSensor(stream)
    ? sensorPath(stream.id)
    : `${sessionPath(session)}/streams/${encodePathSegment(stream.id)}`;

export async function createKit(api: Api, catalog: DriverCatalog, kit: Kit): Promise<Session> {
  const body = kitSession(catalog, kit);
  const session = await api.post<Session>('/sessions', body.session);
  const sensors: Stream[] = [];
  try {
    // Sequential creation keeps the order that links rely on.
    for (const sensor of body.sensors) {
      const record = await api.post<SensorRecord>('/sensor-streams', {
        session_id: session.id,
        ...sensor,
      });
      sensors.push(sensorStream(record));
    }
  } catch (cause) {
    const path = sessionPath(session.id);
    await api
      .post(path + '/start', {})
      .then(() => api.post(path + '/stop', {}))
      .catch(() => undefined);
    throw cause;
  }
  return withSensors(session, sensors);
}

interface SensorRecord {
  id: string;
  device: string;
  adapter: string;
  unit: string;
  port?: string;
  settings?: Record<string, unknown>;
  worker: { state: string; alive: boolean; measurements: number; last_error?: string };
}
export interface KitStatus {
  sensors: Stream[];
  workers: WorkerStatus[];
}

function sensorWorker(record: SensorRecord): WorkerStatus {
  if (!isRecord(record) || typeof record.id !== 'string' || !isRecord(record.worker))
    throw Error('Invalid sensor stream');
  return {
    ...record.worker,
    stream_id: record.id,
    device: record.device,
    adapter: record.adapter,
    current: {},
  };
}

function sensorStream(record: SensorRecord): Stream {
  sensorWorker(record);
  return {
    id: record.id,
    device: record.device,
    role: 'sensor',
    port: record.port ?? '',
    level_unit: record.unit,
    settings: { ...record.settings, adapter: record.adapter },
  };
}

export const withSensors = (session: Session, sensors: Stream[]): Session =>
  sensors.length ? { ...session, streams: [...session.streams, ...sensors] } : session;

/** Serves ordinary and sensor stream status as one polled resource. */
export function kitStatusApi(api: Api, session: string, sensors: boolean): Api {
  return new Api({
    async request(path, _, signal) {
      const [workers, page] = await Promise.all([
        api.get<WorkerStatus[]>(path.slice('/api/v1'.length), signal),
        sensors
          ? api.get<{ schema_version: number; items: SensorRecord[] }>(
              `/sensor-streams?session_id=${encodeURIComponent(session)}&limit=${KIT_LIMIT}`,
              signal,
            )
          : { schema_version: 1, items: [] },
      ]);
      if (!Array.isArray(workers) || page?.schema_version !== 1 || !Array.isArray(page.items))
        throw Error('Invalid stream status');
      // The core lists the newest sensor first.
      const records = [...page.items].reverse();
      const data: KitStatus = {
        workers: [...workers, ...records.map(sensorWorker)],
        sensors: records.map(sensorStream),
      };
      return { contract: 'openradioinspector-platform', contract_version: 1, data };
    },
  });
}

/**
 * Start every idle stream at once. The core starts the ordinary streams of a fresh
 * kit in one request; sensors and the rest of a partly running kit start individually.
 */
export async function startKit(
  api: Api,
  session: Session,
  workers: WorkerStatus[],
  started: (session: Session) => void,
): Promise<WorkerStatus[]> {
  const path = sessionPath(session.id);
  if (session.state === 'draft') started(await api.post<Session>(path + '/start', {}));
  const alive = new Set(workers.filter((w) => w.alive).map((w) => w.stream_id));
  const batch = !alive.size && session.streams.some((stream) => !isSensor(stream));
  const single = session.streams.filter(
    (stream) => !alive.has(stream.id) && (!batch || isSensor(stream)),
  );
  const apart = Promise.all(single.map((stream) => startStream(api, session.id, stream)));
  try {
    const together = batch ? await api.post<WorkerStatus[]>(path + '/workers/start', {}) : [];
    return [...together, ...(await apart)];
  } finally {
    await apart;
  }
}

export async function startStream(api: Api, session: string, stream: Stream) {
  try {
    const path = streamPath(session, stream) + '/start';
    return isSensor(stream)
      ? sensorWorker(await api.post<SensorRecord>(path, {}))
      : await api.post<WorkerStatus>(path, {});
  } catch (cause) {
    return {
      stream_id: stream.id,
      device: stream.device,
      adapter: streamDriver(stream),
      state: 'error',
      alive: false,
      measurements: 0,
      current: {},
      last_error: cause instanceof Error ? cause.message : String(cause),
    } satisfies WorkerStatus;
  }
}

export function stopStream(api: Api, session: string, stream: Stream) {
  return api.post(
    streamPath(session, stream) + '/stop',
    isSensor(stream) ? {} : { mode: 'graceful' },
  );
}
