# macOS local Swift package

Open `DvoynoyObzor.xcodeproj` to run and sign the macOS app. The project links
`DvoynoyObzorSession` from the local `DvoynoyObzorKit` package at `Package.swift`.

## Code ownership

- `DvoynoyObzor/DvoynoyObzorApp.swift`: the Xcode target's only Swift source;
  delegates to the package's `DvoynoyObzorApplication`.
- `DvoynoyObzor/`: package implementation, including the application scene,
  views, models, transport adapters, and startup self-check. The manifest excludes
  the launcher. Add implementation files here; SwiftPM discovers them automatically.
  Do not add them to the Xcode app target's Compile Sources phase.
- `Tests/`: regression tests for the same module that the app links.
- `SpektrKomandy/`: existing local protocol and contract client package, retained
  as a dependency. Its generated contract dependencies remain in `../contracts/`.

The existing source paths and `DvoynoyObzorSession` module name are retained for
release tooling, tests, and CI. Implementation types remain internal; only the
application type, its initializer, and scene body are public. Xcode still owns
app identity, signing, Info.plist generation, and app bundle packaging.

## Охрана спектра на Mac

[Мастер запуска ZS407, выбор диапазона и журнал](../docs/field/macos-guard.md).

Для инженерной сборки ZS407 на Mac добавьте в пакет `Contents/Helpers/ori-core`
с поддержкой `serial` и задайте строку `ORIDevelopmentArchiveNamespace` с префиксом
`ZS407`. При обновлении сохраните прежнее значение, чтобы открывался тот же
локальный архив. Мастер появляется при каждом запуске. В других профилях,
режиме автоматической приёмки и personal RC сохранён обычный запуск.

