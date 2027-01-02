import type { Api } from './api';
import {
  parseScalars,
  type ScalarMeasurement,
  type ScalarSensor,
  type SensorStream,
} from './scalar-sensors';
import type { SensorDriver } from './sensor-drivers';
import { isKitSession, isSensor, sessionPath, streamDriver, withSensors } from './sensor-kit';
import type { Observation, Session, Stream, Sweep, WorkerStatus } from './types';
import { encodePathSegment } from './wire';

export const DESK_POLL_MS = 1500;
export const DESK_READ_TIMEOUT_MS = 10000;
export const DESK_TREND = 60;
export const DESK_LIMIT = 32;
const TRACE_BUCKETS = 160;

export type DeskKind = 'spectrum' | 'receiver' | 'scalar';
export type DeskState = 'running' | 'starting' | 'stopping' | 'failing' | 'error' | 'stopped';
export type DeskCommand = 'start' | 'stop' | 'restart' | 'tune';

export type DeskWorker = Pick<
  WorkerStatus,
  'state' | 'alive' | 'measurements' | 'last_error' | 'stopping'
>;

export interface DeskMember {
  stream: Stream;
  kind: DeskKind;
  simulated: boolean;
  driver?: SensorDriver;
  sensor?: SensorStream;
}

export type DeskReading =
  | { kind: 'spectrum'; sweep?: Sweep }
  | { kind: 'receiver'; observations: Observation[] }
  | { kind: 'scalar'; latest: ScalarMeasurement[]; recent: ScalarMeasurement[] };

export interface DeskTile {
  member: DeskMember;
  /** Undefined until the first status arrives. */
  worker?: DeskWorker;
  reading?: DeskReading;
  command?: DeskCommand;
  commandError?: string;
  statusError?: string;
  readingError?: string;
  /** Consecutive failed reads; drives the back-off. */
  misses: number;
}

