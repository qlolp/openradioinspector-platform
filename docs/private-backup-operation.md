# Суточная копия и отправка после смены

Выполните [настройку источников, ключей и личного My Drive](private-drive-recovery.md) под той же системной учётной записью, которая будет запускать резервирование. Сохраните Python-окружение и приложение по постоянному пути. В заданиях используются абсолютные пути к интерпретатору, каталогу состояния и age. Планировщик передаёт полный путь к age через `ORI_PRIVATE_BACKUP_AGE`, в том числе при пустом `PATH` фоновой службы. Эту переменную можно задать и для ручного запуска. Для запуска из исходников запомнится также каталог этой рабочей копии. Закрытие окна интерфейса не отменяет задание операционной системы.

Задание просыпается каждые 15 минут. В рабочем процессе сравнивается время UTC. По умолчанию первый запуск после **02:00 UTC** создаёт полную зашифрованную копию за текущую дату. Повторные запуски передают очередь с учётом сохранённой паузы между попытками. При пропуске ночного интервала ближайший запуск в ту же дату сделает снимок. За дни выключенного узла исторические снимки не создаются. Время и идентификатор последней загрузки отражают успешно проверенный объект. Источники и архив остаются под управлением ядра.

## macOS и Raspberry Pi с systemd

Выполняйте команды как владелец узла. Подставьте абсолютные пути своего установленного окружения, состояния и age. Путь к Python виртуального окружения сохраняйте вместе с `bin/python`. На Apple Silicon Homebrew обычно устанавливает age в `/opt/homebrew/bin/age`, на Intel Mac в `/usr/local/bin/age`, в Linux пакет обычно предоставляет `/usr/bin/age`.

```sh
PYTHON=/absolute/path/to/venv/bin/python
STATE="$HOME/.local/state/openradioinspector/private-backup"
AGE=/absolute/path/to/age

"$PYTHON" -m radioinspector.private_backup --state "$STATE" status
"$PYTHON" -m radioinspector.private_backup_schedule render --state "$STATE" \
  --python "$PYTHON" --age "$AGE" --daily-at 02:00 --output-dir "$HOME/ori-job-preview"
"$PYTHON" -m radioinspector.private_backup_schedule install --state "$STATE" \
  --python "$PYTHON" --age "$AGE" --daily-at 02:00
```

Предпросмотр сохраняет только определения заданий. `install` вернёт поле `job` со стабильным именем для этого каталога состояния.

- На macOS устанавливается пользовательский LaunchAgent в `~/Library/LaunchAgents` для активного GUI-сеанса. Он запускает проверку при регистрации и после последующих входов пользователя. Скопируйте значение `job` в команду `launchctl print "gui/$(id -u)/ИМЯ_ЗАДАНИЯ"`. Чтобы проверить ближайший цикл сразу, выполните `launchctl kickstart "gui/$(id -u)/ИМЯ_ЗАДАНИЯ"`.
- На Pi устанавливаются пользовательские файлы `.service` и `.timer` в `$XDG_CONFIG_HOME/systemd/user` или `~/.config/systemd/user`. Проверьте `systemctl --user list-timers ИМЯ_ЗАДАНИЯ.timer` и `journalctl --user -u ИМЯ_ЗАДАНИЯ.service`. Для работы после выхода из SSH пользовательский manager должен оставаться активным. Проверка выполняется командой `loginctl show-user "$USER" -p Linger`. При необходимости администратор может включить его для выделенного владельца узла через `loginctl enable-linger ИМЯ_ПОЛЬЗОВАТЕЛЯ`.
- Регистрируйте задание только для одной рабочей машины и её локального состояния. Имя вычисляется по пути к состоянию. Повторная установка того же определения безопасна. Если этот путь или имя уже заняты чужой службой, установщик сообщает о конфликте. Для изменения времени собственного задания сначала удалите его командой ниже, затем установите заново.

## Windows Task Scheduler

Откройте PowerShell под владельцем источников и закрытого каталога резервирования. Задание использует текущий пользовательский SID, текущий интерактивный вход и обычные права. Вход сохраняется при блокировке рабочего стола. Запуск на выключенной машине или после выхода пользователя ожидает следующего доступного входа и подходящего интервала.

```powershell
$Python = 'C:\ORI\venv\Scripts\python.exe'
$State  = "$env:LOCALAPPDATA\OpenRadioInspector\private-backup"
$Age    = 'C:\Program Files\age\age.exe'

& $Python -m radioinspector.private_backup --state $State status
& $Python -m radioinspector.private_backup_schedule render --state $State --python $Python --age $Age --daily-at 02:00 --output-dir "$env:LOCALAPPDATA\OpenRadioInspector\job-preview"
& $Python -m radioinspector.private_backup_schedule install --state $State --python $Python --age $Age --daily-at 02:00
schtasks /Query /TN "ИМЯ_ЗАДАНИЯ" /V /FO LIST
```

XML задания сохраняется в `%LOCALAPPDATA%\OpenRadioInspector\BackupJobs`. Его действие содержит путь к интерпретатору и отдельную строку аргументов с экранированием Windows, а также рабочий каталог. Для ручной проверки работы зарегистрированного задания используйте `schtasks /Run /TN "ИМЯ_ЗАДАНИЯ"`. Установщик не запрашивает пароль пользователя.

## Проверка работы и снятие с расписания

```sh
"$PYTHON" -m radioinspector.private_backup --state "$STATE" status
"$PYTHON" -m radioinspector.private_backup --state "$STATE" receipts
"$PYTHON" -m radioinspector.private_backup --state "$STATE" run
"$PYTHON" -m radioinspector.private_backup_schedule remove --state "$STATE"
```

В PowerShell выполните соответствующие команды через `& $Python` и `$State`. Команда `run` создаёт отдельную копию после смены. Для проверки и передачи уже подготовленной очереди используйте `retry`. Команда `remove` сверяет имена и SHA-256 определений из локальной квитанции регистрации и снимает расписание этого состояния. Данные очереди, файлы Drive и созданные архивы остаются доступны владельцу. С инструкцией для чистой машины и скачиванием по ID можно ознакомиться в [разделе восстановления](private-drive-recovery.md#ручное-восстановление-на-чистом-компьютере).

Для программной проверки определений трёх платформ, UTC-расписания и защиты чужих задач запустите `python -m unittest tests.test_private_backup_schedule`. Настоящая регистрация требует доступной пользовательской службы соответствующей ОС.