Мастер с профилями мест требует `features.tinysa_zs407_monitor`. В комплект нужно положить ядро из той же версии исходников. Старые посещения доступны из архива без повторного обучения. [Схема событий и фон при повторном визите](../docs/api-v1.md#эталоны-места-и-события-zs407).

## First duty on a reception node

From **Наблюдение**, choose **Первое дежурство…** or **Подготовить дежурство…**.
Connect to the receiving node and choose the primary instrument. An analyzer
can run alone or use a separate AR-DV1 for event checks. A primary AR-DV1
uses its own serial port for a cyclic FM plan. Enter its spacing in kHz. The default
10 kHz is stored as 10,000 Hz. A value of `0,01` or `0.01` sets a 10 Hz step.
The RF Explorer baseline requires a confirmed Normal sweep from its active board
and input.

Before the trial, the preview shows the selected port, frequency step and
number of analyzer windows or sequential AR-DV1 readings. A pass duration
appears when the selected profile has timing measurements. The archive panel
shows the receiving node’s database and free space. On a verified personal
Mac, it also shows the local directory confirmed by its supervisor. Expand **Расчёт по
измерениям** to see the measured bytes per day for each source, the WAL, backup
and restore reserves, and how many days fit. A shortfall is shown in bytes.
The 30-day estimate stays unknown until the node has measured every selected
source and reported its capacity. To
change the local Mac archive, stop the service in **Подключение**, choose
**Папка архива…**, then start the service again. For a remote node, select
the directory on that node. Confirm the antenna and location, start the
sample acquisition and review the archive record. The baseline page reports
compatible sweeps or per-point/per-window coverage and elapsed time. Confirm
the baseline, check the storage budget, configure or test a notification
channel, then start continuous, time-limited or weekly duty. The node retains
the schedule, restart choice and delivery results. **Снять с дежурства**
cancels an active or scheduled duty.

The receiver view shows successive measured passes in original S-meter
counts. Lower counts mean stronger reception. At 10 kHz spacing the
0.1–1300 MHz plan has 129,991 points and 100–400 MHz has 30,001. Check
the reported pass duration and sample age before choosing a wide plan.
Select a panorama mark, waterfall cell or event source to open its archived
RX reading. A single receiver keeps scanning after an event. An explicit
frequency hold pauses broad coverage until the receiver returns to the plan.
The separate one-pass instrument action still uses its 1,000-point limit.

## Three-source evidence

Select a receive-only crosscheck or coverage-split session in the workbench.
Open **Три источника** or press **⌘3** to see the archive evidence at an exact
UTC timestamp and integer frequency in Hz. A recorded session opens at its
last archived source time. Enter a UTC timestamp to review an earlier point.

Each instrument shows the core's coverage and quality, original unit and
source ID. Analyzer rows expose the baseline and detector input IDs. AR-DV1
retains its S-meter counts. **Открыть исходник** loads the archived sweep or
receiver observation for that exact session and stream. The result remains
an operator review cue. The workbench can use a Python replay node or a Rust
receiving node that advertises duty evidence.

If the receiving node defers analysis to protect acquisition, the current
view labels the analysis as deferred and shows each instrument's latest
committed measurement with its original unit and age.

## RF Explorer 3G Combo

With the bundled Rust development core, first open **Подключение → Локальное
ядро на этом Mac → Запустить локальное ядро**. Once connected, open
**Подключить приборы…** next to the core status.
Select **RF Explorer 3G Combo** to configure an automatic survey with 10 kHz between bins.

1. Choose **Автообзор 10 кГц**.
2. Keep **Весь активный вход** to scan the full range reported by the active SMA
   input. The **80–120 МГц** and **100–400 МГц** buttons fill both inclusive endpoints.
   Under **Свои границы**, enter Start / Stop or Center / Span in MHz. Changing
   input style preserves whole Hz. **Сохранить диапазон** keeps a named preset on
   this Mac. The on-screen plan uses the 112-point survey profile. The committed
   pass reports the actual window count and the instrument readback supplies the
   board, SMA input and module limits.
3. Enter the RF Explorer port on the computer running the core. For a local core,
   **Выбрать порт → Обновить список** refreshes the Mac's port list after plugging
   in the analyzer. Multiple USB serial names can refer to the same device.
4. Click **Начать автообзор 10 кГц**. **Порт открыт** confirms that the USB port
   opened. **Прибор ответил** confirms the instrument readback. While the first
   sweep is pending, the worker shows **Ожидаем первый свип**. **Идёт запись**
   requires a recent sweep committed by this worker. Its first and latest saved
   sweeps show the UTC end of acquisition, and the latest shows its age. An
   older core can omit the first timestamp. If reception fails, the status
   gives a recovery action. Expand **Причина ошибки** for the core diagnostic.
   The core repeats the survey until you click **Завершить приём**.

**Текущее окно** shows the individual source sweep, its detector and recorded RBW.
**Весь проход** shows the saved coverage, holes, UTC age, completed duration and
measured revisit interval when the core reports them. Each trace column retains
the source of its strongest measured value. Select **Программный Max Hold** to
overlay compatible passes. **Сбросить Hold** sets the cutoff for this client and
stream. The instrument detector remains visible beside the RBW.

Click a peak and **Открыть исходный свип** for its original point index, integer
Hz, dBm and UTC interval. **Предыдущее окно**, **Следующее окно** and
**Воспроизвести по UTC** navigate the committed originals in their recorded
timing. **Пауза показа** freezes the display while the core keeps acquiring.
**Маркеры** places up to four named frequencies on the graph. When the core
advertises frequency bookmarks, a set can be saved in the session and opened
on another client. Recalling a marker queries its exact frequency, including
when the display column has a stronger neighbouring peak. A paired reader can
follow a running survey, recall a saved set and open the marker's original sweep.
Saving sets and submitting scientific calculations
require operator access.

**Анализ свипа** and **Анализ исходника** run the analyses offered by the core.
For a tolerance envelope, select an archived reference, set independent upper
and lower deviations in dB, and inspect the classified target bins and gaps.
For band power, enter two measured frequencies of one original window. The
result shows the selected span, source indices, recorded RBW and estimated dBm.
The result identifies the uncalibrated ENBW and reports the available
uncertainty. These workflows have synthetic tests.

For repeated measurements in one window, choose **Окно прибора** to follow the
current instrument settings or **Задать окно** to enter the endpoints in MHz
with whole-kHz precision. Click **Подключить и начать приём**. Both modes use
500,000 baud and require `features.rf_explorer_3g_spectrum`. Automatic surveys
also require `features.rf_explorer_10khz_survey`.

**Наблюдение** shows the spectrum and waterfall in dBm. **Завершить приём**
stops this stream. Open **Архив** in the same session to find and reopen
its recorded sweeps. From a monitoring event, select the event and open its
original measurement to inspect the exact saved sweep or receiver observation.
If the working database no longer holds it, a node with an archive catalog
can read a verified, registered restore. Otherwise the event shows which
volume to connect, the UTC day and the segment SHA-256. Restore and register
that day on the node, then reopen the same source. If independent nodes used
the same measurement ID for different originals, the event lists the candidate
nodes and volumes for checking against its provenance. [Day archive and local recovery](../docs/archive-history.md)

Side-by-side development app bundles can set the Info.plist string
`ORIDevelopmentArchiveNamespace` for their bundled Rust core. For example,
`RFExplorerSurvey` selects `~/Library/Application Support/OpenRadioInspector/macOS-Development/Rust-RFExplorerSurvey`.
The default directory is `macOS-Development/Rust`. Use 1–64 ASCII letters,
digits, hyphens or underscores, starting with a letter or digit.

## Validation

Use Swift 6.4 or newer and macOS 14 or newer. The Python interpreter on `PATH`
must have the root project's dependencies installed (`python3 -m pip install ..`
from an activated virtual environment in `macos/`) for the production event fixture.

From `macos/`, run:

```sh
swift test --skip testPhysicalTinySAUltraSmokeIfConnected
swift test --package-path SpektrKomandy
```

The physical tinySA case also requires `ORI_RUN_PHYSICAL_TINYSA_TEST=1` before
it enumerates ports. Use the separate [hardware protocol](../docs/release/hardware-acceptance.md)
with the normal port owner stopped; an ordinary `swift test` must not claim USB.

Build the `DvoynoyObzor` scheme in Xcode to check the launcher-to-package boundary.
In environments that prohibit SwiftPM's nested sandbox, add `--disable-sandbox`
to the test commands. Some integration tests skip when their optional fixtures
are not configured. Hardware validation is separate; the package reorganization
does not establish device compatibility or measurement accuracy.

## Полевой выезд с Android

Дважды нажмите файл `.orifield` в Finder или выберите **Файл → Открыть полевой выезд…**.
Откроется отдельное окно только для чтения. Просмотр работает локально, без запуска службы,
подключения приборов и импорта в рабочую базу. При открытии приложение проверяет CRC,
SHA-256, количество записей, трек и ссылки. Во вкладках доступны исходные свипы,
наблюдения приёмника, точки GPS, заметки и разрывы. Кнопка в заметке ведёт к записанному
источнику. Для просмотра всех отсчётов и настроек раскройте **Исходная запись**.
Учебный файл прилагается к [описанию формата](../docs/field-archive.md).
