# Нативный диспетчер научных анализов

`ori-core` выполняет перенесённые на Rust анализы внутри процесса. Маршруты
`/api/v1/sessions/{id}/*`, тела запросов, результаты и ошибки остаются теми же,
что у Python-обработчика `radioinspector.research_rpc`.

## Поведение

- Если метод зарегистрирован в `ori_monitoring::analysis`, отвечает нативное
  ядро, в том числе при настроенном `--analysis-python`.
- Незарегистрированные методы по-прежнему идут в Python-обработчик, а без него
  возвращают 503 `research_unavailable`.
- Флаг возможности в `/api/v1/capabilities` включён для каждого доступного
  метода. `research_http` и `advanced_analysis` уходят из списка
  неподдерживаемых, только когда доступны все методы.
- Нативные анализы работают и в Windows, где Python-обработчик недоступен.
- В режиме приёмки (`acceptance`) нативные анализы выключены, как и обработчик.
- Расчёт идёт в пуле блокирующих задач с тем же допуском и регистрацией QoS,
  что и обработчик. Срок ожидания — 30 с; допуск освобождается, когда расчёт
  фактически завершился. Действуют прежние пределы: 16 МиБ, 33 свипа,
  1000 кандидатов.

## Состояние

| Маршрут | Реализация | Вкладка Modern WebUI |
| --- | --- | --- |
| `sweep-intercept` | `ori_monitoring::analysis::observation` | «Границы перехвата» |
| `observation-conclusion` | `ori_monitoring::analysis::observation` | «Заключение по окну» |
| `field-strength-rms-v2` | [`ori_monitoring::analysis::web_analyses`](native-web-analyses.md) | панель RMS-поля |
| `rf-explorer-band-power` | [`ori_monitoring::analysis::web_analyses`](native-web-analyses.md) | панель исходного свипа RF Explorer |
| `sweep-tolerance-envelope` | [`ori_monitoring::analysis::web_analyses`](native-web-analyses.md) | панель исходного свипа RF Explorer |

Реализовано и проверено на синтетических данных. На оборудовании не проверялось.

Вкладки находятся в панели аналитики сеанса на экране «Исследование». Опорным
берётся выбранный свип, его идентификатор можно заменить. Вкладка скрыта, если
ядро сообщает `false` для её возможности. Экспорт сохраняет
`sweep-intercept.json` и `observation-conclusion.json` в форматах
`openradioinspector-sweep-intercept` и `openradioinspector-observation-conclusion`
версии 1. Клиент перекодирует JSON через числа JavaScript, поэтому `-0.0`
записывается как `0`, а целые больше 2^53 в `settings` могут потерять точность.

## Как добавить анализ

Каждая группа владеет своим модулем, общие файлы менять не нужно.

| Группа | Rust (`crates/ori-monitoring/src/analysis/`) | WebUI (`clients/web/src/analyses/`) |
| --- | --- | --- |
| field-strength-rms-v2, rf-explorer-band-power, sweep-tolerance-envelope | `web_analyses.rs` | `webAnalyses.ts` |
| sweep-comparison и усреднённые сравнения | `compare.rs` | `compare.ts` |
| sweep-threshold, sweep-three-thresholds, sweep-mask-analysis | `thresholds.rs` | `thresholds.ts` |
| sweep-context, sweep-occupancy, sweep-quality | `window.rs` | `window.ts` |
| frequency-counter, frequency-rounding, candidate-frequency-rounding | `frequency.rs` | `frequency.ts` |
| dvb-evaluation, measurement-map | `dvb_map.rs` | `dvbMap.ts` |

1. Запишите ответы Python-оракула генератором
   `crates/ori-monitoring/tests/generate_analysis_<группа>.py` на основе
   `analysis_support/oracle.py`. Файл `contracts/fixtures/native-analysis/<группа>.json`
   обязателен: по нему `crates/ori-core/tests/test_scientific_http.py` узнаёт,
   какие методы работают в Windows.
2. Добавьте `Analysis::new("<метод>", kernel)` в `ANALYSES` своего модуля.
   `Analysis::with_sources` задаёт собственный выбор исходных записей. Сначала
   проверяйте запрос, затем наличие сеанса. Общие помощники лежат в `common.rs`
   и `context.rs`.
3. Добавьте тест `crates/ori-monitoring/tests/analysis_<группа>.rs`, вызывающий
   `analysis_support::check_group`.
4. При необходимости добавьте вкладку в `tabs` своего модуля WebUI (файл можно
   переименовать в `.tsx`). Переводы хранятся в модуле через `translator`.
   Уже существующие панели включаются сами по флагу возможности.

Регистрация `compare_sweeps` включает и проверку именованных эталонов.
Автоопределение подключается через `DETECTOR` в
`crates/ori-core/src/analysis/native/detection.rs`, измерения tinySA — через
`kernel` в `crates/ori-core/src/analysis/native/tinysa.rs`. Без обработчика
измерения tinySA объявляются доступными, только когда перенесены все пять.
`measurement-results` обслуживает `domain_http.rs` вне диспетчера.

Тесты транспорта обработчика выставляют `CoreConfig::worker_only_analysis`.

## Проверка

```sh
python3 crates/ori-monitoring/tests/generate_analysis_observation.py --check
cargo test -p ori-monitoring --test analysis_observation
cargo test -p ori-core --test native_analysis
npm --prefix clients/web test -- tests/analysis-observation.test.tsx
```
