import type { Api } from './api';
import type { Locale } from './i18n';
import type { SensorDriver } from './sensor-drivers';
import type { Session, Stream, WorkerStatus } from './types';
import { encodePathSegment } from './wire';

export type ScalarQuality = 'good' | 'degraded' | 'invalid';
export interface ScalarMeasurement {
  sequence: number;
  id: string;
  session_id: string;
  stream_id: string;
  channel: string;
  value: number;
  unit: string;
  quality: ScalarQuality;
  interval: { started_at: string; ended_at: string };
  adapter: string;
  simulated: boolean;
}
export interface ScalarSensor {
  key: string;
  session: Session;
  stream: Stream;
}
export interface ScalarSnapshot {
  session: Session;
  worker?: WorkerStatus;
  latest: ScalarMeasurement[];
  /** Oldest first. */
  recent: ScalarMeasurement[];
}

export const SCALAR_TREND = 120;
export const SCALAR_OWNER = 'scalar_sensor_card';

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

function isMeasurement(value: unknown): value is ScalarMeasurement {
  return (
    isRecord(value) &&
    Number.isSafeInteger(value.sequence) &&
    typeof value.value === 'number' &&
    Number.isFinite(value.value) &&
    ['id', 'session_id', 'stream_id', 'channel', 'unit', 'adapter'].every(
      (key) => typeof value[key] === 'string',
    ) &&
    ['good', 'degraded', 'invalid'].includes(value.quality as string) &&
    typeof value.simulated === 'boolean' &&
    isRecord(value.interval) &&
    typeof value.interval.started_at === 'string' &&
    typeof value.interval.ended_at === 'string'
  );
}

export function parseScalars(value: unknown, sensor: ScalarSensor): ScalarMeasurement[] {
  if (
    !isRecord(value) ||
    !Array.isArray(value.items) ||
    !value.items.every(
      (item) =>
        isMeasurement(item) &&
        item.session_id === sensor.session.id &&
        item.stream_id === sensor.stream.id,
    )
  )
    throw Error('Invalid scalar measurements');
  return value.items as ScalarMeasurement[];
}

const time = (session: Session) =>
  Date.parse((session as Session & { created_at?: string }).created_at ?? '') || 0;

/** The v1 role enum is closed, so the core serves sensors as marked simulators. */
export const SENSOR_CAPABILITY = 'ori.sensor.v1';
const isSensor = (stream: Stream & { capabilities?: string[] }) =>
  stream.role === 'simulator' && !!stream.capabilities?.includes(SENSOR_CAPABILITY);

/** Sensor streams of every session, running and newest first. */
export function scalarSensors(sessions: Session[]): ScalarSensor[] {
  return sessions
    .map((session, index) => ({ session, index }))
    .sort(
      (a, b) =>
        Number(b.session.state === 'running') - Number(a.session.state === 'running') ||
        time(b.session) - time(a.session) ||
        b.index - a.index,
    )
    .flatMap(({ session }) =>
      (session.streams ?? [])
        .filter(isSensor)
        .map((stream) => ({ key: JSON.stringify([session.id, stream.id]), session, stream })),
    );
}

/** The card starts only drivers that need no endpoint or required settings. */
export const startableDrivers = (drivers: SensorDriver[]) =>
  drivers.filter(
    (driver) =>
      driver.role === 'sensor' &&
      driver.available &&
      driver.connection.kind === 'internal' &&
      !driver.settings.some((setting) => setting.required),
  );

export const ownsSensor = (sensor: ScalarSensor) =>
  sensor.session.metadata?.[SCALAR_OWNER] === true && sensor.session.streams.length === 1;

const sessionPath = (id: string) => '/sessions/' + encodePathSegment(id);
const streamPath = (session: string, stream: string) =>
  sessionPath(session) + '/streams/' + encodePathSegment(stream);

export async function startSensor(api: Api, driver: SensorDriver, name: string) {
  const session = await api.post<Session>('/sessions', {
    name,
    metadata: { [SCALAR_OWNER]: true, receive_only: true },
    streams: [
      {
        device: name,
        role: 'sensor',
        level_unit: driver.unit,
        capabilities: driver.capabilities,
        settings: { adapter: driver.id, period_s: 1 },
      },
    ],
  });
  const stream = session.streams[0];
  try {
    await api.post(sessionPath(session.id) + '/start', {});
    await api.post(streamPath(session.id, stream.id) + '/start', {});
  } catch (error) {
    await api.post(sessionPath(session.id) + '/stop', {}).catch(() => undefined);
    throw error;
  }
  return JSON.stringify([session.id, stream.id]);
}

