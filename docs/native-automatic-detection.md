# Нативное автоматическое обнаружение

`ori-core` ищет участки спектра для политики `automatic-detection` внутри
процесса. Алгоритм `detect_regions` из `radioinspector/automatic_detection.py`
перенесён в `ori_automation::detect_regions`
(`crates/ori-automation/src/regions.rs`). Политика, курсор, дедупликация и
создание кандидатов уже работали в `ori-automation` и не менялись.

## Поведение

- Ядро вызывает детектор через `DETECTOR` в
  `crates/ori-core/src/analysis/native/detection.rs`, в том числе при
  настроенном `--analysis-python`. Обнаружение работает и в Windows.
- Действуют правила [нативного диспетчера](native-analysis.md): общий допуск
  научных расчётов, регистрация QoS, пул блокирующих задач и срок 30 с.
  Полномочия исходного запроса проверяются до и после расчёта.
- В режиме приёмки (`acceptance`) детектор выключен, и проход завершается
  ошибкой `research_unavailable`. `CoreConfig::worker_only_analysis` оставляет
  прежний путь через Python-обработчик.
- Маршруты `/api/v1/sessions/{id}/automatic-detection`, флаг
  `automatic_candidate_detection` и события прежние. Политика по умолчанию
  выключена, обрабатывает только новые свипы с исходными `dBm`, не ставит
  исследования в очередь и не управляет приборами.

## Алгоритм и проверки

Участок — непрерывная серия отсчётов не ниже порога. Центр — частота первого
максимума, полоса — расстояние между крайними точками, а при нулевой ширине
наименьший положительный шаг до соседа (не меньше 1 Гц). `score` равен
превышению пика над порогом. Участки идут по убыванию пика, при равенстве по
возрастанию частоты.

Проверки входа, их порядок и тексты ошибок совпадают с методом
`automatic_detection_regions` в `research_rpc`. Предел 16 МиБ применяется к
JSON свипа без конверта запроса. Порог и число участков приходят типизированными,
поэтому ошибки типа этих полей и ошибки конверта недостижимы.

## Проверка

Реализовано и проверено на синтетических данных. На оборудовании не проверялось.

`crates/ori-automation/tests/detection_regions.rs` побитно сверяет результат с
`tests/fixtures/automatic-detection-science-v1.json` и с записанными ответами
`contracts/fixtures/native-detection-regions-v1.json`. Второй файл лежит вне
`contracts/fixtures/native-analysis/`, потому что обнаружение не является
HTTP-методом анализа. `parity.rs` прогоняет нативный детектор через сценарии
политик, а `crates/ori-core/tests/native_detection.rs` сравнивает кандидатов,
созданных через HTTP, с эталоном Python.

```sh
python3 crates/ori-automation/tests/generate_detection_regions.py --check
cargo test --locked -p ori-automation
cargo test --locked -p ori-core --test native_detection
```
