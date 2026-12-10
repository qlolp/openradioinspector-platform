# Первый закрытый пилот 0.4.0 и Field 0.1.0

Исходники и частные отчёты хранятся в Gitea `evgeny/openradioinspector-migration-pilot`. На принятом коммите защищённой `main` запустите **Private pilot packages** из этой ветки. Укажите полный SHA и одну из целей ниже. Нативный runner берёт текущую `main` по HTTPS и сверяет SHA до запуска сборки. Исполнитель использует установленный Rust из `rust-toolchain.toml`. Если компилятора нет, задание проверяет SHA-256 официального rustup 1.29.3 и загружает минимальный Rust во временный каталог. Для Android добавляется цель arm64. Изменения PATH действуют только в процессе сборки. Xcode, MSVC и Android SDK берутся с соответствующего исполнителя.

| Цель | Частный результат | Следующий этап |
|---|---|---|
| macos | Персональный ad-hoc DMG (`signing=engineering`) либо подписанный и нотарифицированный Developer ID DMG (`signing=developer-id`, Apple Silicon) | Реальная установка на MacBook Air и 8-часовая смена; для `developer-id` задайте переменные и секреты Apple (`MAC_CERTIFICATE_SHA1`, `MAC_TEAM_ID`, профиль `NOTARY_KEYCHAIN_PROFILE` либо `MAC_CERTIFICATE_P12_B64`/`MAC_CERTIFICATE_PASSWORD`/`NOTARY_PRIVATE_KEY_B64`/`NOTARY_KEY_ID`/`NOTARY_ISSUER`). |
| windows | NSIS, Windows x64, локальный узел и WebView2 (`signing=engineering` или подписанный RFC 3161 `signing=authenticode`) | Установка на Windows 11, затем сборка и приёмка окончательных файлов с Authenticode (`WINDOWS_SIGNING_PROVIDER`, `WINDOWS_CERTIFICATE_SHA1` / `WINDOWS_CERT_SUBJECT`, `WINDOWS_TIMESTAMP_URL`). |
| pi | DEB для Raspberry Pi 5 arm64 (`signing=engineering` или канонический `signing=distribution` 0.4.0) | Приёмка установленного окончательного пакета на Pi с SSD. |
| linux-amd64 | DEB для Debian x86-64 (`signing=engineering` или канонический `signing=distribution` 0.4.0) | Чистая установка окончательного DEB на Debian 12 и 13, аппаратная смена на Debian 13. |
| android | Инженерный APK и release AAB | Для внутреннего трека выбрать следующий свободный versionCode и подписать upload-ключом. Проверить на S22 Ultra. |
| ios | Архив устройства Field.xcarchive.zip без подписи | Подписать и экспортировать принятую сборку на машине издателя, доставить через TestFlight и проверить на физическом iPhone. |

Каждый набор находится на своём исполнителе в `ORI_CI_REPORTS/pilot-packages/<SHA>/<цель>`. Рядом с файлами сохранён `pilot.json` с размерами и SHA-256. После копирования повторите проверку:

```sh
python -m tools.release.pilot_packages verify macos "$SOURCE_SHA" "$PRIVATE_PACKAGE_DIR"
```

Репетиция восстановления поставки: скопируйте готовый каталог в отдельный временный каталог, проверьте его, повторите запуск на тех же байтах и убедитесь, что SHA-256 и набор файлов совпали. Повреждение или лишний файл должны приводить к отказу проверки. Пересборка с иными байтами требует отдельного кандидата и новой приёмки. Для Linux применяется совместимый с Debian 12 нативный инструментарий; на Windows нужны Node 26, Rust, MSVC и компоненты офлайн-установщика WebView2, на Android — JDK 17, SDK/NDK и Rust-цель проекта. На Mac и iPhone используется полный Xcode.

Для открытия внешней поставки нужны отдельное удостоверение издателя, принятые подписанные байты и утверждение владельца. Публичная витрина — `qlolp/openradioinspector-releases`. Первым публикуется принятый Mac, затем Windows и Pi, общая версия — `v0.4.0`. Для Debian используется `linux-amd64-v0.4.0`. Для Field используются внутренний/публичный треки Play и TestFlight/App Store. Частные базы, журналы и удостоверения остаются у владельца.

[Приёмка всех платформ](all-platforms.md) · [Физические смены](physical-shifts.md) · [Подпись и продвижение принятых файлов](public-distribution.md) · [Поставка Android](../field/distribution.md)