export async function stopSensor(api: Api, sensor: ScalarSensor) {
  await api.post(sessionPath(sensor.session.id) + '/stop', {});
}

export async function readSensor(
  api: Api,
  sensor: ScalarSensor,
  signal: AbortSignal,
): Promise<ScalarSnapshot> {
  const path = sessionPath(sensor.session.id);
  const root = streamPath(sensor.session.id, sensor.stream.id) + '/scalar-measurements';
  const [session, workers] = await Promise.all([
    api.get<Session>(path, signal),
    api.get<WorkerStatus[]>(path + '/workers', signal).catch(() => []),
  ]);
  const [latest, recent] = await Promise.all([
    api.get(root + '/latest', signal),
    api.get(`${root}?limit=${SCALAR_TREND}`, signal),
  ]);
  return {
    session,
    worker: workers.find((worker) => worker.stream_id === sensor.stream.id),
    latest: parseScalars(latest, sensor),
    recent: parseScalars(recent, sensor).reverse(),
  };
}

/** Polyline points for valid readings; invalid ones are left out of the trend. */
export function trendPoints(values: number[], width: number, height: number) {
  if (values.length < 2) return '';
  const low = Math.min(...values),
    span = Math.max(...values) - low;
  return values
    .map((value, i) => {
      const x = (i / (values.length - 1)) * width;
      const y = span ? height - ((value - low) / span) * height : height / 2;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(' ');
}

export function formatScalar(value: number, locale: Locale) {
  return new Intl.NumberFormat(locale, { maximumSignificantDigits: 6 }).format(value);
}

const words = {
  title: ['Scalar sensors', 'Скалярные датчики'],
  intro: [
    'Original readings of each channel with their unit, quality and UTC time. The core stores them in the archive.',
    'Исходные показания каждого канала с единицей, качеством и временем UTC. Ядро сохраняет их в архиве.',
  ],
  driver: ['Driver', 'Драйвер'],
  start: ['Start sensor', 'Запустить датчик'],
  stop: ['Stop sensor', 'Остановить датчик'],
  sensor: ['Sensor', 'Датчик'],
  none: ['No sensor sessions yet.', 'Сеансов с датчиками пока нет.'],
  noDrivers: [
    'No sensor driver can be started from this card.',
    'Нет драйверов датчиков, которые можно запустить отсюда.',
  ],
  catalogFailed: ['Could not load sensor drivers.', 'Не удалось загрузить драйверы датчиков.'],
  retry: ['Retry', 'Повторить'],
  loading: ['Loading measurements…', 'Загрузка измерений…'],
  failed: ['Could not load measurements.', 'Не удалось загрузить измерения.'],
  actionFailed: ['The command failed:', 'Команда не выполнена:'],
  empty: ['No measurements recorded yet.', 'Измерений пока нет.'],
  synthetic: ['Synthetic data', 'Синтетические данные'],
  trend: ['Recent trend', 'График последних значений'],
  recent: ['Recent measurements', 'Последние измерения'],
  time: ['Time (UTC)', 'Время (UTC)'],
  channel: ['Channel', 'Канал'],
  value: ['Value', 'Значение'],
  quality: ['Quality', 'Качество'],
  good: ['Good', 'Норма'],
  degraded: ['Degraded', 'Снижено'],
  invalid: ['Invalid', 'Недостоверно'],
  running: ['Running', 'Работает'],
  starting: ['Starting', 'Запускается'],
  failing: ['Errors', 'Ошибки'],
  error: ['Failed', 'Отказ'],
  stopped: ['Stopped', 'Остановлен'],
} as const;
export type ScalarText = keyof typeof words;
export const scalarText = (locale: Locale) => (key: ScalarText) =>
  words[key][locale === 'ru' ? 1 : 0];

export function sensorState({ session, worker }: ScalarSnapshot): ScalarText {
  if (worker?.state === 'error') return 'error';
  if (session.state !== 'running' || !worker?.alive) return 'stopped';
  if (worker.state === 'degraded') return 'failing';
  return worker.state === 'running' ? 'running' : 'starting';
}
