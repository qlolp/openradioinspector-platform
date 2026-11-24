"""Встроенные поля отчётов, которые заполняет OpenRadioInspector."""

from __future__ import annotations

import re

KEYWORD_RE = re.compile(r"#([A-Za-z0-9_]+)#")
TABLE_MARKERS = {"D1": "1D", "D2": "2D", "D3": "3D"}

_FIELD_GROUPS = {
    "Оформление": {
        "date": "Дата формирования отчёта по UTC",
        "time": "Время формирования отчёта по UTC",
        "datetime": "Момент формирования отчёта с часовым поясом",
        "operator": "Имя оператора",
        "place": "Место наблюдения",
    },
    "Настройки обзора": {
        "device": "Прибор из настроек архива",
        "antenna": "Антенна сеанса",
        "tract": "Описание приёмного тракта",
        "freq_start_mhz": "Нижняя граница обзора, МГц",
        "freq_stop_mhz": "Верхняя граница обзора, МГц",
        "bandwidth_khz": "Полоса измерения, кГц",
        "step_khz": "Шаг сетки, кГц",
        "points": "Число частотных точек панорамы",
    },
    "Архив и измерения": {
        "panorama_count": "Число панорам в архиве",
        "max_level_db": "Максимум уровня по панорамам в единице исходной трассы",
        "max_level_unit": "Единица максимума уровня",
        "occupied_bandwidth_khz": "Оценка занимаемой полосы, кГц",
        "occupied_bandwidth_method": "Метод оценки занимаемой полосы",
        "bandwidth_ndb_khz": "Ширина по заданному спаду уровня, кГц",
        "field_strength_db": "Историческая некалиброванная оценка уровня, дБ",
        "center_frequency_mhz": "Частотный центроид, МГц",
    },
    "Обнаружения": {
        "signal_count": "Количество сигналов в выборке",
        "signal_table": "Строки таблицы обнаружений в формате Markdown",
    },
}

CATALOG = {key: description for fields in _FIELD_GROUPS.values() for key, description in fields.items()}


def keyword_group(key: str) -> str:
    for group, fields in _FIELD_GROUPS.items():
        if key in fields:
            return group
    return "Пользовательские поля"


def describe(key: str) -> str | None:
    return CATALOG.get(key)


def known_keywords() -> list[str]:
    return sorted(CATALOG)
