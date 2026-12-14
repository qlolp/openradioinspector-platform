package org.openradioinspector.field

import android.Manifest
import android.content.ActivityNotFoundException
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import java.time.Duration
import java.time.Instant
import kotlinx.coroutines.delay

class MainActivity : ComponentActivity() {
    private var service by mutableStateOf<FieldService?>(null)
    private var bound = false
    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            service = (binder as FieldService.LocalBinder).service
        }
        override fun onServiceDisconnected(name: ComponentName) { service = null }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent { OperatorConsole(service) }
    }
    override fun onStart() {
        super.onStart()
        bound = bindService(Intent(this, FieldService::class.java), connection, Context.BIND_AUTO_CREATE)
    }
    override fun onStop() {
        if (bound) unbindService(connection)
        bound = false
        service = null
        super.onStop()
    }
}

internal fun exportDocument() =
    ActivityResultContracts.CreateDocument("application/vnd.openradioinspector.field+zip")

private val consoleColors = darkColorScheme(
    primary = Color(0xff82dac5), secondary = Color(0xffabc8dc),
    background = Color(0xff101820), surface = Color(0xff17212a),
    surfaceVariant = Color(0xff25323c), onSurface = Color(0xffe6edf1),
)

@Composable
private fun OperatorConsole(service: FieldService?) {
    MaterialTheme(colorScheme = consoleColors) {
        Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
            var tab by rememberSaveable { mutableIntStateOf(0) }
            var privacy by rememberSaveable { mutableStateOf(false) }
            var exportId by rememberSaveable { mutableStateOf<String?>(null) }
            var exportUri by rememberSaveable { mutableStateOf<String?>(null) }
            val export = rememberLauncherForActivityResult(exportDocument()) {
                exportUri = it?.toString()
                if (it == null) exportId = null
            }
            LaunchedEffect(service, exportId, exportUri) {
                val id = exportId
                val uri = exportUri
                if (id != null && uri != null && service != null) {
                    service.exportSession(id, Uri.parse(uri))
                    exportId = null
                    exportUri = null
                }
            }
            Column(Modifier.safeDrawingPadding().imePadding()) {
                Row(Modifier.fillMaxWidth().padding(horizontal = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("Полевой приём", style = MaterialTheme.typography.titleLarge, modifier = Modifier.weight(1f))
                    TextButton(onClick = { privacy = true }) { Text("Конфиденциальность") }
                }
                val holder = androidx.compose.runtime.saveable.rememberSaveableStateHolder()
                val consoleState = service?.state?.collectAsStateWithLifecycle()?.value
                if (service == null || consoleState == null) {
                    Text("Подключение к службе записи…", Modifier.padding(16.dp))
                } else {
                    val tabs = listOf("Прибор", "Сигнал", "Архив")
                    TabRow(selectedTabIndex = tab) {
                        tabs.forEachIndexed { index, text ->
                            Tab(selected = tab == index, onClick = { tab = index }, text = { Text(text) })
                        }
                    }
                    val age = if (consoleState.running || tab == 1) measurementAge(consoleState.lastCommittedAt) else null
                    if (consoleState.running) CaptureHeader(consoleState, age, service::stop)
                    // The activity can return after rotation or a system permission dialog.
                    // Save form state independently of the currently displayed tab.
                    holder.SaveableStateProvider(tab) {
                        when (tab) {
                            0 -> SetupPanel(service, consoleState) { tab = 1 }
                            1 -> LivePanel(service, consoleState, age)
                            else -> ArchivePanel(consoleState) { id ->
                                exportId = id
                                export.launch("$id.orifield")
                            }
                        }
                    }
                }
            }
            if (privacy) FieldInformationDialog { privacy = false }
        }
    }
}

