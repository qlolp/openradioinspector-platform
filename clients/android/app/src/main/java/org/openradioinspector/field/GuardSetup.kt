package org.openradioinspector.field

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp

private val guardModes = listOf(false to "Одно окно", true to "Обзор по окнам")
private val guardBands = listOf(
    "0,1" to "6000", "0,1" to "800", "88" to "108", "2400" to "2500", "5725" to "5875",
).map { band -> band to "${band.first}–${band.second} МГц" }

@Composable
internal fun GuardSetup(form: GuardForm, enabled: Boolean, change: (GuardForm) -> Unit) {
    Choice("Диапазон охраны", guardModes.first { it.first == form.survey }.second, guardModes, enabled) {
        change(form.copy(survey = it))
    }
    Text("Проходы повторяются автоматически. После обучения фон фиксируется и начинается охрана.",
        style = MaterialTheme.typography.bodySmall)
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        OutlinedTextField(form.learn, { change(form.copy(learn = it)) },
            modifier = Modifier.weight(1f), enabled = enabled, singleLine = true,
            label = { Text("Проходы фона") }, supportingText = { Text("От 4 до 30") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number))
        OutlinedTextField(form.marginDb, { change(form.copy(marginDb = it)) },
            modifier = Modifier.weight(1f), enabled = enabled, singleLine = true,
            label = { Text("Превышение, дБ") }, supportingText = { Text("От 3 до 30 дБ") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number))
    }
    if (!form.survey) return
    val band = guardBands.firstOrNull { it.first == (form.start to form.end) }
    Choice("Готовый диапазон", band?.second ?: "Свои границы", guardBands, enabled) { (a, b) ->
        change(form.copy(start = a, end = b, stepHz = 100_000L))
    }
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        OutlinedTextField(form.start, { change(form.copy(start = it)) }, modifier = Modifier.weight(1f),
            enabled = enabled, singleLine = true, label = { Text("От, МГц") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal))
        OutlinedTextField(form.end, { change(form.copy(end = it)) }, modifier = Modifier.weight(1f),
            enabled = enabled, singleLine = true, label = { Text("До, МГц") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal))
    }
    Choice("Шаг частоты", "${form.stepHz / 1000} кГц", surveySteps.map { it to "${it / 1000} кГц" }, enabled) {
        change(form.copy(stepHz = it))
    }
    val preview = runCatching { form.size() }
    val size = preview.getOrNull()
    if (size == null) {
        Text(preview.exceptionOrNull()?.message.orEmpty(), color = MaterialTheme.colorScheme.error)
        form.alignedEnd()?.let { aligned ->
            OutlinedButton({ change(form.copy(end = aligned)) }, enabled = enabled) {
                Text("Сдвинуть конец вниз до $aligned МГц")
            }
        }
    } else {
        Text("За проход · ${size.points} точек · окон ${size.windows} · полоса 30 кГц")
        form.learn.toIntOrNull()?.takeIf { it in 4..30 }?.let { passes ->
            Text("Обучение · ${size.points * passes} точек · окон ${size.windows * passes}",
                style = MaterialTheme.typography.bodySmall)
        }
    }
    Text("Прибор обходит окна по очереди. Короткий сигнал может закончиться до следующего прохода." +
        if (form.stepHz > 30_000) " Шаг шире полосы 30 кГц. Узкий сигнал между точками можно пропустить." else "",
        style = MaterialTheme.typography.bodySmall)
    if (form.requiresUltra) {
        Text("Выше 800 МГц нужен экспериментальный режим Ultra. Он меняет настройки анализатора. " +
            "Возможны зеркальные пики. Перед стартом проверьте, что Ultra доступен на приборе.",
            color = MaterialTheme.colorScheme.primary)
    }
}
