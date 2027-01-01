# Нативные анализы панелей WebUI

`ori-core` выполняет три анализа внутри процесса, поэтому их панели в Modern
WebUI работают в релизах без Python-обработчика, в том числе в Windows.
Реализация находится в `crates/ori-monitoring/src/analysis/web_analyses.rs` и
подключена через [нативный диспетчер](native-analysis.md).

| Маршрут `/api/v1/sessions/{id}/` | Панель Modern WebUI | Методика |
| --- | --- | --- |
| `field-strength-rms-v2` | RMS-эквивалентное поле на экране «Исследование» | [field-strength-rms-v2](field-strength-rms-v2.md) |
| `rf-explorer-band-power` | мощность в полосе в окне исходного свипа RF Explorer | [мощность в полосе](spectral-mask-analysis.md) |
| `sweep-tolerance-envelope` | допуск относительно эталона там же | [допуск](spectral-mask-analysis.md) |

Панели включаются по флагам `/api/v1/capabilities`. Расчёты только читают
архив. Калибровка поля не выводится из названия прибора, а отсчёты S-метра
отклоняются с 409 `field_strength_unavailable`.

## Совпадение с Python

Запросы, результаты, SHA-256 калибровочного профиля, коды и тексты ошибок
сверены с `radioinspector.research_rpc`. Отличия:

- `value` и `value_dbuv_per_m` зависят от `pow` и `log10` системной библиотеки,
  а мощность в полосе в Python считает NumPy. Последние биты могут различаться;
  тесты допускают относительное расхождение 1e-13 и 1e-12 дБ около нуля.
- Порядок ключей интерполированных `coefficients` фиксирован. В Python он
  зависит от хеширования строк. По той же причине при нескольких неверных
  коэффициентах одной точки может быть названо другое поле.
- `valid_from` и `valid_until` принимаются в календарной записи ISO 8601 с
  часовым поясом. Недельные даты и дробные смещения пояса, которые понимает
  Python 3.11+, отклоняются с 400.
- Разность двух целых коэффициентов больше 2^53 считается в `f64`.

## Состояние

Реализовано и проверено на синтетических данных. На оборудовании не проверялось.

```sh
python3 crates/ori-monitoring/tests/generate_analysis_web_analyses.py --check
cargo test -p ori-monitoring --test analysis_web_analyses
cargo test -p ori-core --test native_web_analyses
```
