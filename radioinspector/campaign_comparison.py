"""Compare two reports for the same labelled RF-monitoring pilot campaign.

The comparison is descriptive: it does not establish statistical significance,
attribute changes to a detector build, or turn replay into hardware validation.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any

from .campaign_evaluation import (
    REPORT_FORMAT,
    VERSION,
    _exact_keys,
    _integer,
    _mapping,
    _number,
    _ratio,
    _string_list,
    _text,
    _time,
    _validate_campaign,
    _write_report,
    load_pilot_document,
)

COMPARISON_FORMAT = "openradioinspector-pilot-comparison"


def _nullable_number(value: Any, where: str) -> float | int | None:
    return None if value is None else _number(value, where)


def _nullable_rate(value: Any, where: str) -> float | None:
    if value is None:
        return None
    result = _number(value, where)
    if result > 1:
        raise ValueError(f"{where}: доля не может превышать 1")
    return result


def _summary(value: Any, where: str) -> dict[str, Any]:
    item = dict(_mapping(value, where))
    _exact_keys(item, {"count", "median", "p95", "max"}, set(), where)
    count = _integer(item["count"], f"{where}.count")
    values = {
        key: _nullable_number(item[key], f"{where}.{key}")
        for key in ("median", "p95", "max")
    }
    if count == 0:
        if any(value is not None for value in values.values()):
            raise ValueError(f"{where}: пустая сводка должна содержать null")
    else:
        if any(value is None for value in values.values()):
            raise ValueError(f"{where}: непустая сводка должна содержать числа")
        if not values["median"] <= values["p95"] <= values["max"]:
            raise ValueError(f"{where}: ожидается median <= p95 <= max")
    return {"count": count, **values}


def _report_campaign(value: Any) -> dict[str, Any]:
    raw = dict(_mapping(value, "report.campaign"))
    source_keys = {
        "id", "started_at", "ended_at", "execution", "ground_truth_complete",
        "sensor_ids", "frequency_tolerance_hz", "match_grace_seconds",
        "hardware_validation",
    }
    _exact_keys(raw, source_keys | {"duration_seconds"}, set(), "report.campaign")
    duration = _number(raw["duration_seconds"], "report.campaign.duration_seconds")
    source = {key: raw[key] for key in source_keys}
    campaign, started, ended, _ = _validate_campaign({"campaign": source})
    actual_duration = (ended - started).total_seconds()
    if duration <= 0 or not math.isclose(duration, actual_duration, rel_tol=0, abs_tol=1e-9):
        raise ValueError("report.campaign.duration_seconds: не совпадает с UTC-интервалом")
    campaign["duration_seconds"] = actual_duration
    return campaign


def _report_totals(value: Any) -> dict[str, Any]:
    raw = dict(_mapping(value, "report.totals"))
    count_keys = {
        "expected_episodes", "detected_episodes", "missed_episodes", "detections",
        "primary_detections", "duplicate_detections", "unmatched_detections", "false_alarms",
    }
    _exact_keys(
        raw,
        count_keys | {"missed_episode_ids", "recall", "detection_delay_seconds"},
        set(),
        "report.totals",
    )
    result = {key: _integer(raw[key], f"report.totals.{key}") for key in count_keys}
    result["missed_episode_ids"] = _string_list(
        raw["missed_episode_ids"], "report.totals.missed_episode_ids"
    )
    result["recall"] = _nullable_rate(raw["recall"], "report.totals.recall")
    result["detection_delay_seconds"] = _summary(
        raw["detection_delay_seconds"], "report.totals.detection_delay_seconds"
    )
    if result["detected_episodes"] + result["missed_episodes"] != result["expected_episodes"]:
        raise ValueError("report.totals: detected + missed не равно expected")
    if result["primary_detections"] != result["detected_episodes"]:
        raise ValueError("report.totals: primary_detections не равно detected_episodes")
    if len(result["missed_episode_ids"]) != result["missed_episodes"]:
        raise ValueError("report.totals: длина missed_episode_ids не совпадает со счётчиком")
    assigned = (
        result["primary_detections"] + result["duplicate_detections"]
        + result["unmatched_detections"] + result["false_alarms"]
    )
    if assigned != result["detections"]:
        raise ValueError("report.totals: сумма статусов не равна detections")
    if result["recall"] != _ratio(result["detected_episodes"], result["expected_episodes"]):
        raise ValueError("report.totals.recall: не совпадает со счётчиками")
    if result["detection_delay_seconds"]["count"] != result["detected_episodes"]:
        raise ValueError("report.totals: число задержек не равно detected_episodes")
    return result


def _report_assignments(value: Any, totals: dict[str, Any], complete: bool) -> set[str]:
    if not isinstance(value, list):
        raise ValueError("report.assignments: ожидается массив")
    required = {
        "detection_id", "sensor_id", "detected_at", "frequency_hz",
        "requested_episode_id", "source_ids", "status", "episode_id",
    }
    detection_ids: set[str] = set()
    primary_episode_ids: set[str] = set()
    counts = {status: 0 for status in ("primary", "duplicate", "unmatched", "false_alarm")}
    for index, raw_value in enumerate(value):
        where = f"report.assignments[{index}]"
        raw = dict(_mapping(raw_value, where))
        _exact_keys(raw, required, {"frequency_error_hz", "delay_seconds"}, where)
        detection_id = _text(raw["detection_id"], f"{where}.detection_id")
        if detection_id in detection_ids:
            raise ValueError(f"{where}.detection_id: дубликат {detection_id!r}")
        detection_ids.add(detection_id)
        _text(raw["sensor_id"], f"{where}.sensor_id")
        _time(raw["detected_at"], f"{where}.detected_at")
        _integer(raw["frequency_hz"], f"{where}.frequency_hz", 1)
        if raw["requested_episode_id"] is not None:
            _text(raw["requested_episode_id"], f"{where}.requested_episode_id")
        _string_list(raw["source_ids"], f"{where}.source_ids")
        status = _text(raw["status"], f"{where}.status")
        if status not in counts:
            raise ValueError(f"{where}.status: неизвестный статус {status!r}")
        counts[status] += 1
        if status in {"primary", "duplicate"}:
            episode_id = _text(raw["episode_id"], f"{where}.episode_id")
            _integer(raw.get("frequency_error_hz"), f"{where}.frequency_error_hz")
            if status == "primary":
                _number(raw.get("delay_seconds"), f"{where}.delay_seconds")
                if episode_id in primary_episode_ids:
                    raise ValueError(f"{where}.episode_id: повторный primary для {episode_id!r}")
                primary_episode_ids.add(episode_id)
            elif "delay_seconds" in raw:
                raise ValueError(f"{where}: duplicate не должен содержать delay_seconds")
        else:
            if raw["episode_id"] is not None:
                raise ValueError(f"{where}: несопоставленное событие содержит episode_id")
            if {"frequency_error_hz", "delay_seconds"} & set(raw):
                raise ValueError(f"{where}: несопоставленное событие содержит метрики сопоставления")
    expected_counts = {
        "primary": totals["primary_detections"],
        "duplicate": totals["duplicate_detections"],
        "unmatched": totals["unmatched_detections"],
        "false_alarm": totals["false_alarms"],
    }
    if counts != expected_counts or len(value) != totals["detections"]:
        raise ValueError("report.assignments: статусы не совпадают с totals")
    if complete and counts["unmatched"]:
        raise ValueError("report.assignments: unmatched при полной разметке")
    if not complete and counts["false_alarm"]:
        raise ValueError("report.assignments: false_alarm при неполной разметке")
    missed = set(totals["missed_episode_ids"])
    if primary_episode_ids & missed:
        raise ValueError("report: эпизод одновременно обнаружен и пропущен")
    if len(primary_episode_ids) + len(missed) != totals["expected_episodes"]:
        raise ValueError("report: набор ID эпизодов не согласован с totals")
    return primary_episode_ids


def _coverage(value: Any) -> dict[str, Any]:
    raw = dict(_mapping(value, "report.coverage"))
    _exact_keys(
        raw,
        {"sensors_reported", "expected_sweeps", "received_sweeps", "ratio", "revisit_seconds", "longest_gap_seconds"},
        set(),
        "report.coverage",
    )
    result = {
        "sensors_reported": _integer(raw["sensors_reported"], "report.coverage.sensors_reported"),
        "expected_sweeps": None if raw["expected_sweeps"] is None else _integer(
            raw["expected_sweeps"], "report.coverage.expected_sweeps", 1
        ),
        "received_sweeps": None if raw["received_sweeps"] is None else _integer(
            raw["received_sweeps"], "report.coverage.received_sweeps"
        ),
        "ratio": _nullable_rate(raw["ratio"], "report.coverage.ratio"),
        "revisit_seconds": _summary(raw["revisit_seconds"], "report.coverage.revisit_seconds"),
        "longest_gap_seconds": _nullable_number(
            raw["longest_gap_seconds"], "report.coverage.longest_gap_seconds"
        ),
    }
    if (result["sensors_reported"] == 0) != (result["expected_sweeps"] is None):
        raise ValueError("report.coverage: sensors_reported и expected_sweeps не согласованы")
    if (result["expected_sweeps"] is None) != (result["received_sweeps"] is None):
        raise ValueError("report.coverage: expected_sweeps и received_sweeps не согласованы")
    expected = result["expected_sweeps"]
    if expected is not None:
        if result["received_sweeps"] > expected:
            raise ValueError("report.coverage: received_sweeps превышает expected_sweeps")
        if result["ratio"] != _ratio(result["received_sweeps"], expected):
            raise ValueError("report.coverage.ratio: не совпадает со счётчиками")
    elif any(result[key] is not None for key in ("ratio", "longest_gap_seconds")):
        raise ValueError("report.coverage: метрики без записей должны быть null")
    return result


def _evidence(value: Any, totals: dict[str, Any]) -> dict[str, Any]:
    raw = dict(_mapping(value, "report.evidence"))
    count_keys = {"detections", "detections_with_sources", "primary_detections", "primary_with_sources"}
    _exact_keys(
        raw,
        count_keys | {"detection_completeness", "primary_completeness", "missing_source_detection_ids"},
        set(),
        "report.evidence",
    )
    result = {key: _integer(raw[key], f"report.evidence.{key}") for key in count_keys}
    result["detection_completeness"] = _nullable_rate(
        raw["detection_completeness"], "report.evidence.detection_completeness"
    )
    result["primary_completeness"] = _nullable_rate(
        raw["primary_completeness"], "report.evidence.primary_completeness"
    )
    result["missing_source_detection_ids"] = _string_list(
        raw["missing_source_detection_ids"], "report.evidence.missing_source_detection_ids"
    )
    if result["detections"] != totals["detections"] or result["primary_detections"] != totals["primary_detections"]:
        raise ValueError("report.evidence: счётчики не совпадают с totals")
    if result["detections_with_sources"] > result["detections"]:
        raise ValueError("report.evidence: detections_with_sources превышает detections")
    if result["primary_with_sources"] > result["primary_detections"]:
        raise ValueError("report.evidence: primary_with_sources превышает primary_detections")
    if len(result["missing_source_detection_ids"]) != result["detections"] - result["detections_with_sources"]:
        raise ValueError("report.evidence: длина missing_source_detection_ids не совпадает со счётчиками")
    if result["detection_completeness"] != _ratio(result["detections_with_sources"], result["detections"]):
        raise ValueError("report.evidence.detection_completeness: не совпадает со счётчиками")
    if result["primary_completeness"] != _ratio(result["primary_with_sources"], result["primary_detections"]):
        raise ValueError("report.evidence.primary_completeness: не совпадает со счётчиками")
    return result


def _validated_report(value: Any, where: str) -> dict[str, Any]:
    raw = _mapping(value, where)
    _exact_keys(
        raw,
        {"format", "format_version", "campaign", "totals", "by_class", "by_sensor", "coverage", "evidence", "assignments", "limitations"},
        set(),
        where,
    )
    if raw["format"] != REPORT_FORMAT or type(raw["format_version"]) is not int \
            or raw["format_version"] != VERSION:
        raise ValueError(f"{where}: ожидаются format={REPORT_FORMAT!r} и format_version={VERSION}")
    if not isinstance(raw["by_class"], list) or not isinstance(raw["by_sensor"], list):
        raise ValueError(f"{where}: by_class и by_sensor должны быть массивами")
    _string_list(raw["limitations"], f"{where}.limitations")
    campaign = _report_campaign(raw["campaign"])
    totals = _report_totals(raw["totals"])
    primary_ids = _report_assignments(
        raw["assignments"], totals, campaign["ground_truth_complete"]
    )
    return {
        "campaign": campaign,
        "totals": totals,
        "primary_ids": primary_ids,
        "coverage": _coverage(raw["coverage"]),
        "evidence": _evidence(raw["evidence"], totals),
    }


def _change(baseline: Any, candidate: Any) -> dict[str, Any]:
    delta = None if baseline is None or candidate is None else candidate - baseline
    return {"baseline": baseline, "candidate": candidate, "delta": delta}


def compare_pilot_reports(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Compare compatible version-1 reports without modifying either input."""
    before = _validated_report(baseline, "baseline")
    after = _validated_report(candidate, "candidate")
    if before["campaign"] != after["campaign"]:
        raise ValueError("Отчёты относятся к разным метаданным campaign")
    before_all = before["primary_ids"] | set(before["totals"]["missed_episode_ids"])
    after_all = after["primary_ids"] | set(after["totals"]["missed_episode_ids"])
    if before_all != after_all:
        raise ValueError("Отчёты содержат разные наборы ID ожидаемых эпизодов")

    before_totals = before["totals"]
    after_totals = after["totals"]
    metrics = {
        key: _change(before_totals[key], after_totals[key])
        for key in (
            "detected_episodes", "missed_episodes", "recall", "detections",
            "primary_detections", "duplicate_detections", "unmatched_detections", "false_alarms",
        )
    }
    for statistic in ("median", "p95", "max"):
        metrics[f"detection_delay_{statistic}_seconds"] = _change(
            before_totals["detection_delay_seconds"][statistic],
            after_totals["detection_delay_seconds"][statistic],
        )
    metrics["coverage_ratio"] = _change(before["coverage"]["ratio"], after["coverage"]["ratio"])
    metrics["detection_evidence_completeness"] = _change(
        before["evidence"]["detection_completeness"], after["evidence"]["detection_completeness"]
    )
    metrics["primary_evidence_completeness"] = _change(
        before["evidence"]["primary_completeness"], after["evidence"]["primary_completeness"]
    )

    before_missed = set(before_totals["missed_episode_ids"])
    after_missed = set(after_totals["missed_episode_ids"])
    limitations = [
        "Дельты описывают два отчёта и не доказывают статистическую значимость или причину изменения.",
        "Совместимость проверяется по сохранённым метаданным campaign и ID эпизодов; исходная разметка и архив заново не вычисляются.",
        "Отчёты не содержат версию детектора, поэтому сравнение само по себе не атрибутирует различия конкретной сборке.",
    ]
    campaign = before["campaign"]
    if campaign["execution"] in {"synthetic", "replay"}:
        limitations.append(
            f"Режим {campaign['execution']} не является аппаратной проверкой радиотракта и антенн."
        )
    if campaign["hardware_validation"] == "not_run":
        limitations.append("Аппаратная приёмка не выполнена: hardware_validation=not_run.")
    if not campaign["ground_truth_complete"]:
        limitations.append(
            "Разметка неполная: изменение unmatched не является изменением частоты ложных тревог."
        )
    return {
        "format": COMPARISON_FORMAT,
        "format_version": VERSION,
        "campaign": campaign,
        "metrics": metrics,
        "episodes": {
            "total": len(before_all),
            "recovered_ids": sorted(before_missed - after_missed),
            "regressed_ids": sorted(after_missed - before_missed),
            "still_detected_ids": sorted(before["primary_ids"] & after["primary_ids"]),
            "still_missed_ids": sorted(before_missed & after_missed),
        },
        "limitations": limitations,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Описательное сравнение двух отчётов одной пилотной кампании"
    )
    parser.add_argument("--baseline", required=True, help="Базовый JSON-отчёт")
    parser.add_argument("--candidate", required=True, help="Сравниваемый JSON-отчёт")
    parser.add_argument("--output", help="Выходной JSON; без параметра результат выводится в stdout")
    arguments = parser.parse_args(argv)
    try:
        baseline_path = Path(arguments.baseline)
        candidate_path = Path(arguments.candidate)
        baseline = load_pilot_document(baseline_path)
        candidate = load_pilot_document(candidate_path)
        report = compare_pilot_reports(baseline, candidate)
        if arguments.output:
            output = Path(arguments.output)
            if output.resolve() in {baseline_path.resolve(), candidate_path.resolve()}:
                raise ValueError("--output не должен совпадать с --baseline или --candidate")
            _write_report(output, report)
        else:
            json.dump(report, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
            sys.stdout.write("\n")
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"Ошибка сравнения пилотов: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
