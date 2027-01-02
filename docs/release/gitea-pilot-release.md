# Публикация закрытого пилота в Gitea Releases

Утилита `tools/release/gitea_pilot_release.py` публикует уже собранный и проверенный каталог `pilot-packages/<SHA>/<цель>` (с `pilot.json`, созданным `tools/release/pilot_packages.py`) в **приватный релиз Gitea** — без обращения к GitHub и без перезаписи существующих тегов.

## Ограничения и проверки (fail-closed)

- Принимается только HTTPS-адрес Gitea (адреса `github.com`, `http://`, встроенные учётные данные в URL и HTTP-редиректы отклоняются).
- Живой адрес закрытой Gitea в публичное дерево не записывается. Задания читают его из секрета `ORI_GITEA_SITE`, локальные команды — из `ORI_GITEA_SERVER` или `ORI_GITEA_SITE`. Без этой переменной публикация останавливается.
- Токен читается только из переменной окружения `ORI_GITEA_TOKEN` или приватного файла `--token-file` (на POSIX строго `chmod 600`), не из аргументов командной строки.
- Перед созданием релиза проверяется, что репозиторий в Gitea имеет `private=true`, коммит `<SHA>` присутствует в этом репозитории, а тег ещё не существует.
- Релиз сначала создаётся как **черновик (`draft=true`)**. Загружаются файлы пакета, `pilot.json`, опциональный JSON-протокол приёмки `--acceptance-receipt` и вычисленный `SHA256SUMS`.
- Каждый загруженный файл скачивается обратно с того же origin и сверяется по размеру и SHA-256. Перевод из `draft` в опубликованный prerelease выполняется только после 100% совпадения контрольных сумм; при любом несовпадении релиз остаётся черновиком.
- Для подписанного macOS-пилота флаг `--require-signing developer-id` отклоняет отсутствие `signing: "developer-id"` в `pilot.json` и любые `*-adhoc.dmg`; для Windows флаг `--require-signing authenticode` требует `signing: "authenticode"` и каноническое имя `OpenRadioInspector-0.4.0-windows-x64.exe`; для `pi` и `linux-amd64` флаг `--require-signing distribution` требует `signing: "debian-sha256"` (`channel: "distribution-pilot"`) и канонический дистрибутивный DEB `0.4.0`. Продвижение проверенного приватного релиза Gitea в публичную витрину `qlolp/openradioinspector-releases` описано в [public-distribution.md](public-distribution.md#публичная-витрина) (`tools/release/gitea_storefront.py`).

## Сохранённые сборки Pilot 2

Ведомость [pilot-2.json](pilot-2.json) фиксирует ревизию, номер запуска, тег, имена, размеры и SHA-256 по журналам Gitea. Используйте **Private pilot drafts** вручную из защищённой `main`. Выберите `platform` и укажите `source_sha` из ведомости. Код публикации берётся из текущей `main`, файлы из `ORI_CI_REPORTS/pilot-packages/<source_sha>/<platform>` на родной машине. Задание использует выделенный секрет `ORI_PILOT_RELEASE_TOKEN` или временный токен самого задания с правом записи в этот репозиторий. Не передавайте учётные данные параметрами запуска.

| Цель | Инженерная сборка | Приёмка на устройстве |
|---|---|---|
| macos | #753, ad-hoc | Открыта, повторить оба 30-минутных прогона и проверить Developer ID DMG |
| windows | #754, NSIS | Открыта, проверить Authenticode, COM и восстановление обзора |
| pi | #752, arm64 | Открыта, отдельно принять дистрибутивный DEB #756 |
| linux-amd64 | #757, amd64 | Открыта, отдельно принять DEB #758 на Debian 12 и 13 |
| android | #751, APK и AAB | Открыта, S22 Ultra и закрытый трек Play после подписи |
| ios | #755, XCArchive без подписи | Открыта, экспорт и TestFlight после подписи |

Задание проверяет сохранённый комплект и создаёт только черновик. При расхождении с ведомостью остановитесь. Если файлы утрачены, оформите новую сборку отдельным кандидатом. При обрыве сначала проверьте релиз и тег. Не заменяйте существующие файлы. Перед снятием флага черновика проверьте полный набор файлов, контрольные суммы, ревизию, тег и `prerelease=true`. После публикации повторите `verify-remote` и сверьте результаты с ведомостью. Стабильные версии проходят [отдельную приёмку](all-platforms.md).

## Команды

1. Локальный план и проверка каталога без сети:

```sh
python -m tools.release.gitea_pilot_release plan \
  --server "$ORI_GITEA_SERVER" \
  --repo evgeny/openradioinspector-migration-pilot \
  --tag v0.4.0-pilot.1 \
  --platform macos \
  --revision "$SOURCE_SHA" \
  --require-signing developer-id \
  "$PRIVATE_PACKAGE_DIR"
```

2. Публикация (по умолчанию `prerelease=true`; с `--draft` релиз остаётся черновиком):

```sh
python -m tools.release.gitea_pilot_release publish \
  --server "$ORI_GITEA_SERVER" \
  --repo evgeny/openradioinspector-migration-pilot \
  --tag v0.4.0-pilot.1 \
  --platform macos \
  --revision "$SOURCE_SHA" \
  --require-signing developer-id \
  --token-file ~/.config/ori/gitea-token \
  "$PRIVATE_PACKAGE_DIR"
```

3. Независимая проверка уже опубликованного релиза в Gitea:

```sh
python -m tools.release.gitea_pilot_release verify-remote \
  --server "$ORI_GITEA_SERVER" \
  --repo evgeny/openradioinspector-migration-pilot \
  --tag v0.4.0-pilot.1 \
  --platform macos \
  --revision "$SOURCE_SHA" \
  --require-signing developer-id \
  --token-file ~/.config/ori/gitea-token
```

## Статус проверки

- **Реализовано и проверено на синтетических тестах:** `tests/test_gitea_pilot_release.py` (локальный эфемерный HTTP-сервер Gitea API, проверка round-trip SHA-256, отказ при повреждённом скачивании, отказ на публичном репозитории, редиректах, дубликате тега, ad-hoc DMG при `--require-signing developer-id` и небезопасных правах файла токена).
- **Не проверено в этой сессии:** живая публикация боевого подписанного `Developer ID` DMG и аппаратная приёмка на MacBook Air.