@Composable
private fun FieldInformationDialog(close: () -> Unit) {
    val context = LocalContext.current
    var support by rememberSaveable { mutableStateOf(false) }
    val page = if (support) "support" else "privacy"
    val publicBase = remember(context) {
        runCatching {
            context.assets.open("public-site.txt").bufferedReader().use { it.readText().trim() }
        }.getOrNull()?.takeIf { Uri.parse(it).let { uri -> uri.scheme == "https" && !uri.host.isNullOrEmpty() } }
    }
    val publicUrl = publicBase?.let { "${it.trimEnd('/')}/field/$page/" }
    var browserUnavailable by remember(page) { mutableStateOf(false) }
    val paragraphs = remember(context, page) {
        val link = Regex("""\[([^\]]+)]\([^)]+\)""")
        context.assets.open("$page.md").bufferedReader().use { it.readText() }
            .trim().split(Regex("""\r?\n\s*\r?\n""")).drop(1)
            .map { paragraph -> link.replace(paragraph) { it.groupValues[1] } }
    }
    AlertDialog(onDismissRequest = close, title = {
        Text(if (support) "Поддержка OpenRadioInspector" else "Политика конфиденциальности")
    }, text = {
        key(page) {
            Column(Modifier.verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                for (paragraph in paragraphs) {
                    if (paragraph.startsWith("#")) {
                        Text(paragraph.trimStart('#', ' '), style = MaterialTheme.typography.titleMedium)
                    } else {
                        Text(paragraph)
                    }
                }
                if (publicUrl == null) {
                    Text("Адрес публичного сайта пока не настроен.")
                } else TextButton(onClick = {
                    try {
                        context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(publicUrl)))
                    } catch (_: ActivityNotFoundException) {
                        browserUnavailable = true
                    }
                }) { Text("Открыть в браузере") }
                if (browserUnavailable) Text("Браузер недоступен. $publicUrl")
            }
        }
    }, dismissButton = {
        TextButton(onClick = { support = !support }) { Text(if (support) "Конфиденциальность" else "Поддержка") }
    }, confirmButton = { TextButton(onClick = close) { Text("Закрыть") } })
}

