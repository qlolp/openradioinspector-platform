import type { Locale } from './i18n';

export interface DriverSetting {
  key: string;
  title: string;
  kind: string;
  required: boolean;
  unit?: string;
  min?: number;
  max?: number;
  integer_choices?: number[];
  text_choices?: string[];
  default_number?: number;
  default_text?: string;
  default_boolean?: boolean;
}

export interface DriverChannel {
  id: string;
  title: string;
  kind: string;
  unit: string;
  quantity?: string;
}

export interface SensorDriver {
  id: string;
  title: string;
  description: string;
  role: string;
  unit: string;
  simulated: boolean;
  validation: string;
  connection: { kind: string; default_baud?: number; allowed_baud?: number[] };
  channels: DriverChannel[];
  settings: DriverSetting[];
  additional_settings: boolean;
  capabilities: string[];
  profiles: string[];
  links: { kind: string; title: string; target_roles: string[]; max_links: number }[];
  max_instances?: number;
  available: boolean;
  unavailable_reason?: string;
}

export interface DriverCatalog {
  schema_version: number;
  max_instances: number;
  drivers: SensorDriver[];
}

export type DriverFilter = 'all' | 'available' | 'hardware' | 'simulated';

const isText = (value: unknown) => typeof value === 'string';
const isList = (value: unknown, check: (item: unknown) => boolean = () => true) =>
  Array.isArray(value) && value.every(check);
const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const titled = (value: unknown) => isRecord(value) && isText(value.title);

function isDriver(value: unknown): value is SensorDriver {
  return (
    isRecord(value) &&
    ['id', 'title', 'description', 'role', 'unit', 'validation'].every((k) => isText(value[k])) &&
    typeof value.simulated === 'boolean' &&
    typeof value.available === 'boolean' &&
    isRecord(value.connection) &&
    isText(value.connection.kind) &&
    isList(value.channels, titled) &&
    isList(value.settings, titled) &&
    isList(
      value.links,
      (link) => titled(link) && isList((link as { target_roles: unknown }).target_roles),
    ) &&
    isList(value.capabilities, isText) &&
    isList(value.profiles, isText)
  );
}

/** Reject responses this client cannot render instead of failing mid-render. */
export function parseDriverCatalog(value: unknown): DriverCatalog {
  if (
    !isRecord(value) ||
    value.schema_version !== 1 ||
    typeof value.max_instances !== 'number' ||
    !isList(value.drivers, isDriver)
  )
    throw Error('Unsupported driver catalog');
  return value as unknown as DriverCatalog;
}

export function filterDrivers(drivers: SensorDriver[], filter: DriverFilter): SensorDriver[] {
  switch (filter) {
    case 'all':
      return drivers;
    case 'available':
      return drivers.filter((driver) => driver.available);
    case 'hardware':
      return drivers.filter((driver) => !driver.simulated);
    case 'simulated':
      return drivers.filter((driver) => driver.simulated);
    default: {
      const unknown: never = filter;
      throw Error('Unknown driver filter ' + String(unknown));
    }
  }
}

const withUnit = (text: string, unit?: string) => (unit ? `${text} ${unit}` : text);

export function settingDefault(setting: DriverSetting): string | undefined {
  const value = setting.default_number ?? setting.default_text ?? setting.default_boolean;
  return value === undefined ? undefined : withUnit(String(value), setting.unit);
}

export function settingRange(setting: DriverSetting): string | undefined {
  const choices = setting.integer_choices ?? setting.text_choices;
  if (Array.isArray(choices) && choices.length) return withUnit(choices.join(', '), setting.unit);
  const { min, max } = setting;
  if (min !== undefined && max !== undefined) return withUnit(`${min} – ${max}`, setting.unit);
  if (min !== undefined) return withUnit(`≥ ${min}`, setting.unit);
  if (max !== undefined) return withUnit(`≤ ${max}`, setting.unit);
  return setting.unit;
}

const en = {
  title: 'Instrument and sensor drivers',
  show: 'Show driver catalog',
  hide: 'Hide driver catalog',
  intro: 'Drivers built into this core. Viewing the catalog does not open any device.',
  loading: 'Loading driver catalog…',
  failed: 'The driver catalog could not be loaded.',
  retry: 'Retry',
  filter: 'Show',
  all: 'All drivers',
  available: 'Available now',
  hardware: 'Hardware',
  simulated: 'Simulators',
  empty: 'No drivers match this filter.',
  limit: 'Concurrent streams on this node: up to',
  ready: 'Available',
  unavailable: 'Unavailable',
  role: 'Role',
  connection: 'Connection',
  validation: 'Verification',
  channels: 'Channels',
  capabilities: 'Capabilities',
  profiles: 'Profiles',
  links: 'Links to other streams',
  maxInstances: 'Instances per combination: up to',
  settings: 'Settings',
  setting: 'Setting',
  default: 'Default',
  range: 'Allowed values',
  required: 'required',
  additional: 'Common settings are listed. The driver may accept others and validates them itself.',
  baud: 'baud',
};
export type DriverText = keyof typeof en;