export interface DeskSnapshot {
  session: Session;
  tiles: DeskTile[];
  loaded: boolean;
  sensorsError?: string;
  hidden: number;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const message = (cause: unknown) => (cause instanceof Error ? cause.message : String(cause));
const sensorPath = (id: string) => '/sensor-streams/' + encodePathSegment(id);
const streamPath = (session: string, stream: Stream) =>
  isSensor(stream)
    ? sensorPath(stream.id)
    : `${sessionPath(session)}/streams/${encodePathSegment(stream.id)}`;

const created = (session: Session) =>
  Date.parse((session as Session & { created_at?: string }).created_at ?? '') || 0;
const rank = (session: Session) =>
  session.state === 'running' ? 0 : session.state === 'draft' ? 1 : 2;

/** Only combinations from the builder are offered, so guard sessions stay untouched. */
export const deskSessions = (sessions: Session[]) =>
  sessions.filter(isKitSession).sort((a, b) => rank(a) - rank(b) || created(b) - created(a));

export const deskOpen = (session: Session) =>
  session.state === 'running' || session.state === 'draft';

export function deskKind(stream: Stream, driver?: SensorDriver): DeskKind {
  if (isSensor(stream)) return 'scalar';
  const kinds = driver?.channels.map((channel) => channel.kind) ?? [];
  if (kinds.includes('spectrum')) return 'spectrum';
  if (kinds.includes('receiver_observation')) return 'receiver';
  return stream.role === 'receiver' ? 'receiver' : 'spectrum';
}

function isWorker(value: unknown): value is DeskWorker {
  return isRecord(value) && typeof value.state === 'string' && typeof value.alive === 'boolean';
}

function parseSensor(value: unknown, session: string): SensorStream {
  if (
    !isRecord(value) ||
    value.role !== 'sensor' ||
    value.session_id !== session ||
    !['id', 'device', 'adapter', 'unit'].every((key) => typeof value[key] === 'string') ||
    typeof value.simulated !== 'boolean' ||
    !isWorker(value.worker)
  )
    throw Error('Invalid sensor stream');
  return value as unknown as SensorStream;
}

export function deskMembers(
  session: Session,
  sensors: SensorStream[],
  drivers: SensorDriver[],
): DeskMember[] {
  const find = (id: string) => drivers.find((driver) => driver.id === id);
  const instruments = session.streams
    .filter((stream) => !isSensor(stream))
    .map((stream): DeskMember => {
      const driver = find(streamDriver(stream));
      return { stream, driver, kind: deskKind(stream, driver), simulated: !!driver?.simulated };
    });
  return [
    ...instruments,
    ...sensors.map((sensor): DeskMember => {
      const extra = sensor as SensorStream & { port?: string; settings?: object };
      return {
        stream: {
          id: sensor.id,
          device: sensor.device,
          role: 'sensor',
          port: extra.port ?? '',
          level_unit: sensor.unit,
          settings: { ...extra.settings, adapter: sensor.adapter },
        },
        kind: 'scalar',
        simulated: sensor.simulated,
        driver: find(sensor.adapter),
        sensor,
      };
    }),
  ];
}

export const deskComposition = (snapshot: DeskSnapshot) =>
  withSensors(
    snapshot.session,
    snapshot.tiles.filter((tile) => tile.member.sensor).map((tile) => tile.member.stream),
  );

function owned<T extends Sweep | Observation>(value: unknown, session: string, stream: string) {
  if (
    !Array.isArray(value) ||
    !value.every(
      (item) =>
        isRecord(item) &&
        item.session_id === session &&
        item.stream_id === stream &&
        isRecord(item.interval) &&
        typeof item.interval.ended_at === 'string' &&
        typeof item.level_unit === 'string',
    )
  )
    throw Error('Invalid measurements');
  return value as T[];
}

export async function readDesk(
  api: Api,
  session: Session,
  member: DeskMember,
  signal: AbortSignal,
): Promise<DeskReading> {
  const id = member.stream.id;
  const list = (name: string, limit: number) =>
    api.get(
      `${sessionPath(session.id)}/${name}?stream_id=${encodeURIComponent(id)}&limit=${limit}`,
      signal,
    );
  switch (member.kind) {
    case 'spectrum': {
      const sweep = owned<Sweep>(await list('sweeps', 1), session.id, id).at(-1);
      if (
        sweep &&
        (!Array.isArray(sweep.levels) ||
          !Array.isArray(sweep.frequencies_hz) ||
          !sweep.levels.length ||
          sweep.levels.length !== sweep.frequencies_hz.length ||
          !sweep.levels.every(Number.isFinite))
      )
        throw Error('Invalid sweep');
      return { kind: 'spectrum', sweep };
    }
    case 'receiver': {
      const observations = owned<Observation>(
        await list('observations', DESK_TREND),
        session.id,
        id,
      );
      if (observations.some((o) => o.level != null && !Number.isFinite(o.level)))
        throw Error('Invalid observation');
      return { kind: 'receiver', observations };
    }
    case 'scalar': {
      const sensor = { key: id, session, stream: member.sensor! } satisfies ScalarSensor;
      const path = sensorPath(id) + '/measurements';
      const [latest, recent] = await Promise.all([
        api.get(path + '/latest', signal),
        api.get(`${path}?limit=${DESK_TREND * 2}`, signal),
      ]);
      return {
        kind: 'scalar',
        latest: parseScalars(latest, sensor),
        recent: parseScalars(recent, sensor).reverse(),
      };
    }
    default: {
      const never: never = member.kind;
      throw Error(String(never));
    }
  }
}

/** Peak of a sweep and a display trace that keeps the maximum of each bucket. */
export function sweepSummary(sweep: Sweep) {
  let peak = 0;
  sweep.levels.forEach((level, i) => {
    if (level > sweep.levels[peak]) peak = i;
  });
  const size = Math.ceil(sweep.levels.length / TRACE_BUCKETS);
  const trace: number[] = [];
  for (let i = 0; i < sweep.levels.length; i += size)
    trace.push(Math.max(...sweep.levels.slice(i, i + size)));
  return {
    level: sweep.levels[peak],
    frequency: sweep.frequencies_hz[peak],
    low: sweep.frequencies_hz[0],
    high: sweep.frequencies_hz[sweep.frequencies_hz.length - 1],
    trace,
  };
}

/** Trend of the tuned frequency only, in the original unit. */
export function receiverTrend(observations: Observation[]) {
  const last = observations.at(-1);
  if (!last) return [];
  return observations
    .filter(
      (o) =>
        String(o.frequency_hz) === String(last.frequency_hz) &&
        o.level_unit === last.level_unit &&
        typeof o.level === 'number',
    )
    .map((o) => o.level as number);
}

export function parseTune(raw: string): number | undefined {
  const text = raw.replace(/[\s_]/g, '');
  const value = /^\d+$/.test(text) ? Number(text) : NaN;
  return Number.isSafeInteger(value) && value > 0 ? value : undefined;
}

export function deskState(tile: DeskTile): DeskState {
  const worker = tile.worker;
  if (tile.command === 'start' || tile.command === 'restart') return 'starting';
  if (tile.command === 'stop' || (worker?.alive && worker.stopping)) return 'stopping';
  if (!worker?.alive) return worker?.state === 'error' || tile.commandError ? 'error' : 'stopped';
  if (worker.state === 'degraded') return 'failing';
  return worker.state === 'connecting' || worker.state === 'starting' ? 'starting' : 'running';
}

export const deskProblem = (tile: DeskTile) =>
  tile.commandError ??
  (tile.worker && ['error', 'degraded'].includes(tile.worker.state)
    ? tile.worker.last_error
    : undefined);

const IDLE: DeskWorker = { state: 'disconnected', alive: false, measurements: 0 };

interface Loop {
  timer?: ReturnType<typeof setTimeout>;
  abort?: AbortController;
  /** Status marker of the last successful read. */
  seen?: string;
}

/** Each tile polls and executes commands on its own, so one failure stays local. */
export class DeskController {
  private snapshot: DeskSnapshot;
  private listeners = new Set<() => void>();
  private loops = new Map<string, Loop>();
  private life = new AbortController();
  private sessionTimer?: ReturnType<typeof setTimeout>;
  private workers?: Promise<WorkerStatus[]>;
  private opening?: Promise<void>;

