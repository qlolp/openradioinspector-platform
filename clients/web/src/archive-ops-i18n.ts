import { getLocale, useLocale, type Locale } from './i18n';

const CATALOG: Record<string, { ru: string; en: string }> = {
  baseline_title: {
    ru: 'Отличия от эталона за период',
    en: 'Period baseline difference',
  },
  baseline_eyebrow: {
    ru: 'АРХИВ · МЕДИАНА ЭТАЛОНА',
    en: 'ARCHIVE · MEDIAN BASELINE',
  },
  baseline_intro: {
    ru: 'Сравнивает период наблюдения с медианой каждой частоты сетки в предшествующем эталонном периоде той же записи. Не опознаёт источник.',
    en: 'Compares an observation period against the per-frequency median of a preceding baseline period in the same archive. Does not identify transmitters.',
  },
  session_label: {
    ru: 'Сеанс архива',
    en: 'Archive session',
  },
  choose_session: {
    ru: 'Выберите сеанс',
    en: 'Choose a session',
  },
  stream_label: {
    ru: 'Поток измерений',
    en: 'Measurement stream',
  },
  auto_baseline_stream: {
    ru: 'Авто (единственный поток эталона)',
    en: 'Auto (single baseline stream)',
  },
  all_session_streams: {
    ru: 'Все потоки сеанса',
    en: 'All session streams',
  },
  increase_db_label: {
    ru: 'Мин. прирост над эталоном (dB)',
    en: 'Min. rise above baseline (dB)',
  },
  baseline_from_label: {
    ru: 'Начало эталона (UTC, необяз.)',
    en: 'Baseline start (UTC, optional)',
  },
  baseline_until_label: {
    ru: 'Конец эталона (UTC)',
    en: 'Baseline end (UTC)',
  },
  obs_from_label: {
    ru: 'Начало наблюдения (UTC, необяз.)',
    en: 'Observation start (UTC, optional)',
  },
  obs_until_label: {
    ru: 'Конец наблюдения (UTC, необяз.)',
    en: 'Observation end (UTC, optional)',
  },
  use_selected_sweep_cutoff: {
    ru: 'Граница эталона = выбранный свип',
    en: 'Set baseline end from selected sweep',
  },
  compute_difference: {
    ru: 'Рассчитать отличия',
    en: 'Compute difference',
  },
  computing: {
    ru: 'Расчёт…',
    en: 'Computing…',
  },
  export_lossless_json: {
    ru: 'Экспорт JSON без потерь',
    en: 'Export lossless JSON',
  },
  err_choose_session: {
    ru: 'Выберите сеанс архива для расчёта.',
    en: 'Choose an archive session to analyze.',
  },
  err_increase_bounds: {
    ru: 'Прирост должен быть конечным числом от 0 до 120 dB.',
    en: 'Minimum rise must be a finite number between 0 and 120 dB.',
  },
  err_period_cutoff_required: {
    ru: 'Задайте конец эталона (baseline_until) или начало наблюдения (from) в UTC.',
    en: 'Specify at least baseline end (baseline_until) or observation start (from) in UTC.',
  },
  err_invalid_utc: {
    ru: 'Некорректная метка времени UTC: {field}',
    en: 'Invalid UTC timestamp: {field}',
  },
  err_artifact_too_large: {
    ru: 'JSON превышает 2 100 000 байт; сузьте периоды эталона и наблюдения.',
    en: 'JSON exceeds 2,100,000 bytes; narrow the baseline or observation period.',
  },
  baseline_sweeps_dt: {
    ru: 'Свипы эталона / наблюдения',
    en: 'Baseline / observation sweeps',
  },
  exceeding_samples_dt: {
    ru: 'Отсчётов ≥ эталон + прирост',
    en: 'Samples ≥ baseline + rise',
  },
  compared_runs_dt: {
    ru: 'Участки сетки (сравнено / без эталона)',
    en: 'Grid runs (compared / no baseline)',
  },
  between_periods_dt: {
    ru: 'Промежуток между эталоном и наблюдением',
    en: 'Gap between baseline and observation',
  },
  peak_rise_dt: {
    ru: 'Наибольший прирост за период',
    en: 'Greatest rise in period',
  },
  no_exceedances: {
    ru: 'Отличий не зарегистрировано',
    en: 'No exceedances registered',
  },
  open_dossier: {
    ru: 'Досье',
    en: 'Dossier',
  },
  open_sweep: {
    ru: 'Свип',
    en: 'Sweep',
  },
  differing_frequencies: {
    ru: 'Частоты с отличиями от эталона',
    en: 'Frequencies differing from baseline',
  },
  not_established_summary: {
    ru: 'Границы метода и что данные не доказывают ({count})',
    en: 'Method boundaries & what is not established ({count})',
  },
  sha_baseline_label: {
    ru: 'SHA-256 эталона',
    en: 'Baseline SHA-256',
  },
  sha_observation_label: {
    ru: 'SHA-256 наблюдения',
    en: 'Observation SHA-256',
  },
  export_card_title: {
    ru: 'Выгрузка исходников сеанса',
    en: 'Raw session archive export',
  },
  export_card_eyebrow: {
    ru: 'SNAPSHOT · БЕЗ ПОТЕРЬ ЕДИНИЦ',
    en: 'SNAPSHOT · LOSSLESS UNITS',
  },
  export_card_intro: {
    ru: 'Сохраняет неизменённый снимок свипов и наблюдений приёмника в целых Гц и исходных единицах прибора (dBm / s_meter_count).',
    en: 'Exports an immutable snapshot of sweeps and receiver observations in integer Hz and raw instrument units (dBm / s_meter_count).',
  },
  download_json_snapshot: {
    ru: 'Скачать снимок JSON',
    en: 'Download JSON snapshot',
  },
  downloading_snapshot: {
    ru: 'Выгрузка…',
    en: 'Exporting…',
  },
  download_ndjson_stream: {
    ru: 'Скачать потоковый NDJSON',
    en: 'Download streaming NDJSON',
  },
  export_receipt: {
    ru: 'Снимок выгружен: свипов — {sweeps}, наблюдений — {observations} ({size}).',
    en: 'Snapshot exported: {sweeps} sweeps, {observations} observations ({size}).',
  },
  err_invalid_archive_snapshot: {
    ru: 'Сервер вернул некорректный формат снимка архива.',
    en: 'Core returned an invalid archive snapshot format.',
  },
  tasks_tab: {
    ru: 'Планировщик заданий',
    en: 'Task scheduler',
  },
  tasks_title: {
    ru: 'Планировщик и книга заданий',
    en: 'Task scheduler & TaskBook',
  },
  tasks_eyebrow: {
    ru: 'CONTROLTASK · UTC',
    en: 'CONTROLTASK · UTC',
  },
  scheduler_enabled: {
    ru: 'Планировщик включён',
    en: 'Scheduler enabled',
  },
  scheduler_disabled: {
    ru: 'Планировщик выключен',
    en: 'Scheduler disabled',
  },
  enable_scheduler: {
    ru: 'Включить планировщик',
    en: 'Enable scheduler',
  },
  disable_scheduler: {
    ru: 'Выключить планировщик',
    en: 'Disable scheduler',
  },
  refresh_tasks: {
    ru: 'Обновить',
    en: 'Refresh',
  },
  execution_bound: {
    ru: 'Исполнитель привязан',
    en: 'Executor attached',
  },
  execution_software_only: {
    ru: 'Программная книга (без привязки к прибору)',
    en: 'Software TaskBook only (no instrument executor attached)',
  },
  opt_in_notice: {
    ru: 'После перезапуска узла планировщик остаётся выключенным до явного включения оператором.',
    en: 'After a core restart the scheduler remains disabled until explicitly enabled by the operator.',
  },
  tasks_counts_summary: {
    ru: 'Всего в книге: {total} · выполнено: {completed}',
    en: 'Total in book: {total} · completed: {completed}',
  },
  new_task_heading: {
    ru: 'Новое плановое задание',
    en: 'New scheduled ControlTask',
  },
  task_name_label: {
    ru: 'Имя задания',
    en: 'Task name',
  },
  task_source_kind_label: {
    ru: 'Тип входного файла',
    en: 'Input file kind',
  },
  task_source_scan: {
    ru: 'Файл задания сканирования (task_file)',
    en: 'Scan task file (task_file)',
  },
  task_source_panorama: {
    ru: 'Файл панорамы (panorama_file)',
    en: 'Panorama file (panorama_file)',
  },
  task_file_path_label: {
    ru: 'Путь к файлу на узле',
    en: 'File path on node',
  },
  task_start_utc_label: {
    ru: 'Начало выполнения (UTC)',
    en: 'Scheduled start (UTC)',
  },
  task_duration_label: {
    ru: 'Длительность (с)',
    en: 'Duration (s)',
  },
  task_equipment_label: {
    ru: 'Аппаратура (необяз.)',
    en: 'Equipment (optional)',
  },
  task_operator_label: {
    ru: 'Оператор (необяз.)',
    en: 'Operator (optional)',
  },
  task_place_label: {
    ru: 'Пункт контроля (необяз.)',
    en: 'Site / place (optional)',
  },
  create_task_btn: {
    ru: 'Добавить в книгу заданий',
    en: 'Add to TaskBook',
  },
  creating_task: {
    ru: 'Сохранение…',
    en: 'Saving…',
  },
  task_created_notice: {
    ru: 'Задание «{name}» добавлено ({status}, старт {start}).',
    en: 'Task "{name}" added ({status}, start {start}).',
  },
  task_cancelled_notice: {
    ru: 'Задание «{name}» снято с очереди ({status}).',
    en: 'Task "{name}" removed from queue ({status}).',
  },
  cancel_task_btn: {
    ru: 'Отменить',
    en: 'Cancel',
  },
  cancelling_task: {
    ru: 'Отмена…',
    en: 'Cancelling…',
  },
  no_tasks_yet: {
    ru: 'Книга заданий пуста.',
    en: 'TaskBook is empty.',
  },
  tasks_unavailable: {
    ru: 'Планировщик заданий не объявлен в возможностях выбранного узла.',
    en: 'Task scheduler is not advertised by the selected core node.',
  },
  err_task_validation: {
    ru: 'Укажите имя задания, путь к файлу, корректное время UTC и положительную длительность.',
    en: 'Provide a task name, file path, valid UTC start time, and positive duration.',
  },
};

export function opsText(
  key: keyof typeof CATALOG,
  values: Record<string, string | number> = {},
  locale: Locale = getLocale(),
): string {
  const entry = CATALOG[key];
  const template = entry ? entry[locale] : String(key);
  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (token, name: string) =>
    Object.hasOwn(values, name) ? String(values[name]) : token,
  );
}

export function useOpsText() {
  const locale = useLocale();
  return (key: keyof typeof CATALOG, values?: Record<string, string | number>) =>
    opsText(key, values, locale);
}
