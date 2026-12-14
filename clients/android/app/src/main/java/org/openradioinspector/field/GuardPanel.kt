package org.openradioinspector.field

import android.app.NotificationManager
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

internal fun GuardFrame.phase(running: Boolean): String = when {
    !armed && !running -> "Обучение прервано · $completed / $target"
    !armed -> "Обучение · $completed / $target"
    running -> "Охрана включена · событий $count"
    else -> "Охрана остановлена · событий $count"
}

@Composable
private fun HitDetails(hit: GuardHit) {
    val changed = hit.kind in setOf("gone", "new", "persistent")
    Text("${hit.title} · ${showMHz(hit.hz)} МГц",
        color = if (changed) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.primary,
        style = MaterialTheme.typography.titleSmall)
    if (hit.low < hit.high) Text("Участок ${showMHz(hit.low)}–${showMHz(hit.high)} МГц")
    Text("${level(hit.dbm)} дБм · фон ${level(hit.reference)} · порог ${level(hit.threshold)}",
        style = MaterialTheme.typography.bodySmall)
    Text(GuardBands.hint(hit.hz), style = MaterialTheme.typography.bodySmall)
    Text(hit.utc, style = MaterialTheme.typography.labelSmall)
}

@Composable
internal fun GuardLive(state: FieldState) {
    val guard = state.guard ?: return
    var more by remember(state.sessionId) { mutableStateOf(false) }
    val manager = LocalContext.current.getSystemService(NotificationManager::class.java)
    val unavailable = remember(manager, state.guardNotificationError, state.sequence / 10) {
        state.guardNotificationError || manager == null || !manager.areNotificationsEnabled() ||
            manager.getNotificationChannel(GuardNotifier.CHANNEL)?.importance == NotificationManager.IMPORTANCE_NONE
    }
    OutlinedCard(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(5.dp)) {
            Text(guard.phase(state.running), style = MaterialTheme.typography.titleMedium)
            if (guard.armed) {
                Text("Полных проходов ${guard.completed} · минимальный запас ${guard.margin} дБ",
                    style = MaterialTheme.typography.bodySmall)
            } else if (state.running) {
                Text("Изучаем фон. Тревоги начнутся после последнего окна обучения.",
                    style = MaterialTheme.typography.bodySmall)
            }
            if (state.recoveredWindows > 0) {
                Text("Восстановлено окон · ${state.recoveredWindows}",
                    style = MaterialTheme.typography.bodySmall)
            }
            if (state.running && unavailable) {
                Text("Системные оповещения недоступны. События видны здесь и в архиве.",
                    style = MaterialTheme.typography.bodySmall)
            }
            if (state.guardRecent.isNotEmpty()) {
                state.guardRecent.take(if (more) 12 else 1).forEach {
                    HorizontalDivider()
                    HitDetails(it)
                }
                if (state.guardRecent.size > 1) TextButton({ more = !more }) {
                    Text(if (more) "Свернуть" else "Последние события · ${state.guardRecent.size}")
                }
            }
        }
    }
}

@Composable
internal fun GuardJournal(reader: SessionReview, openSource: (String) -> Unit) {
    var index by remember(reader) { mutableIntStateOf(0) }
    var visible by remember(reader) { mutableStateOf(false) }
    var page by remember(reader, index) { mutableStateOf<GuardPage?>(null) }
    var failed by remember(reader, index) { mutableStateOf(false) }
    LaunchedEffect(reader, index) {
        try {
            page = withContext(Dispatchers.IO) { reader.guardPage(index) }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            failed = true
        }
    }
    if (failed) {
        Text("Не удалось прочитать журнал охраны", color = MaterialTheme.colorScheme.error)
        if (index > 0) TextButton({ index = 0 }) { Text("К началу журнала") }
        return
    }
    val data = page ?: return
    OutlinedButton({ visible = true }, enabled = data.total > 0, modifier = Modifier.fillMaxWidth()) {
        Text("Журнал охраны · ${data.total}")
    }
    if (visible) AlertDialog(
        onDismissRequest = { visible = false },
        title = { Text("Журнал охраны · ${data.total}") },
        text = {
            LazyColumn(Modifier.fillMaxWidth().heightIn(max = 430.dp)) {
                items(data.entries) { hit ->
                    Column(Modifier.padding(vertical = 8.dp)) {
                        HitDetails(hit)
                        TextButton({
                            visible = false
                            openSource(hit.source)
                        }) { Text("Открыть свип") }
                        HorizontalDivider()
                    }
                }
            }
        },
        dismissButton = {
            Row {
                if (index > 0) TextButton({ index-- }) { Text("Новее") }
                if (data.older) TextButton({ index++ }) { Text("Старше") }
            }
        },
        confirmButton = { TextButton({ visible = false }) { Text("Закрыть") } }
    )
}
