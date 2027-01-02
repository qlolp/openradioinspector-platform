# Нативное сравнение свипов и эталоны

`ori-core` сравнивает архивные свипы внутри процесса, без Python-обработчика.
Реализация находится в `crates/ori-monitoring/src/analysis/compare.rs` и
подключена через [нативный диспетчер](native-analysis.md).

| Маршрут `/api/v1/sessions/{id}/` | Флаг возможностей | Вкладка Modern WebUI |
| --- | --- | --- |
| `GET sweep-comparison` | `sweep_comparison` | «Сравнение свипов» |
| `POST sweep-average-comparison` | `averaged_sweep_reference` | «Усреднённый эталон» |
| `POST sweep-average-change-detection` | `averaged_sweep_change_detection` | «Поиск изменений» |
| `GET`, `POST sweep-references` | `named_sweep_references` | сохранение и выбор эталона в «Сравнении свипов» |

Методики описаны в [сравнении свипов](sweep-comparison.md),
[усреднённом эталоне](averaged-sweep-reference.md) и
[именованных эталонах](named-sweep-references.md). Каталог эталонов уже был в
`ori-session`; регистрация `compare_sweeps` дала ему нативную проверку
пригодности свипа. Расчёты только читают архив, запись происходит лишь при
явном сохранении эталона.

## Интерфейс

Вкладки (`clients/web/src/analyses/compare.tsx`) находятся в панели аналитики
сеанса на экране «Исследование». Сравниваемым по умолчанию берётся выбранный
свип. Список загружается страницами по 100 свипов потока. Для усреднения
предлагаются свипы с тем же диапазоном, числом точек и единицей; окончательно
совместимость проверяет ядро. Таблица и график показывают первые 200 областей.

Экспорт сохраняет `<маршрут>.json` в формате `openradioinspector-<маршрут>`
версии 1, как в [описании экспорта](sweep-average-export.md). Целые больше 2^53
сохраняются точно, но запись чисел нормализуется: `-90.0` становится `-90`.

## Совпадение с Python

Запросы, результаты, коды и тексты ошибок сверены с
`radioinspector.research_rpc`. Попарное сравнение совпадает побитово. Средняя
мощность и производные от неё разности зависят от `exp` и `log10` системной
библиотеки; тесты допускают относительное расхождение 1e-13 и 1e-11 дБ около
нуля. Предел ответа поиска изменений в 2 000 000 байт измеряется в той же
записи JSON, что и в Python.

## Состояние

Реализовано и проверено на синтетических данных. На оборудовании не проверялось.

```sh
python3 crates/ori-monitoring/tests/generate_analysis_compare.py --check
cargo test -p ori-monitoring --test analysis_compare
cargo test -p ori-core --test native_compare
npm --prefix clients/web test -- tests/analysis-compare.test.tsx
```