@Composable
private fun SetupPanel(service: FieldService, state: FieldState, onStarted: () -> Unit) {
    var devices by remember { mutableStateOf(emptyList<FieldDevice>()) }
    fun refresh() { devices = service.devices() }
    LaunchedEffect(service) { refresh() }
    var deviceId by rememberSaveable { mutableStateOf<Int?>(null) }
    var profile by rememberSaveable { mutableStateOf("") }
    var kind by rememberSaveable { mutableStateOf("") }
    var start by rememberSaveable { mutableStateOf("100") }
    var followWindow by rememberSaveable { mutableStateOf(true) }
    var rfStart by rememberSaveable { mutableStateOf("433") }
    var rfEnd by rememberSaveable { mutableStateOf("434,11") }
    var end by rememberSaveable { mutableStateOf("102") }
    var step by rememberSaveable { mutableStateOf("10000") }
    var frequencies by rememberSaveable { mutableStateOf("") }
    var points by rememberSaveable { mutableStateOf("101") }
    var baud by rememberSaveable { mutableIntStateOf(115200) }
    var rbw by rememberSaveable { mutableStateOf("10000") }
    var settle by rememberSaveable { mutableStateOf("200") }
    var mode by rememberSaveable { mutableStateOf("FM") }
    var gps by rememberSaveable { mutableStateOf(false) }
    var continuous by rememberSaveable { mutableStateOf(false) }
    var guardEnabled by rememberSaveable { mutableStateOf(false) }
    var guardForm by rememberSaveable { mutableStateOf(GuardForm()) }
    val guard = guardForm.takeIf { guardEnabled && kind == "tinysa_zs407_rx" }
    val surveying = guard?.survey == true
    var ultraApproved by remember(deviceId, kind, guard) { mutableStateOf(false) }
    var advanced by rememberSaveable { mutableStateOf(false) }
    var error by rememberSaveable { mutableStateOf("") }
    val context = LocalContext.current
    val location = rememberLauncherForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
        gps = it[Manifest.permission.ACCESS_FINE_LOCATION] == true
        if (!gps) error = "Для GPS-трека разрешите точное местоположение"
    }
    val notification = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { }
    val device = devices.firstOrNull { it.id == deviceId }
    val enabled = !state.running
    fun selectDevice(id: Int) {
        val selected = devices.firstOrNull { it.id == id } ?: return
        deviceId = id
        guardEnabled = false
        profile = selected.profiles.singleOrNull().orEmpty()
        kind = kindsFor(profile).firstOrNull().orEmpty()
        error = ""
    }
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween) {
            Text("USB-прибор", style = MaterialTheme.typography.titleMedium)
            TextButton(onClick = { refresh() }) { Text("Обновить") }
        }
        Text("Приём и запись на телефоне работают без интернета. Сеансы доступны во вкладке «Архив».",
            style = MaterialTheme.typography.bodySmall)
        val single = devices.singleOrNull()
        when {
            devices.isEmpty() -> Text("Подключите прибор через USB OTG и обновите список.")
            single != null && device == null -> OutlinedButton(
                onClick = { selectDevice(single.id) }, enabled = enabled, modifier = Modifier.fillMaxWidth()
            ) { Text("Выбрать ${single.choiceLabel()}") }
            single != null -> Text(single.label, style = MaterialTheme.typography.titleSmall)
            else -> Choice("Подключённое устройство", device?.label ?: "Выбрать устройство",
                devices.map { it.id to it.choiceLabel() }, enabled, ::selectDevice)
        }
        if (device != null && (device.profiles.size > 1 || profile !in device.profiles)) {
            Choice("Профиль", profileName(profile).ifEmpty { "Выбрать профиль" },
                device.profiles.map { it to profileName(it) }, enabled) {
                profile = it
                kind = kindsFor(it).firstOrNull().orEmpty()
                error = ""
            }
        }
        if (device != null && profile in device.profiles && kind in kindsFor(profile)) {
            val kinds = kindsFor(profile)
            if (kinds.size > 1) {
                val label = if (profile == "tinysa") "Модель tinySA" else "Режим измерения · ${profileName(profile)}"
                Choice(label, scanLabels.getValue(kind),
                    kinds.map { it to scanLabels.getValue(it) }, enabled) {
                    kind = it
                    guardEnabled = false
                    error = ""
                }
            } else {
                Text("${profileName(profile)} · ${scanLabels.getValue(kind)}")
            }
            if (profile == "tinysa" && !surveying) {
                Text("Выберите модель вручную. Спектр в одном окне от 0,1 до 800 МГц.",
                    style = MaterialTheme.typography.bodySmall)
            }
            if (kind == "tinysa_zs407_rx") {
                Toggle("Обучение и охрана", guardEnabled, enabled) {
                    guardEnabled = it
                    error = ""
                }
                if (guard != null) {
                    GuardSetup(guard, enabled) {
                        guardForm = it
                        error = ""
                    }
                    if (guard.requiresUltra) {
                        Toggle("Разрешаю включить Ultra для этого сеанса", ultraApproved, enabled) {
                            ultraApproved = it
                            error = ""
                        }
                    }
                }
            }
            if (kind == "ardv1_list") {
                OutlinedTextField(frequencies, { frequencies = it }, enabled = enabled,
                    label = { Text("Частоты, МГц") }, supportingText = { Text("Разделитель — пробел, строка или ;") },
                    modifier = Modifier.fillMaxWidth())
            } else if (!surveying && (kind != "rf_explorer_sweep" || !followWindow)) {
                val rf = profile == "rfexplorer"
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    NumberField(if (kind == "ardv1_single") "Частота, МГц" else "От, МГц", if (rf) rfStart else start,
                        { if (rf) rfStart = it else start = it }, enabled, Modifier.weight(1f))
                    if (kind != "ardv1_single") NumberField("До, МГц", if (rf) rfEnd else end,
                        { if (rf) rfEnd = it else end = it }, enabled, Modifier.weight(1f))
                }
            }
            if (kind == "rf_explorer_survey") {
                val windows = rfSurveyWindows(rfStart, rfEnd)
                Text("Шаг 10 кГц · окон за проход " + (windows?.toString() ?: "—") + " · 112 точек в окне")
                Text("Время прохода · нет измерений для этой настройки", style = MaterialTheme.typography.bodySmall)
            }
            if (kind == "ardv1_range") NumberField("Шаг, Гц", step, { step = it }, enabled)
            if (!surveying && kind != "rf_explorer_survey") {
                val summary = when (profile) {
                    "tinysa" -> "Точек · $points   Полоса · ${rbw.toInt() / 1000} кГц"
                    "ardv1" -> "${if (kind == "ardv1_range") "FM" else mode} · $baud бод · $settle мс"
                    else -> if (followWindow) "Текущее окно прибора" else "Границы заданы вручную"
                }
                OutlinedButton(onClick = { advanced = !advanced }, enabled = enabled,
                    modifier = Modifier.fillMaxWidth()) {
                    Column(Modifier.weight(1f)) {
                        Text(if (advanced) "Скрыть настройки" else "Расширенные настройки")
                        Text(summary, style = MaterialTheme.typography.bodySmall)
                    }
                }
            }
            if (kind == "rf_explorer_sweep" && advanced) {
                Toggle("Использовать текущее окно прибора", followWindow, enabled) { followWindow = it }
                if (!followWindow) Text(
                    "Границы задаются с шагом 1 кГц в пределах активной платы. Ширина окна в Гц " +
                    "должна делиться без остатка на число интервалов (число точек прибора минус один). " +
                    "Для 112 точек подходит окно 433–434,11 МГц.",
                    style = MaterialTheme.typography.bodySmall)
            }
            if (advanced && !surveying && profile == "tinysa") {
                NumberField("Точки спектра (2–290)", points, { points = it }, enabled)
                Choice("Полоса разрешения", "${rbw.toInt() / 1000} кГц",
                    listOf("10000" to "10 кГц", "30000" to "30 кГц"), enabled) { rbw = it }
            }
            if (advanced && profile == "ardv1") {
                val modes = listOf("FM", "AM", "AUTO", "DSTAR", "YSF", "ALINCO", "NXDN", "P25", "DPMR", "DMR")
                val rates = listOf(9600, 19200, 38400, 57600, 115200)
                Choice("Скорость порта", "$baud бод", rates.map { it to "$it бод" }, enabled) { baud = it }
                if (kind == "ardv1_range") Text("Демодуляция FM")
                else Choice("Демодуляция", mode, modes.map { it to it }, enabled) { mode = it }
                NumberField("Установление частоты, мс", settle, { settle = it }, enabled)
            }
            if (guard == null) Toggle("Повторять проходы", continuous, enabled) { continuous = it }
        }
        Toggle("Записывать GPS-трек", gps, enabled) {
            if (!it) gps = false
            else if (context.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED) gps = true
            else location.launch(arrayOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION))
        }
        if (gps) Text("Точки маршрута попадут в полную копию .orifield.", style = MaterialTheme.typography.bodySmall)
        if (error.isNotEmpty()) Text(error, color = MaterialTheme.colorScheme.error)
        Button(enabled = enabled && device != null && profile in device.profiles && kind in kindsFor(profile) &&
            (guard?.requiresUltra != true || ultraApproved),
            modifier = Modifier.fillMaxWidth(), onClick = {
                try {
                    val rf = profile == "rfexplorer"
                    val config = ScanForm(deviceId, profile, kind, if (rf) rfStart else start,
                        if (rf) rfEnd else end, step, frequencies, points, rbw, settle, mode,
                        continuous, gps, followWindow, guard, ultraApproved).config()
                    ultraApproved = false
                    service.start(if (profile == "ardv1") config.copy(baud = baud) else config)
                    error = ""
                    onStarted()
                } catch (e: IllegalArgumentException) {
                    advanced = true
                    error = e.message ?: "Проверьте параметры"
                }
            }) { Text(if (guard == null) "Начать приём" else "Начать обучение") }
        if (enabled && device != null) Text("При запуске Android может запросить доступ к USB.",
            style = MaterialTheme.typography.bodySmall)
        if (Build.VERSION.SDK_INT >= 33 && context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            TextButton(onClick = { notification.launch(Manifest.permission.POST_NOTIFICATIONS) }) { Text("Разрешить уведомления и тревоги") }
        }
    }
}