  constructor(
    private api: Api,
    session: Session,
    private drivers: SensorDriver[],
    private sensors: boolean,
    private changed: () => void = () => undefined,
  ) {
    this.snapshot = { session, tiles: [], loaded: false, hidden: 0 };
  }

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => void this.listeners.delete(listener);
  };
  get = () => this.snapshot;

  private set(change: Partial<DeskSnapshot>) {
    this.snapshot = { ...this.snapshot, ...change };
    this.listeners.forEach((listener) => listener());
  }
  private tile(id: string) {
    return this.snapshot.tiles.find((tile) => tile.member.stream.id === id);
  }
  private patch(id: string, change: Partial<DeskTile>) {
    this.set({
      tiles: this.snapshot.tiles.map((tile) =>
        tile.member.stream.id === id ? { ...tile, ...change } : tile,
      ),
    });
  }

  private async bounded<T>(signal: AbortSignal, read: (signal: AbortSignal) => Promise<T>) {
    const abort = new AbortController();
    const cancel = () => abort.abort();
    signal.addEventListener('abort', cancel);
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      return await Promise.race([
        read(abort.signal),
        new Promise<never>((_, reject) => {
          timer = setTimeout(() => {
            reject(Error('timeout'));
            abort.abort();
          }, DESK_READ_TIMEOUT_MS);
        }),
      ]);
    } finally {
      clearTimeout(timer);
      signal.removeEventListener('abort', cancel);
    }
  }

  async open() {
    this.close();
    const life = (this.life = new AbortController());
    await this.load(life.signal);
    if (!life.signal.aborted) void this.watch(life.signal);
  }

  close() {
    this.life.abort();
    clearTimeout(this.sessionTimer);
    for (const loop of this.loops.values()) {
      clearTimeout(loop.timer);
      loop.abort?.abort();
    }
    this.loops.clear();
    this.workers = undefined;
  }

  private async load(signal: AbortSignal) {
    const { session } = this.snapshot;
    let sensors: SensorStream[] = [];
    let sensorsError: string | undefined;
    if (this.sensors) {
      try {
        const page = await this.bounded(signal, (s) =>
          this.api.get(`/sensor-streams?session_id=${encodeURIComponent(session.id)}&limit=100`, s),
        );
        if (!isRecord(page) || page.schema_version !== 1 || !Array.isArray(page.items))
          throw Error('Invalid sensor stream list');
        // The core lists the newest sensor first.
        sensors = page.items.map((item) => parseSensor(item, session.id)).reverse();
      } catch (cause) {
        sensorsError = message(cause);
      }
    }
    if (signal.aborted) return;
    const members = deskMembers(session, sensors, this.drivers);
    const tiles = members
      .slice(0, DESK_LIMIT)
      .map(
        (member): DeskTile =>
          this.tile(member.stream.id) ?? { member, worker: member.sensor?.worker, misses: 0 },
      );
    this.set({
      tiles,
      loaded: true,
      sensorsError,
      hidden: Math.max(0, members.length - DESK_LIMIT),
    });
    for (const tile of tiles) {
      const id = tile.member.stream.id;
      if (!this.loops.has(id)) {
        this.loops.set(id, {});
        void this.poll(id);
      }
    }
  }

  retrySensors() {
    return this.load(this.life.signal);
  }

  private async watch(signal: AbortSignal) {
    if (!deskOpen(this.snapshot.session)) return;
    this.sessionTimer = setTimeout(async () => {
      try {
        const next = await this.bounded(signal, (s) =>
          this.api.get<Session>(sessionPath(this.snapshot.session.id), s),
        );
        if (signal.aborted) return;
        if (next?.state && next.state !== this.snapshot.session.state) this.adopt(next);
      } catch {
        // Tiles report their own read failures.
      }
      if (!signal.aborted) void this.watch(signal);
    }, DESK_POLL_MS * 2);
  }

  private adopt(session: Session) {
    this.set({ session });
    if (!deskOpen(session)) for (const id of this.loops.keys()) this.refresh(id);
  }

  private instrumentStatus(id: string): Promise<DeskWorker> {
    if (!this.workers) {
      const request = this.bounded(this.life.signal, (s) =>
        this.api.get<WorkerStatus[]>(sessionPath(this.snapshot.session.id) + '/workers', s),
      ).then((value) => {
        if (!Array.isArray(value) || !value.every(isWorker)) throw Error('Invalid stream status');
        return value;
      });
      this.workers = request;
      const clear = () => {
        if (this.workers === request) this.workers = undefined;
      };
      request.then(clear, clear);
    }
    return this.workers.then((list) => list.find((worker) => worker.stream_id === id) ?? IDLE);
  }

  refresh(id: string) {
    const loop = this.loops.get(id);
    if (!loop) return;
    clearTimeout(loop.timer);
    loop.abort?.abort();
    loop.seen = undefined;
    this.workers = undefined;
    void this.poll(id);
  }

  private async poll(id: string) {
    const loop = this.loops.get(id);
    const tile = this.tile(id);
    if (!loop || !tile) return;
    const { signal } = (loop.abort = new AbortController());
    const { session } = this.snapshot;
    const { member } = tile;
    let worker = tile.worker;
    let statusError: string | undefined;
    try {
      worker = await this.status(member, signal);
    } catch (cause) {
      statusError = message(cause);
    }
    if (signal.aborted) return;
    const recovered = worker?.alive && !tile.worker?.alive && !tile.command;
    this.patch(id, {
      worker,
      statusError,
      ...(recovered && { commandError: undefined }),
    });

    const marker = worker && `${worker.state}:${worker.alive}:${worker.measurements}`;
    let readingError: string | undefined;
    if (marker === undefined || marker !== loop.seen) {
      try {
        const reading = await this.bounded(signal, (s) => readDesk(this.api, session, member, s));
        if (signal.aborted) return;
        loop.seen = statusError ? undefined : marker;
        this.patch(id, { reading, readingError });
      } catch (cause) {
        if (signal.aborted) return;
        readingError = message(cause);
        this.patch(id, { readingError });
      }
    }
    const misses = statusError || readingError ? (this.tile(id)?.misses ?? 0) + 1 : 0;
    if (misses !== this.tile(id)?.misses) this.patch(id, { misses });
    if (misses || worker?.alive || deskOpen(this.snapshot.session))
      loop.timer = setTimeout(() => void this.poll(id), DESK_POLL_MS * 2 ** Math.min(misses, 3));
  }

  /** Concurrent starts share one transition of a draft session. */
  private ensureRunning() {
    if (this.snapshot.session.state !== 'draft') return Promise.resolve();
    this.opening ??= this.api
      .post<Session>(sessionPath(this.snapshot.session.id) + '/start', {})
      .then((session) => {
        this.adopt(session);
        this.changed();
      })
      .finally(() => (this.opening = undefined));
    return this.opening;
  }

  private async start(path: string, member: DeskMember) {
    await this.ensureRunning();
    const value = await this.api.post(path + '/start', {});
    const worker = member.sensor
      ? parseSensor(value, this.snapshot.session.id).worker
      : (value as DeskWorker);
    if (!isWorker(worker)) throw Error('Invalid stream status');
    this.patch(member.stream.id, { worker });
    if (worker.state === 'error') throw Error(worker.last_error || 'error');
  }

  private status(member: DeskMember, signal: AbortSignal): Promise<DeskWorker> {
    const id = member.stream.id;
    if (!member.sensor) return this.instrumentStatus(id);
    return this.bounded(signal, (s) => this.api.get(sensorPath(id), s)).then(
      (value) => parseSensor(value, this.snapshot.session.id).worker,
    );
  }

  private async exited(member: DeskMember) {
    for (let attempt = 0; attempt < 20; attempt++) {
      this.workers = undefined;
      const worker = await this.status(member, new AbortController().signal);
      if (!worker.alive) return;
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    throw Error('timeout');
  }

  private async stop(path: string, member: DeskMember) {
    const value = await this.api.post(path + '/stop', member.sensor ? {} : { mode: 'graceful' });
    const worker = member.sensor && isRecord(value) ? value.worker : value;
    if (isWorker(worker)) this.patch(member.stream.id, { worker });
  }

  async run(id: string, command: DeskCommand, frequency?: number) {
    const tile = this.tile(id);
    if (!tile || tile.command) return;
    const { member } = tile;
    const path = streamPath(this.snapshot.session.id, member.stream);
    this.patch(id, { command, commandError: undefined });
    try {
      switch (command) {
        case 'start':
          await this.start(path, member);
          break;
        case 'stop':
          await this.stop(path, member);
          break;
        case 'restart':
          await this.stop(path, member);
          if (this.tile(id)?.worker?.alive) await this.exited(member);
          await this.start(path, member);
          break;
        case 'tune':
          await this.api.post(path + '/tune', { frequency_hz: frequency });
          break;
        default: {
          const never: never = command;
          throw Error(String(never));
        }
      }
    } catch (cause) {
      this.patch(id, { commandError: message(cause) });
    }
    this.patch(id, { command: undefined });
    this.refresh(id);
  }

  /** Group commands fan out and never wait on one another. */
  runAll(command: 'start' | 'stop') {
    const targets = this.snapshot.tiles.filter(
      (tile) => !tile.command && tile.worker && tile.worker.alive === (command === 'stop'),
    );
    return Promise.allSettled(targets.map((tile) => this.run(tile.member.stream.id, command)));
  }
}
