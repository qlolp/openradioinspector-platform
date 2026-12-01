# Phase 0: синхронизация с инженерным деревом

**Репозиторий поставки:** `qlolp/openradioinspector-app`  
**Инженерный источник:** `qlolp/openradioinspector`  
**Кандидат квалификации:** `5b8ea4d64a310c9ca334d747131518140531ac05` (ветка `fix/public-delivery-qualification`, PR #235 поверх `main` с #233)  
**Дата синхронизации:** 1 декабря 2026 (Europe/Moscow)

## Политика

- Публичные теги и Releases ведутся только в `openradioinspector-app`.
- Инженерные merge остаются в `openradioinspector`.
- В поставку не переносятся исследовательские материалы по коммерческому ПО, аудиты сравнения и служебные JSON истории.

## Что уже совпадало до этого PR

Сверка деревьев показала: на `main` поставки уже были содержимое ядра/дежурства/архива/WebUI, совпадающее с кандидатом `5b8ea4d6` (three-source duty, guard/archive forecasts, packaging install/rollback helpers, physical-shift tooling). Повторно эти пути не менялись.

## Что синхронизировано в этом PR

| Область | Содержание |
|---|---|
| `docs/release/status.md` | Квалификационные результаты #232/#233/#235 с явной рамкой publish-only репозитория |
| `docs/release/provenance.md` | Реестр незакрытых вопросов происхождения и команд проверки дерева/истории |
| `docs/release/three-source-duty.md`, `0.4.0.md`, `installation.md`, `hardware-acceptance.md` | Актуализация регламента приёмки и отката |
| Операторские и платформенные заметки | Точечные правки `operator-guide/captures.json`, Pi/Debian/macOS/RF Explorer/AR-DV1/platform-architecture |
| `contracts/fixtures/api-parity-inventory-v1.json` | **Не перенесено:** tip engineering ломает authority inventory на дереве поставки (stale source hashes) |

## Что намеренно сохранено из поставки (не перезаписано инженерией)

- Идентичность репозитория: `README.md`, `pyproject.toml` → `openradioinspector-app`
- Защита публикации: `tools/release/repository_settings.py`, `publish_release.py`, authorize-гейты в workflows, ветка `release/0.4.0`
- Field Pages: `field-pages.yml`, `tools/field/build_pages.py`, in-app privacy/support на Android/iOS
- Проверенные NOTICE/WebUI notice gates и связанные тесты
- Очищенные `original_table` / без коммерческих `MEAS_*` в каталоге методик
- Офлайн-руководство с подробным выбором диапазонов

## Что отложено

| Элемент | Почему |
|---|---|
| Исследовательские docs (`commercial-*`, `rt-comparison*`, audits, `tools/analysis`) | Шум и риск происхождения; не нужны для freeze |
| Полный rebase/merge истории git из engineering | Репозитории не имеют общей истории; поставка — snapshot + выборочный promote |
| Ослабление notice/authorize проверок из tip #235 | Регресс для publish-repo |
| Подпись, Environments, физические смены | Блокеры владельца (Phase 1–2) |
| Решение по 160 историческим объектам (#234) | Решение владельца |
| Зелёный CI на SHA поставки | Параллельная задача App CI green; см. отчёт PR |

## Проверка после merge

1. CI packaging (`desktop-packages`, `pi-rc`, `linux-amd64`) и modern-core/windows на этом SHA.
2. `python -m tools.release.check_public_tree --revision <SHA> --summary-only`
3. Не трогать signing secrets; freeze — после зелёных обязательных checks.