@Composable
internal fun <T> Choice(label: String, value: String, options: List<Pair<T, String>>,
    enabled: Boolean, select: (T) -> Unit) {
    var open by remember { mutableStateOf(false) }
    Box {
        OutlinedButton({ open = true }, enabled = enabled && options.isNotEmpty(),
            modifier = Modifier.fillMaxWidth()) {
            Column(Modifier.weight(1f)) {
                Text(label, style = MaterialTheme.typography.labelSmall)
                Text(value.ifEmpty { "Выбрать" }, style = MaterialTheme.typography.bodyLarge)
            }
            Text("▾")
        }
        DropdownMenu(expanded = open, onDismissRequest = { open = false }) {
            options.forEach { (key, title) ->
                DropdownMenuItem(text = { Text(title) }, onClick = { open = false; select(key) })
            }
        }
    }
}

@Composable
private fun NumberField(title: String, value: String, change: (String) -> Unit,
    enabled: Boolean, modifier: Modifier = Modifier) {
    OutlinedTextField(value, change, modifier = modifier.fillMaxWidth(), label = { Text(title) },
        enabled = enabled, singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal))
}

@Composable
private fun Toggle(label: String, checked: Boolean, enabled: Boolean, change: (Boolean) -> Unit) {
    Row(Modifier.fillMaxWidth().heightIn(min = 48.dp)
        .toggleable(value = checked, enabled = enabled, role = Role.Switch, onValueChange = change),
        verticalAlignment = Alignment.CenterVertically) {
        Text(label, Modifier.weight(1f))
        Switch(checked = checked, onCheckedChange = null, enabled = enabled)
    }
}

@Composable
private fun measurementAge(utc: String?): Long? {
    val last = remember(utc) { utc?.let { runCatching { Instant.parse(it) }.getOrNull() } } ?: return null
    val tick by produceState(0L) {
        while (true) {
            delay(1000)
            value = value + 1L
        }
    }
    // A new measurement may arrive between ticks. Compare it to the current clock.
    return remember(last, tick) { Duration.between(last, Instant.now()).seconds }
}

