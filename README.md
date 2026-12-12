# OpenRadioInspector · архив Gitea

Снимок [приватного проекта](https://gitea.example.invalid/git/evgeny/openradioinspector-migration-pilot) на 13 декабря 2026 года. [Основная ветка](https://github.com/qlolp/openradioinspector-platform/tree/main). Сохранены 87 карточек PR, 11 комментариев, исходные ссылки Git и описания 7 предварительных выпусков с контрольными суммами. Номера в исходных текстах относятся к Gitea. Ветка archive/gitea-pr-7 сохраняет единственный коммит вне исходных веток и тегов.

## Запросы на слияние

| Gitea | Состояние | GitHub | Заголовок |
|---:|---|---|---|
| [87](pr-87.json) | открыт | [№10](https://github.com/qlolp/openradioinspector-platform/pull/10) | Архив — совместимость резервных копий SQLite на границе секунды |
| [86](pr-86.json) | открыт | [№9](https://github.com/qlolp/openradioinspector-platform/pull/9) | WebUI — прерванный обзор и последняя панорама при отказе основного приёмника |
| [85](pr-85.json) | открыт | [№8](https://github.com/qlolp/openradioinspector-platform/pull/8) | Приёмка Windows и Debian — проверка актуального журнала ORIB v2 |
| [84](pr-84.json) | открыт | [№7](https://github.com/qlolp/openradioinspector-platform/pull/7) | tinySA Ultra+ ZS407 — приём в нативном ядре и проверка на MacBook Air |
| [83](pr-83.json) | открыт | [№6](https://github.com/qlolp/openradioinspector-platform/pull/6) | tinySA — воспроизведение неполного ответа scan и проверка тайм-аута |
| [82](pr-82.json) | открыт | [№5](https://github.com/qlolp/openradioinspector-platform/pull/5) | Сохранять состояние активных приёмников при задержке остановки |
| [81](pr-81.json) | открыт | [№4](https://github.com/qlolp/openradioinspector-platform/pull/4) | План приёмки Windows 11 x64 и Debian amd64 на одном стенде |
| [80](pr-80.json) | открыт | [№3](https://github.com/qlolp/openradioinspector-platform/pull/3) | Проверять архив до обращения к приборам при --resume |
| [79](pr-79.json) | открыт | [№2](https://github.com/qlolp/openradioinspector-platform/pull/2) | Windows — повторное открытие порта RF Explorer при возврате профиля |
| [78](pr-78.json) | открыт | [№1](https://github.com/qlolp/openradioinspector-platform/pull/1) | План испытаний после Pilot 2 и выпуска 0.4.0 и Field 0.1.0 |
| [77](pr-77.json) | влит | — | Private Pilot 2: проверка сохранённых пакетов и выгрузка в черновики Gitea |
| [76](pr-76.json) | влит | — | fix(packaging): find a JDK and provision the pinned Android SDK privately for the Android pilot package |
| [75](pr-75.json) | влит | — | ci(modern-rust): use an extracted libasound2-dev SDK when alsa.pc is missing |
| [74](pr-74.json) | влит | — | fix(packaging): drop the Cortex-A53 erratum linker flag that zig cc rejects in the host cc wrapper |
| [73](pr-73.json) | влит | — | fix(packaging): provide a zig cc for host build scripts on the arm64 runner |
| [72](pr-72.json) | влит | — | fix(packaging): build the Pi package with the glibc 2.36 baseline on the arm64 runner |
| [71](pr-71.json) | влит | — | fix(release): accept the Debian ~rc.1 version in engineering pilot package names |
| [70](pr-70.json) | влит | — | fix(packaging): build linux-amd64 against the Debian 12 glibc baseline on newer hosts |
| [69](pr-69.json) | влит | — | fix(windows-stand): ClearBuffer, peak restore, export 503 retry |
| [68](pr-68.json) | влит | — | fix(packaging): report which ELF ABI check failed |
| [67](pr-67.json) | влит | — | docs(observation): исправить устаревший статус карточки кандидата и уточнить границы относительно обзора TSCM |
| [66](pr-66.json) | влит | — | test(monitoring): period-conclusion and session-journal golden parity fixtures |
| [65](pr-65.json) | влит | — | Add read-only archive-baseline API v1, pure-Rust port, and lossless client export |
| [64](pr-64.json) | влит | — | fix(release): bound archive screening and stop oversized Gitea downloads early |
| [63](pr-63.json) | влит | — | test(monitoring): observation-limits parity fixture, keep threshold -0.0 bits exactly |
| [62](pr-62.json) | влит | — | Add read-only candidate-dossier API v1, pure-Rust port, and lossless client export |
| [61](pr-61.json) | влит | — | fix(release): upgrade same-host reverse-proxied Gitea asset URLs to HTTPS |
| [60](pr-60.json) | влит | — | feat(release): add Gitea -> GitHub Storefront bridge, Authenticode/distribution freeze, and storefront setup CLI |
| [59](pr-59.json) | влит | — | feat: add period-conclusion API v1, Rust core, 3-client export, and doc sync |
| [58](pr-58.json) | влит | — | Журнал сеанса по архиву: маршрут POST /api/v1/sessions/{id}/session-journal, Rust-порт и выгрузка без потерь в трёх клиентах |
| [57](pr-57.json) | влит | — | Ревизия intercept: чистка no-op в валидации длительностей и инвариант slack |
| [56](pr-56.json) | влит | — | Заключение по окну наблюдения: POST /api/v1/sessions/{id}/observation-conclusion, Rust-порт и выгрузка в 3 клиентах |
| [55](pr-55.json) | влит | — | Обновление документации, дорожных карт и устранение битых внутренних ссылок (229 страниц, 0 broken) |
| [54](pr-54.json) | влит | — | Полностековый срез POST /api/v1/sessions/{id}/sweep-intercept, Rust-порт ori_monitoring::intercept и экспорт в WebUI/Windows/macOS |
| [53](pr-53.json) | влит | — | Укрепление fail-closed инвариантов и побитово идентичное ускорение (1.5x–5.4x) архивных отчётов границ наблюдения |
| [52](pr-52.json) | влит | — | Добавить маску по таблице за период по архиву сеанса |
| [51](pr-51.json) | влит | — | Добавить относительный порог за период по архиву сеанса |
| [50](pr-50.json) | влит | — | Поправить ограничение о вероятности обнаружения в расчётах по уровням |
| [49](pr-49.json) | влит | — | Добавить отличия от эталона за период по архиву сеанса |
| [48](pr-48.json) | влит | — | Добавить карточку кандидата по архиву сеанса |
| [47](pr-47.json) | влит | — | Добавить журнал сеанса и непрерывность записи по архиву |
| [46](pr-46.json) | влит | — | Добавить заключение за период по архиву сеанса |
| [45](pr-45.json) | влит | — | Добавить fail-fast ALSA preflight в Modern Rust checks |
| [44](pr-44.json) | влит | — | feat(macos): complete Phase 4 AF clip playback, /capabilities decode readiness, and isolated 2.4/5 GHz Wi-Fi inventory |
| [43](pr-43.json) | влит | — | fix(tests,docs): stabilize Aqua Tk viewport scrollregion check and update Phase 4 / CI docs |
| [42](pr-42.json) | влит | — | feat(web): add Phase 4 AF fragment preview, capability-gated decode status, and isolated 2.4/5 GHz Wi-Fi inventory |
| [41](pr-41.json) | влит | — | feat(macos): align SpektrKomandy worker counts and DvoynoyObzor Signal ID / Site RF Control |
| [40](pr-40.json) | влит | — | feat(guard,web): complete Phase 2/3 recognition hypotheses, baseline comparison, and site shift journal |
| [39](pr-39.json) | влит | — | feat(web): integrate /api/v1/workers/counts fallback on HTTP 413 summary overflow |
| [38](pr-38.json) | влит | — | perf(macos): eliminate native spectrum cancellation snowball and 10 Hz / 60 Hz hot-path stalls |
| [37](pr-37.json) | влит | — | fix(shift,pilot): очистка метаданных свипа в shift_conclusion, fail-closed --threshold и ускорение pilot_metrics/shift_conclusion |
| [36](pr-36.json) | влит | — | fix(python,ci): O(1) worker_counts, оптимизация SQLite-запросов и исправление modern-rust / pilot_release / gitea_native |
| [35](pr-35.json) | влит | — | perf(rust): ускорение горячих путей ori-monitoring, ori-contracts, ori-archive и ori-core |
| [34](pr-34.json) | влит | — | Добавить заключение за смену и статус дорожной карты границ наблюдения (4/4) |
| [33](pr-33.json) | влит | — | Добавить экспорт событий по порогу и сравнение двух прогонов пилота (3/4) |
| [32](pr-32.json) | влит | — | Добавить метрики пилота по контрольным передачам и репетицию на симуляторе (2/4) |
| [31](pr-31.json) | влит | — | Добавить границы перехвата и заключение по окну наблюдения (1/4) |
| [30](pr-30.json) | влит | — | Добавить dispatch Rust-проверки workspace и планы ускорения CI |
| [29](pr-29.json) | влит | — | Добавить ограниченный агрегат GET /api/v1/workers/counts за пределами 413 |
| [28](pr-28.json) | влит | — | Добавить lane-зависимый параллелизм и постоянные кэши сборки пилота |
| [27](pr-27.json) | влит | — | Ускорить нативный пилот: docs-only путь, отмена устаревших прогонов, ночной прогон и тайминги шагов |
| [26](pr-26.json) | влит | — | Согласовать режимы подписи пилотных пакетов между сборкой и публикацией |
| [25](pr-25.json) | влит | — | Добавить fail-closed публикацию и проверку закрытых пилотов в Gitea Releases |
| [24](pr-24.json) | влит | — | Отделить стартовые и reap-бюджеты Windows от коротких проверок тайм-аутов |
| [23](pr-23.json) | влит | — | Исправить сброс состояния PeakCheck при смене сеанса и публикацию original при admit |
| [22](pr-22.json) | влит | — | Добавить режим подписи и нотарификации Developer ID для macOS в private pilot packages |
| [21](pr-21.json) | влит | — | Добавить межклиентский сценарий смены контекста и проверки курсора в client_interop |
| [20](pr-20.json) | влит | — | Сделать отказ общей сводки GET /api/v1/workers при >1000 сеансов отличимым от перегрузки очереди |
| [19](pr-19.json) | влит | — | Исправить параметр запроса GET /api/v1/sessions/{id}/sweep-references в OpenAPI и контрактах |
| [18](pr-18.json) | влит | — | Проверка пика тремя приёмниками и возврат аппаратного профиля RF Explorer |
| [17](pr-17.json) | влит | — | Совместный приём трёх приборов на сетке 10 кГц |
| [16](pr-16.json) | влит | — | Дать эталонному Windows Python время запустить --help и --version |
| [15](pr-15.json) | влит | — | Исправить подготовку Node для Debian и тайм-аут проверки кода возврата Windows |
| [14](pr-14.json) | влит | — | Собирать закрытые пакеты с закреплённым Rust во временном каталоге |
| [13](pr-13.json) | влит | — | Сборка и проверка первого закрытого пилота на шести платформах |
| [12](pr-12.json) | влит | — | Сравнение двух визитов в помещение с исходными измерениями |
| [11](pr-11.json) | влит | — | Перенести актуальную разработку GitHub в основной Gitea |
| [10](pr-10.json) | закрыт | — | WIP: docs/operator-guide-inventory |
| [9](pr-9.json) | закрыт | — | WIP: release/binary-storefront |
| [8](pr-8.json) | закрыт | — | WIP: Синтетическая проверка архива на Pi 5 |
| [7](pr-7.json) | влит | — | Проверка обязательного статуса Gitea |
| [6](pr-6.json) | закрыт | — | WIP: Проверки Gitea и переносимые страницы Field |
| [5](pr-5.json) | закрыт | — | WIP: Компактный архив, прогноз места на 30 суток и пилот CI |
| [4](pr-4.json) | закрыт | — | WIP: Document the three-device Mac bench results and RF Explorer recheck |
| [3](pr-3.json) | закрыт | — | WIP: Освобождать каталоги истории при остановке исследовательской службы |
| [2](pr-2.json) | закрыт | — | WIP: Восстановить приём RF Explorer после сбора эталона Normal |
| [1](pr-1.json) | закрыт | — | WIP: Исправить подготовку CI и учёт потерь при проверке клиентов |

## Инженерные релизы

- [v0.4.0-pilot.2-linux-amd64](v0.4.0-pilot.2-linux-amd64.json) · [Файлы](https://github.com/qlolp/openradioinspector-platform/releases/tag/v0.4.0-pilot.2-linux-amd64)
- [v0.1.0-pilot.2-android](v0.1.0-pilot.2-android.json) · [Файлы](https://github.com/qlolp/openradioinspector-platform/releases/tag/v0.1.0-pilot.2-android)
- [v0.1.0-pilot.2-ios](v0.1.0-pilot.2-ios.json) · [Файлы](https://github.com/qlolp/openradioinspector-platform/releases/tag/v0.1.0-pilot.2-ios)
- [v0.4.0-pilot.2-macos](v0.4.0-pilot.2-macos.json) · [Файлы](https://github.com/qlolp/openradioinspector-platform/releases/tag/v0.4.0-pilot.2-macos)
- [v0.4.0-pilot.2-pi](v0.4.0-pilot.2-pi.json) · [Файлы](https://github.com/qlolp/openradioinspector-platform/releases/tag/v0.4.0-pilot.2-pi)
- [v0.4.0-pilot.2-windows](v0.4.0-pilot.2-windows.json) · [Файлы](https://github.com/qlolp/openradioinspector-platform/releases/tag/v0.4.0-pilot.2-windows)
- [v0.4.0-pilot.1-macos](v0.4.0-pilot.1-macos.json) · [Файлы](https://github.com/qlolp/openradioinspector-platform/releases/tag/v0.4.0-pilot.1-macos)