const ru: Record<DriverText, string> = {
  title: 'Драйверы приборов и датчиков',
  show: 'Показать каталог драйверов',
  hide: 'Скрыть каталог драйверов',
  intro: 'Драйверы, встроенные в это ядро. Просмотр каталога не открывает приборы.',
  loading: 'Загрузка каталога драйверов…',
  failed: 'Не удалось загрузить каталог драйверов.',
  retry: 'Повторить',
  filter: 'Показать',
  all: 'Все драйверы',
  available: 'Доступные сейчас',
  hardware: 'Оборудование',
  simulated: 'Симуляторы',
  empty: 'Нет драйверов, подходящих под фильтр.',
  limit: 'Одновременных потоков на узле: до',
  ready: 'Доступен',
  unavailable: 'Недоступен',
  role: 'Роль',
  connection: 'Подключение',
  validation: 'Проверка',
  channels: 'Каналы',
  capabilities: 'Возможности',
  profiles: 'Профили',
  links: 'Связи с другими потоками',
  maxInstances: 'Экземпляров в одной комбинации: до',
  settings: 'Настройки',
  setting: 'Параметр',
  default: 'По умолчанию',
  range: 'Допустимые значения',
  required: 'обязательный',
  additional: 'Показаны основные настройки. Драйвер может принимать и другие; проверяет их он сам.',
  baud: 'бод',
};

const terms: Record<string, [string, string]> = {
  'role.spectrum_analyzer': ['Spectrum analyzer', 'Анализатор спектра'],
  'role.receiver': ['Receiver', 'Приёмник'],
  'role.sensor': ['Sensor', 'Датчик'],
  'connection.internal': ['No external port', 'Без внешнего порта'],
  'connection.serial': ['Serial port', 'Последовательный порт'],
  'connection.network': ['Network', 'Сеть'],
  'validation.synthetic': ['Synthetic data', 'Синтетические данные'],
  'validation.not_run': ['Not verified on hardware', 'На оборудовании не проверен'],
  'validation.hardware': ['Verified on hardware', 'Проверен на оборудовании'],
  'channel.spectrum': ['Spectrum', 'Спектр'],
  'channel.receiver_observation': ['Receiver observation', 'Наблюдение приёмника'],
  'channel.scalar': ['Scalar value', 'Скалярное значение'],
  'capability.scalar': ['Scalar measurements', 'Скалярные измерения'],
  'capability.scan_plan': ['Scan plans', 'Планы сканирования'],
  'capability.tune': ['Tuning', 'Перестройка частоты'],
  'capability.instrument_control': ['Instrument control', 'Управление прибором'],
  'capability.fast_scan': ['Fast scan', 'Быстрый обзор'],
  'capability.survey': ['Wide survey', 'Широкий обзор'],
  'reason.serial_disabled': [
    'Serial access is disabled on this node',
    'Доступ к последовательным портам на этом узле выключен',
  ],
  'reason.live_serial_required': [
    'Requires live mode with serial access enabled',
    'Нужен рабочий режим с доступом к последовательным портам',
  ],
  'reason.live_mode_required': ['Requires live mode', 'Нужен рабочий режим'],
  'kind.integer': ['Integer', 'Целое число'],
  'kind.number': ['Number', 'Число'],
  'kind.boolean': ['Yes or no', 'Да или нет'],
  'kind.text': ['Text', 'Текст'],
  'kind.object': ['Structured settings', 'Набор параметров'],
  'kind.list': ['List', 'Список'],
};

/** Russian wording for the built-in drivers; other drivers keep their own text. */
const builtin: Record<string, string> = {
  'Scalar sensor simulator': 'Симулятор скалярного датчика',
  'Synthetic temperature, humidity and supply voltage':
    'Синтетические температура, влажность и напряжение питания',
  Temperature: 'Температура',
  'Relative humidity': 'Относительная влажность',
  'Supply voltage': 'Напряжение питания',
  'Samples per cycle': 'Отсчётов за цикл',
  'tinySA simulator': 'Симулятор tinySA',
  'AR-DV1 simulator': 'Симулятор AR-DV1',
  'Repeatable synthetic spectrum with configurable emitters.':
    'Воспроизводимый синтетический спектр с настраиваемыми источниками.',
  'Repeatable synthetic S-meter readings.': 'Воспроизводимые синтетические показания S-метра.',
  'Receive-only monitoring over USB serial. Ranges describe the default single window.':
    'Мониторинг только на приём через USB. Диапазоны указаны для одиночного окна по умолчанию.',
  'Receiver over USB serial. Levels stay in raw S-meter counts.':
    'Приёмник через USB. Уровни хранятся в исходных отсчётах S-метра.',
  'Spectrum analyzer over USB serial at 500000 baud.':
    'Анализатор спектра через USB на скорости 500000 бод.',
  Spectrum: 'Спектр',
  'S-meter': 'S-метр',
  'Random seed': 'Начальное значение генератора',
  'Baud rate': 'Скорость порта',
  'Polling period': 'Период опроса',
  'Consecutive error limit': 'Предел ошибок подряд',
  'Start frequency': 'Начальная частота',
  'Stop frequency': 'Конечная частота',
  Points: 'Число точек',
  'Noise floor': 'Уровень шума',
  'Noise deviation': 'Разброс шума',
  Emitters: 'Источники сигнала',
  'Scan plan': 'План сканирования',
  Frequency: 'Частота',
  Mode: 'Режим',
  Squelch: 'Шумоподавитель',
  'Receive profile': 'Профиль приёма',
  'Receiver profile': 'Профиль приёмника',
  'ZS407 survey': 'Обзор ZS407',
  'Fast scan': 'Быстрый обзор',
  'Survey step': 'Шаг обзора',
  Detector: 'Детектор',
  'Expected USB identity': 'Ожидаемый идентификатор USB',
  'Restore profile': 'Профиль восстановления',
};

export function driverText(locale: Locale) {
  return {
    text: (key: DriverText) => (locale === 'ru' ? ru : en)[key],
    term: (group: string, value: string) => {
      const key = `${group}.${value}`;
      return Object.hasOwn(terms, key) ? terms[key][locale === 'ru' ? 1 : 0] : value;
    },
    label: (value: string) =>
      locale === 'ru' && Object.hasOwn(builtin, value) ? builtin[value] : value,
  };
}
