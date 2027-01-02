import type { Locale } from './i18n';
import type { KitIssue, KitIssueCode } from './sensor-kit';

const words = {
  title: ['Instrument combination builder', 'Конструктор комбинаций'],
  show: ['Open builder', 'Открыть конструктор'],
  hide: ['Hide builder', 'Скрыть конструктор'],
  intro: [
    'Combine any drivers from this core into one receive session. Devices open only when you start the streams.',
    'Соберите любые драйверы этого ядра в один сеанс приёма. Приборы открываются только при запуске потоков.',
  ],
  pick: ['Combination', 'Комбинация'],
  fresh: ['New combination', 'Новая комбинация'],
  name: ['Combination name', 'Название комбинации'],
  driver: ['Driver', 'Драйвер'],
  add: ['Add stream', 'Добавить поток'],
  count: ['Streams', 'Потоков'],
  none: [
    'Add the first stream from the driver list.',
    'Добавьте первый поток из списка драйверов.',
  ],
  instanceName: ['Stream name', 'Название потока'],
  serial: ['Serial port', 'Последовательный порт'],
  network: ['Network address', 'Сетевой адрес'],
  endpoint: ['Connection address', 'Адрес подключения'],
  duplicate: ['Duplicate', 'Дублировать'],
  remove: ['Remove', 'Удалить'],
  unset: ['Not set', 'Не задано'],
  yes: ['Yes', 'Да'],
  no: ['No', 'Нет'],
  advanced: ['More settings', 'Дополнительные настройки'],
  extra: ['Other settings (JSON object)', 'Прочие настройки (объект JSON)'],
  json: ['JSON', 'JSON'],
  unsupported: [
    'This setting type is not supported by the client.',
    'Клиент не поддерживает этот тип настройки.',
  ],
  noTargets: ['Add a suitable stream to link.', 'Добавьте подходящий поток для связи.'],
  linksNote: [
    'Links are saved with the session. The core does not act on them yet.',
    'Связи сохраняются вместе с сеансом. Ядро пока не выполняет по ним действий.',
  ],
  advisory: [
    'The driver will check this value at start.',
    'Драйвер проверит значение при запуске.',
  ],
  confirm: [
    'The receive path and antennas of the physical devices are connected and checked.',
    'Приёмный тракт и антенны физических приборов подключены и проверены.',
  ],
  launch: ['Create and start all', 'Создать и запустить всё'],
  save: ['Save without starting', 'Сохранить без запуска'],
  clear: ['Clear', 'Очистить'],
  fix: ['Fix the marked fields.', 'Исправьте отмеченные поля.'],
  working: ['Working…', 'Выполняется…'],
  startAll: ['Start all streams', 'Запустить все потоки'],
  startIdle: ['Start idle streams', 'Запустить незапущенные потоки'],
  stopAll: ['Stop all streams', 'Остановить все потоки'],
  finish: ['Finish session', 'Завершить сеанс'],
  copy: ['Copy to a new combination', 'Скопировать в новую комбинацию'],
  start: ['Start', 'Запустить'],
  stop: ['Stop', 'Остановить'],
  starting: ['Starting…', 'Запуск…'],
  running: ['Active streams', 'Активных потоков'],
  measurements: ['Measurements', 'Измерений'],
  last: ['Last measurement', 'Последнее измерение'],
  finished: [
    'This session is finished. Copy it to start the same combination again.',
    'Сеанс завершён. Чтобы снова запустить эту комбинацию, скопируйте её.',
  ],
  noSensors: ['This core cannot store sensor streams', 'Это ядро не умеет хранить потоки датчиков'],
  statusFailed: ['Stream status is unavailable', 'Состояние потоков недоступно'],
} satisfies Record<string, [string, string]>;

const issues: Record<KitIssueCode, [string, string]> = {
  nameRequired: ['Enter a combination name.', 'Введите название комбинации.'],
  empty: ['Add at least one stream.', 'Добавьте хотя бы один поток.'],
  tooMany: ['Too many streams. Limit:', 'Слишком много потоков. Предел:'],
  tooManyOfDriver: [
    'Too many streams of this driver. Limit:',
    'Слишком много потоков этого драйвера. Предел:',
  ],
  unknownDriver: ['This core has no such driver:', 'В этом ядре нет драйвера'],
  unavailable: ['The driver is unavailable on this node.', 'Драйвер недоступен на этом узле.'],
  instanceName: [
    'Enter a stream name of up to 200 bytes.',
    'Введите название потока длиной до 200 байт.',
  ],
  endpointRequired: ['Enter the connection address.', 'Укажите адрес подключения.'],
  endpointInvalid: ['Invalid connection address.', 'Недопустимый адрес подключения.'],
  endpointTwice: [
    'This address is already used by another stream.',
    'Этот адрес уже занят другим потоком.',
  ],
  required: ['Required.', 'Обязательное поле.'],
  integer: ['Enter a non-negative whole number.', 'Введите целое неотрицательное число.'],
  number: ['Enter a number.', 'Введите число.'],
  range: ['Outside the allowed range.', 'Вне допустимого диапазона.'],
  choice: ['Not one of the listed values.', 'Значения нет в списке.'],
  tooLong: ['The text is too long.', 'Слишком длинный текст.'],
  json: ['Invalid JSON.', 'Ошибка в JSON.'],
  object: ['Enter a JSON object.', 'Введите объект JSON.'],
  list: ['Enter a JSON array.', 'Введите массив JSON.'],
  unsupported: [
    'A required setting has an unsupported type.',
    'У обязательной настройки неподдерживаемый тип.',
  ],
  reserved: ['Set this key in its own field:', 'Этот ключ задаётся отдельно:'],
  link: ['Invalid link:', 'Недопустимая связь:'],
};

const states: Record<string, [string, string]> = {
  draft: ['Not started', 'Не запущен'],
  running: ['Running', 'Работает'],
  stopped: ['Finished', 'Завершён'],
  disconnected: ['Stopped', 'Остановлен'],
  connecting: ['Connecting', 'Подключение'],
  ready: ['Ready', 'Готов'],
  degraded: ['Unstable', 'Сбои'],
  error: ['Error', 'Ошибка'],
};

export type KitText = keyof typeof words;

export function kitText(locale: Locale) {
  const pick = (pair: [string, string]) => pair[locale === 'ru' ? 1 : 0];
  return {
    say: (key: KitText) => pick(words[key]),
    issue: ({ code, detail }: KitIssue) => pick(issues[code]) + (detail ? ' ' + detail : ''),
    state: (value: string) => (Object.hasOwn(states, value) ? pick(states[value]) : value),
  };
}