// Stay visible during setup and archive browsing, even when the plot is scrolled off screen.
@Composable
private fun CaptureHeader(state: FieldState, age: Long?, stop: () -> Unit) {
    Surface(color = MaterialTheme.colorScheme.surfaceVariant) {
        Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 6.dp),
            verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text(state.captureHeadline(age), style = MaterialTheme.typography.titleSmall)
                state.guard?.let { Text(it.phase(state.running), style = MaterialTheme.typography.bodySmall) }
                if (state.sequence > 0) {
                    Text("Сохранено на телефоне · ${state.sequence}", style = MaterialTheme.typography.bodySmall)
                }
            }
            Button(onClick = stop) { Text("Стоп") }
        }
    }
}

@Composable
private fun LivePanel(service: FieldService, state: FieldState, age: Long?) {
    var note by rememberSaveable(state.sessionId) { mutableStateOf("") }
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)) {
        if (!state.running) {
            Text(state.status, style = MaterialTheme.typography.titleMedium)
            if (state.sequence > 0) Text("Сохранено на телефоне · ${state.sequence}")
            if (state.sessionId == null) Text("Выберите USB-прибор на вкладке «Прибор» и начните приём.")
        }
        GuardLive(state)
        if (state.total > 0 && (state.guard == null || state.total > 1)) {
            val label = if (state.guard == null) "Проход" else "Окно"
            Text("$label · ${state.progress} / ${state.total}", fontFamily = FontFamily.Monospace)
        }
        if (state.firstCommittedAt != null) {
            val first = if (state.measurementKind == "observation") "Первая сохранённая точка" else "Первый сохранённый свип"
            Text(first + " · " + state.firstCommittedAt, style = MaterialTheme.typography.bodySmall)
        }
        if (state.lastCommittedAt != null) {
            val elapsed = age?.let { if (it < 0) " · метка опережает часы телефона" else " · $it с назад" }.orEmpty()
            Text("Последняя запись · " + state.lastCommittedAt + elapsed, style = MaterialTheme.typography.bodySmall)
        }
        if (state.total > 0 && (state.guard == null || state.total > 1)) LinearProgressIndicator(
            progress = { (state.progress.toDouble() / state.total).coerceIn(0.0, 1.0).toFloat() },
            modifier = Modifier.fillMaxWidth())
        if (state.receiverSamples.isNotEmpty()) {
            val samples = state.receiverSamples
            val last = samples.last()
            Text("S-метр", style = MaterialTheme.typography.titleMedium)
            Text("${showMHz(last.frequencyHz)} МГц  ·  ${level(last.value)} отсч.", fontFamily = FontFamily.Monospace)
            SeriesPlot(samples.indices.map { it.toLong() }, samples.map { it.value }, "Отсчёты S-метра по порядку поступления")
            Text("По порядку измерения  ·  ${samples.size} отсч.", style = MaterialTheme.typography.bodySmall)
            Text(last.utc, style = MaterialTheme.typography.bodySmall)
        } else if (state.values.isNotEmpty()) {
            SpectrumPanel(state.frequenciesHz, state.values, state.unit, state.waterfall, state.guard?.thresholds.orEmpty())
        } else if (state.running) {
            Text("Ожидание измерений", color = MaterialTheme.colorScheme.onSurfaceVariant)
        } else if (state.sessionId != null) {
            Text("В архиве сеанса нет измерений", color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        if (state.gpsRequested || state.track.isNotEmpty()) {
            Text("Трек GPS", style = MaterialTheme.typography.titleMedium)
            if (state.latitude != null && state.longitude != null) Text("${state.latitude}, ${state.longitude}")
            else if (state.running) Text("Ожидание свежих координат")
            TrackPlot(state.track.map { TrackPoint(it.id, it.latitude, it.longitude, it.utc, it.segmentId, fresh = it.fresh) })
            state.track.lastOrNull()?.let { Text(it.utc, style = MaterialTheme.typography.bodySmall) }
        }
        if (state.running && state.sessionId != null) {
            OutlinedTextField(note, { note = it }, label = { Text("Заметка оператора") },
                isError = note.length > 4096, supportingText = {
                    when {
                        note.length > 4096 -> Text("Максимум 4096 символов")
                        state.measurementId == null -> Text("Привязка к сеансу")
                        else -> Text("Исходное измерение ${state.measurementId}", style = MaterialTheme.typography.bodySmall)
                    }
                },
                modifier = Modifier.fillMaxWidth())
            OutlinedButton(enabled = note.isNotBlank() && note.length <= 4096, onClick = {
                if (state.submitDisplayedNote(note, service::addNote)) note = ""
            }) { Text("Добавить заметку") }
        }
    }
}
