# Офлайн-руководство и восстановление подключения

## Открытие руководства

- На экране подключения WebUI и Windows доступна кнопка «Open offline operator guide». В браузере она открывает `/operator-guide/index.html#first-duty` на текущем узле в новой вкладке с `noopener,noreferrer`; в Windows — установленный `runtime/operator-guide/index.html`.
- В панели локальной службы macOS кнопка «Офлайн-руководство» открывает `Contents/Resources/operator-guide/index.html` с фрагментом `first-duty`.
- Rust-узел отдаёт руководство по `/operator-guide/` через общий asset-dispatch. Поддерживаются HTML, CSS, JS, JSON, PNG, SVG и TXT. Если корень не установлен, маршрут возвращает 503 без остановки ядра; отсутствующий файл или неподдерживаемый тип возвращает 404.

Для явного выбора другого корня установите `ORI_OPERATOR_GUIDE` на каталог, содержащий `index.html`. Без переменной проверяются пакетные пути `/usr/share/doc/openradioinspector-pi-rc/operator-guide`, `/usr/share/doc/openradioinspector-linux/operator-guide` и `/usr/share/doc/openradioinspector-pi/operator-guide`.

Маршрут принимает только обычные path components после percent-decoding. NUL, backslash, `.` и `..` отклоняются. Канонический каталог файла обязан оставаться внутри канонического корня руководства; symlink-переход за его пределы не разрешается. Ответы содержат `Cache-Control: no-store` и `X-Content-Type-Options: nosniff`.

## Подсказки по последовательному порту

`clients/web/src/device-errors.ts` различает права доступа, занятый порт, отсутствующий путь, обязательный явный порт и ошибки ввода-вывода. Linux `Input/output error (os error 5)` обрабатывается как ошибка связи, а не как Windows `Access is denied (os error 5)`. Слово `port` внутри `report`, `transport` и `unsupported` не включает подсказку.

Тесты `clients/web/tests/device-errors.test.ts` проверяют эти различия и общий USB checklist. Проверка CTA находится в `clients/web/tests/windows-node.test.tsx`. Проверка настольных пакетов, браузерного маршрута и аппаратного подключения выполняется отдельно; этот документ не является результатом такой проверки.
