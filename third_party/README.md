# Уведомления сторонних компонентов

Лицензия проекта находится в корневом файле LICENSE. Компоненты, перечисленные ниже, сохраняют собственные условия. [Общее уведомление](../NOTICE) · [Происхождение исходников и пакетов](../docs/release/provenance.md)

| Компонент | Происхождение и место уведомления |
|---|---|
| pySerial 3.5 | Текст BSD-3-Clause извлечён без изменения из архива исходников PyPI. SHA-256 архива равен `3c77e014170dfffbd816e6ffc205e9842efb10be9f58ec16d3e8675b4925cddb`. SHA-256 текста равен `f91cb9813de6a5b142b8f7f2dede630b5134160aedaeaf55f4d6a7e2593ca3f3`. [Оригинальный пакет](https://pypi.org/project/pyserial/3.5/) · [Текст уведомления](pyserial-3.5-LICENSE.txt) |
| Gradle Wrapper 8.13 | Скрипты запуска и JAR находятся в Android-проекте. В JAR сохранён `META-INF/LICENSE` с Apache License 2.0. SHA-256 JAR равен `81a82aaea5abcc8ff68b3dfcb58b3c3c429378efd98e7433460610fecd7ae45f`. Версия и SHA-256 загружаемого дистрибутива указаны отдельно. [Контрольные суммы Gradle](https://gradle.org/release-checksums/) · [Настройки Wrapper](../clients/android/gradle/wrapper/gradle-wrapper.properties) |
| Production WebUI | В поставку входят React, React DOM, Scheduler, Tauri API и генерируемый код из Vite и Rolldown. Реестр указывает версии, контрольные суммы npm и исходных текстов. Файл `WEBUI-NOTICES.txt` входит в каталог собранного клиента, в том числе в Python wheel. В работающем WebUI он доступен по пути `/modern/WEBUI-NOTICES.txt`. [Реестр](webui-notices.json) · [Зафиксированные npm-пакеты](../clients/web/package-lock.json) |
| Rust | Сборщик нативных пакетов копирует лицензии из исходников выбранных Cargo-компонентов и уведомления компилятора для стандартной библиотеки. Для опубликованного архива `asn1-rs-impl 0.2.0` тексты взяты из того же upstream workspace и сверяются по двум SHA-256. [Сборщик](../tools/release/native_notices.py) · [Ревизия upstream](https://github.com/rusticata/asn1-rs/tree/a20e5f7319c896737ad0f2557037817b91ad854f) |
| Android Field | Компоненты Maven и Cargo, добавочные лицензии JNI и USB-драйверов, Kotlin NOTICE и лицензия стандартной библиотеки Rust перечислены в реестре конкретного AAB/APK. SHA-256 закреплены в исходниках. [Реестр Android](../clients/android/notices/README.md) |

## Уведомления из исходных репозиториев

Для 14 Cargo-пакетов сборщик добавляет уведомления из зафиксированных исходных ревизий или текст соответствующей стандартной лицензии. Реестр указывает исходный архив каждой версии, его SHA-256, исходную ревизию и хеши вложенных текстов. Для `selectors` доступен полный исходный архив под MPL-2.0. Если поставщик изменяет покрытые MPL исходники, получателям нужен доступ к соответствующей версии. Для семейства `objc2` сохраняются пояснения upstream об условиях Apple SDK. Это относится в том числе к дополнительному аудиопрофилю macOS. [Реестр источников](cargo-notices.json) · [Условия MPL](https://www.mozilla.org/MPL/2.0/)

Крейт `webview2-com-sys 0.39.1` включает загрузчик Microsoft WebView2. Девять DLL и библиотек трёх архитектур сверены по SHA-256 с содержимым официального NuGet-пакета `Microsoft.Web.WebView2 1.0.3800.47`. При сборке сверяются эти файлы, а в установщик попадают Microsoft LICENSE и NOTICE для SDK. Конфигурация NSIS дополнительно включает автономный установщик WebView2 Runtime. Для конкретного EXE отдельно фиксируют SHA-256 вложенного установщика и применимые условия Microsoft. [Пакет SDK](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.3800.47) · [Распространение WebView2 Runtime](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution)

## Проверка WebUI

Выполните обычную сборку WebUI из корня checkout. Для автономной сборки нужны предварительно полученные npm-пакеты из lock-файла. Сборщик объединяет исходные уведомления, сохраняет байты каждого текста и проверяет итоговый SHA-256. Готовый каталог с проверенным `WEBUI-NOTICES.txt` можно упаковать на автономной машине без установленного дерева npm.

```sh
npm ci --prefix clients/web
npm --prefix clients/web run build
python tools/build_modern_web.py
python tools/build_modern_web.py --check
```

При изменении зависимостей или их лицензий пересмотрите фактические уведомления и их условия. Затем обновите версии и контрольные суммы в реестре вместе с lock-файлом.
