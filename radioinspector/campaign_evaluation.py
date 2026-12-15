"""Evaluate a labelled RF-monitoring pilot without claiming hardware validation.

The input contains ground-truth emission episodes, detector events and optional
coverage measurements. Matching is deterministic and never identifies a
transmitter, protocol or illegal activity.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
from typing import Any

FORMAT = "openradioinspector-pilot"
REPORT_FORMAT = "openradioinspector-pilot-report"
VERSION = 1


def _mapping(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where}: ожидается JSON-объект")
    return value


def _exact_keys(value: dict, required: set[str], optional: set[str], where: str) -> None:
    keys = set(value)
    missing = required - keys
    unknown = keys - required - optional
    if missing:
        raise ValueError(f"{where}: отсутствуют поля {sorted(missing)}")
    if unknown:
        raise ValueError(f"{where}: неизвестные поля {sorted(unknown)}")


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{where}: нужна непустая строка без краевых пробелов")
    return value


def _boolean(value: Any, where: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{where}: ожидается JSON boolean")
    return value


def _integer(value: Any, where: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{where}: ожидается целое число >= {minimum}")
    return value


def _number(value: Any, where: str, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where}: ожидается число")
    result = float(value)
    if not math.isfinite(result) or result < minimum:
        raise ValueError(f"{where}: ожидается конечное число >= {minimum}")
    return result


def _time(value: Any, where: str) -> datetime:
    text = _text(value, where)
    if "T" not in text or not text.endswith("Z"):
        raise ValueError(f"{where}: время должно быть ISO 8601 в UTC с суффиксом Z")
    try:
        result = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{where}: некорректное время ISO 8601") from exc
    if result.utcoffset() != timedelta(0):
        raise ValueError(f"{where}: допускается только UTC")
    return result


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _string_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{where}: ожидается массив строк")
    result = [_text(item, f"{where}[{index}]") for index, item in enumerate(value)]
    if len(set(result)) != len(result):
        raise ValueError(f"{where}: значения должны быть уникальны")
    return result


def _summary(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "median": None, "p95": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(values),
        "median": statistics.median(ordered),
        "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
        "max": ordered[-1],
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _validate_campaign(document: dict) -> tuple[dict, datetime, datetime, list[str]]:
    campaign = dict(_mapping(document.get("campaign"), "campaign"))
    _exact_keys(
        campaign,
        {"id", "started_at", "ended_at", "execution", "ground_truth_complete", "sensor_ids"},
        {"frequency_tolerance_hz", "match_grace_seconds", "hardware_validation"},
        "campaign",
    )
    campaign["id"] = _text(campaign["id"], "campaign.id")
    started = _time(campaign["started_at"], "campaign.started_at")
    ended = _time(campaign["ended_at"], "campaign.ended_at")
    if ended <= started:
        raise ValueError("campaign.ended_at: должен быть позже started_at")
    campaign["execution"] = _text(campaign["execution"], "campaign.execution")
    if campaign["execution"] not in {"synthetic", "replay", "hardware"}:
        raise ValueError("campaign.execution: допускаются synthetic, replay или hardware")
    campaign["ground_truth_complete"] = _boolean(
        campaign["ground_truth_complete"], "campaign.ground_truth_complete"
    )
    sensors = _string_list(campaign["sensor_ids"], "campaign.sensor_ids")
    if not sensors:
        raise ValueError("campaign.sensor_ids: нужен хотя бы один датчик")
    campaign["sensor_ids"] = sensors
    campaign["frequency_tolerance_hz"] = _integer(
        campaign.get("frequency_tolerance_hz", 0), "campaign.frequency_tolerance_hz"
    )
    grace = _number(campaign.get("match_grace_seconds", 0), "campaign.match_grace_seconds")
    if grace > 3600:
        raise ValueError("campaign.match_grace_seconds: максимум 3600")
    campaign["match_grace_seconds"] = grace
    hardware = _text(campaign.get("hardware_validation", "not_run"), "campaign.hardware_validation")
    if hardware not in {"not_run", "completed"}:
        raise ValueError("campaign.hardware_validation: допускаются not_run или completed")
    if hardware == "completed" and campaign["execution"] != "hardware":
        raise ValueError("hardware_validation=completed допустимо только для execution=hardware")
    campaign["hardware_validation"] = hardware
    return campaign, started, ended, sensors


def evaluate_pilot(document: dict[str, Any]) -> dict[str, Any]:
    """Validate and evaluate one versioned pilot document.

    Unmatched detections become false alarms only when the caller explicitly
    declares that ground truth is complete. No identity or legality is inferred.
    """
    document = _mapping(document, "document")
    _exact_keys(
        document,
        {"format", "format_version", "campaign", "episodes", "detections"},
        {"coverage"},
        "document",
    )
    if document["format"] != FORMAT or type(document["format_version"]) is not int \
            or document["format_version"] != VERSION:
        raise ValueError(f"Ожидаются format={FORMAT!r} и format_version={VERSION}")
    campaign, campaign_start, campaign_end, sensors = _validate_campaign(document)
    sensor_set = set(sensors)
    tolerance = campaign["frequency_tolerance_hz"]
    grace = campaign["match_grace_seconds"]

    raw_episodes = document["episodes"]
    if not isinstance(raw_episodes, list):
        raise ValueError("episodes: ожидается массив")
    episodes: list[dict[str, Any]] = []
    episode_by_id: dict[str, dict[str, Any]] = {}
    for index, raw in enumerate(raw_episodes):
        where = f"episodes[{index}]"
        item = dict(_mapping(raw, where))
        _exact_keys(
            item,
            {"id", "class", "sensor_id", "started_at", "ended_at", "frequency_hz"},
            set(),
            where,
        )
        for field in ("id", "class", "sensor_id"):
            item[field] = _text(item[field], f"{where}.{field}")
        if item["id"] in episode_by_id:
            raise ValueError(f"{where}.id: дубликат {item['id']!r}")
        if item["sensor_id"] not in sensor_set:
            raise ValueError(f"{where}.sensor_id: датчик не объявлен в campaign")
        started = _time(item["started_at"], f"{where}.started_at")
        ended = _time(item["ended_at"], f"{where}.ended_at")
        if ended <= started:
            raise ValueError(f"{where}.ended_at: должен быть позже started_at")
        if started < campaign_start or ended > campaign_end:
            raise ValueError(f"{where}: эпизод выходит за границы campaign")
        item["frequency_hz"] = _integer(item["frequency_hz"], f"{where}.frequency_hz", 1)
        item.update(_started=started, _ended=ended)
        episodes.append(item)
        episode_by_id[item["id"]] = item

    raw_detections = document["detections"]
    if not isinstance(raw_detections, list):
        raise ValueError("detections: ожидается массив")
    detections: list[dict[str, Any]] = []
    detection_ids: set[str] = set()
    for index, raw in enumerate(raw_detections):
        where = f"detections[{index}]"
        item = dict(_mapping(raw, where))
        _exact_keys(
            item,
            {"id", "sensor_id", "detected_at", "frequency_hz"},
            {"episode_id", "source_ids"},
            where,
        )
        for field in ("id", "sensor_id"):
            item[field] = _text(item[field], f"{where}.{field}")
        if item["id"] in detection_ids:
            raise ValueError(f"{where}.id: дубликат {item['id']!r}")
        detection_ids.add(item["id"])
        if item["sensor_id"] not in sensor_set:
            raise ValueError(f"{where}.sensor_id: датчик не объявлен в campaign")
        detected = _time(item["detected_at"], f"{where}.detected_at")
        if not campaign_start <= detected <= campaign_end:
            raise ValueError(f"{where}.detected_at: событие выходит за границы campaign")
        item["frequency_hz"] = _integer(item["frequency_hz"], f"{where}.frequency_hz", 1)
        if "episode_id" in item:
            item["episode_id"] = _text(item["episode_id"], f"{where}.episode_id")
            if item["episode_id"] not in episode_by_id:
                raise ValueError(f"{where}.episode_id: неизвестный эпизод")
        item["source_ids"] = _string_list(item.get("source_ids", []), f"{where}.source_ids")
        item["_detected"] = detected
        detections.append(item)

    primary_by_episode: dict[str, str] = {}
    delays: list[float] = []
    assignments: list[dict[str, Any]] = []
    false_by_sensor = {sensor: 0 for sensor in sensors}
    unmatched_by_sensor = {sensor: 0 for sensor in sensors}
    duplicate_by_sensor = {sensor: 0 for sensor in sensors}
    detections_by_sensor = {sensor: 0 for sensor in sensors}
    for detection in sorted(detections, key=lambda item: (item["_detected"], item["id"])):
        detections_by_sensor[detection["sensor_id"]] += 1
        candidates = []
        for episode in episodes:
            if episode["sensor_id"] != detection["sensor_id"]:
                continue
            if detection.get("episode_id") is not None and episode["id"] != detection["episode_id"]:
                continue
            if not episode["_started"] <= detection["_detected"] <= episode["_ended"] + timedelta(seconds=grace):
                continue
            error = abs(episode["frequency_hz"] - detection["frequency_hz"])
            if error <= tolerance:
                candidates.append((episode, error))
        candidates.sort(key=lambda pair: (pair[1], pair[0]["_started"], pair[0]["id"]))
        unmatched = [pair for pair in candidates if pair[0]["id"] not in primary_by_episode]
        chosen = unmatched[0] if unmatched else (candidates[0] if candidates else None)
        assignment: dict[str, Any] = {
            "detection_id": detection["id"],
            "sensor_id": detection["sensor_id"],
            "detected_at": _utc(detection["_detected"]),
            "frequency_hz": detection["frequency_hz"],
            "requested_episode_id": detection.get("episode_id"),
            "source_ids": detection["source_ids"],
        }
        if chosen is None:
            if campaign["ground_truth_complete"]:
                false_by_sensor[detection["sensor_id"]] += 1
            else:
                unmatched_by_sensor[detection["sensor_id"]] += 1
            assignment.update(
                status="false_alarm" if campaign["ground_truth_complete"] else "unmatched",
                episode_id=None,
            )
        else:
            episode, error = chosen
            assignment["episode_id"] = episode["id"]
            assignment["frequency_error_hz"] = error
            if episode["id"] in primary_by_episode:
                assignment["status"] = "duplicate"
                duplicate_by_sensor[detection["sensor_id"]] += 1
            else:
                assignment["status"] = "primary"
                primary_by_episode[episode["id"]] = detection["id"]
                delay = (detection["_detected"] - episode["_started"]).total_seconds()
                delays.append(delay)
                assignment["delay_seconds"] = delay
        assignments.append(assignment)

    coverage = _validate_coverage(document.get("coverage", []), sensor_set)
    duration_seconds = (campaign_end - campaign_start).total_seconds()
    sensor_days = duration_seconds / 86400
    missed_ids = sorted(set(episode_by_id) - set(primary_by_episode))
    delay_by_episode = {
        assignment["episode_id"]: assignment["delay_seconds"]
        for assignment in assignments
        if assignment["status"] == "primary"
    }

    by_class = []
    for class_name in sorted({episode["class"] for episode in episodes}):
        class_episodes = [episode for episode in episodes if episode["class"] == class_name]
        class_missed = sorted(
            episode["id"] for episode in class_episodes if episode["id"] not in primary_by_episode
        )
        class_delays = [
            delay_by_episode[episode["id"]]
            for episode in class_episodes
            if episode["id"] in delay_by_episode
        ]
        expected = len(class_episodes)
        detected = expected - len(class_missed)
        by_class.append({
            "class": class_name,
            "expected_episodes": expected,
            "detected_episodes": detected,
            "missed_episodes": len(class_missed),
            "missed_episode_ids": class_missed,
            "recall": _ratio(detected, expected),
            "detection_delay_seconds": _summary(class_delays),
        })

    by_sensor = []
    for sensor_id in sorted(sensors):
        sensor_episodes = [episode for episode in episodes if episode["sensor_id"] == sensor_id]
        sensor_missed = sorted(
            episode["id"] for episode in sensor_episodes if episode["id"] not in primary_by_episode
        )
        sensor_delays = [
            delay_by_episode[episode["id"]]
            for episode in sensor_episodes
            if episode["id"] in delay_by_episode
        ]
        expected = len(sensor_episodes)
        detected = expected - len(sensor_missed)
        false_alarms = false_by_sensor[sensor_id]
        by_sensor.append({
            "sensor_id": sensor_id,
            "expected_episodes": expected,
            "detected_episodes": detected,
            "missed_episodes": len(sensor_missed),
            "missed_episode_ids": sensor_missed,
            "recall": _ratio(detected, expected),
            "detections": detections_by_sensor[sensor_id],
            "primary_detections": detected,
            "duplicate_detections": duplicate_by_sensor[sensor_id],
            "unmatched_detections": unmatched_by_sensor[sensor_id],
            "false_alarms": false_alarms,
            "sensor_days": sensor_days,
            "false_alarms_per_sensor_day": (
                false_alarms / sensor_days if campaign["ground_truth_complete"] else None
            ),
            "detection_delay_seconds": _summary(sensor_delays),
            "coverage": _coverage_report(coverage.get(sensor_id)),
        })

    all_revisits = [
        value
        for record in coverage.values()
        for value in record["revisit_seconds"]
    ]
    coverage_totals = {
        "sensors_reported": len(coverage),
        "expected_sweeps": sum(item["expected_sweeps"] for item in coverage.values()) if coverage else None,
        "received_sweeps": sum(item["received_sweeps"] for item in coverage.values()) if coverage else None,
        "ratio": _ratio(
            sum(item["received_sweeps"] for item in coverage.values()),
            sum(item["expected_sweeps"] for item in coverage.values()),
        ) if coverage else None,
        "revisit_seconds": _summary(all_revisits),
        "longest_gap_seconds": max(
            (item["longest_gap_seconds"] for item in coverage.values()), default=None
        ),
    }

    primary_ids = set(primary_by_episode.values())
    with_sources = [item["id"] for item in detections if item["source_ids"]]
    primary_with_sources = [item for item in with_sources if item in primary_ids]
    evidence = {
        "detections": len(detections),
        "detections_with_sources": len(with_sources),
        "detection_completeness": _ratio(len(with_sources), len(detections)),
        "primary_detections": len(primary_ids),
        "primary_with_sources": len(primary_with_sources),
        "primary_completeness": _ratio(len(primary_with_sources), len(primary_ids)),
        "missing_source_detection_ids": sorted(
            item["id"] for item in detections if not item["source_ids"]
        ),
    }

    limitations = [
        "Результат оценивает только переданные эпизоды и обнаружения; отсутствие события не доказывает отсутствие неизлучающего устройства.",
        "Сопоставление по датчику, времени и частоте не идентифицирует передатчик, протокол или законность передачи.",
        "Полнота evidence учитывает наличие source_ids, но не проверяет существование записей в архиве.",
    ]
    if campaign["execution"] in {"synthetic", "replay"}:
        limitations.append(
            f"Режим {campaign['execution']} не является аппаратной проверкой радиотракта и антенн."
        )
    if campaign["hardware_validation"] == "not_run":
        limitations.append("Аппаратная приёмка не выполнена: hardware_validation=not_run.")
    if not campaign["ground_truth_complete"]:
        limitations.append(
            "Разметка неполная: несопоставленные обнаружения не считаются ложными тревогами, их частота не рассчитывается."
        )
    if not coverage:
        limitations.append("Данные покрытия не переданы: полнота свипов и revisit-time не оценивались.")

    expected = len(episodes)
    detected = len(primary_by_episode)
    return {
        "format": REPORT_FORMAT,
        "format_version": VERSION,
        "campaign": {
            "id": campaign["id"],
            "started_at": _utc(campaign_start),
            "ended_at": _utc(campaign_end),
            "duration_seconds": duration_seconds,
            "execution": campaign["execution"],
            "ground_truth_complete": campaign["ground_truth_complete"],
            "hardware_validation": campaign["hardware_validation"],
            "sensor_ids": sensors,
            "frequency_tolerance_hz": tolerance,
            "match_grace_seconds": grace,
        },
        "totals": {
            "expected_episodes": expected,
            "detected_episodes": detected,
            "missed_episodes": len(missed_ids),
            "missed_episode_ids": missed_ids,
            "recall": _ratio(detected, expected),
            "detections": len(detections),
            "primary_detections": detected,
            "duplicate_detections": sum(duplicate_by_sensor.values()),
            "unmatched_detections": sum(unmatched_by_sensor.values()),
            "false_alarms": sum(false_by_sensor.values()),
            "detection_delay_seconds": _summary(delays),
        },
        "by_class": by_class,
        "by_sensor": by_sensor,
        "coverage": coverage_totals,
        "evidence": evidence,
        "assignments": assignments,
        "limitations": limitations,
    }


def _validate_coverage(value: Any, sensors: set[str]) -> dict[str, dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("coverage: ожидается массив")
    result: dict[str, dict[str, Any]] = {}
    required = {
        "sensor_id", "expected_sweeps", "received_sweeps",
        "revisit_seconds", "longest_gap_seconds",
    }
    for index, raw in enumerate(value):
        where = f"coverage[{index}]"
        item = dict(_mapping(raw, where))
        _exact_keys(item, required, set(), where)
        sensor_id = _text(item["sensor_id"], f"{where}.sensor_id")
        if sensor_id not in sensors:
            raise ValueError(f"{where}.sensor_id: датчик не объявлен в campaign")
        if sensor_id in result:
            raise ValueError(f"{where}.sensor_id: повторная запись для {sensor_id!r}")
        expected = _integer(item["expected_sweeps"], f"{where}.expected_sweeps", 1)
        received = _integer(item["received_sweeps"], f"{where}.received_sweeps")
        if received > expected:
            raise ValueError(f"{where}.received_sweeps: не может превышать expected_sweeps")
        raw_revisits = item["revisit_seconds"]
        if not isinstance(raw_revisits, list):
            raise ValueError(f"{where}.revisit_seconds: ожидается массив чисел")
        revisits = [
            _number(number, f"{where}.revisit_seconds[{position}]")
            for position, number in enumerate(raw_revisits)
        ]
        result[sensor_id] = {
            "sensor_id": sensor_id,
            "expected_sweeps": expected,
            "received_sweeps": received,
            "revisit_seconds": revisits,
            "longest_gap_seconds": _number(
                item["longest_gap_seconds"], f"{where}.longest_gap_seconds"
            ),
        }
    return result


def _coverage_report(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return {
        "expected_sweeps": record["expected_sweeps"],
        "received_sweeps": record["received_sweeps"],
        "ratio": _ratio(record["received_sweeps"], record["expected_sweeps"]),
        "revisit_seconds": _summary(record["revisit_seconds"]),
        "longest_gap_seconds": record["longest_gap_seconds"],
    }


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON: повторный ключ {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"JSON: недопустимое число {value}")


def load_pilot_document(path: str | Path) -> dict[str, Any]:
    """Load strict JSON: duplicate keys, NaN and Infinity are rejected."""
    text = Path(path).read_text(encoding="utf-8")
    document = json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_constant=_reject_json_constant,
    )
    return _mapping(document, "document")


def _write_report(path: Path, report: dict[str, Any]) -> None:
    serialized = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(serialized)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Оценка размеченного пилотного испытания детектора OpenRadioInspector"
    )
    parser.add_argument("--input", required=True, help="Входной JSON кампании")
    parser.add_argument("--output", help="Выходной JSON; без параметра результат выводится в stdout")
    arguments = parser.parse_args(argv)
    try:
        source = Path(arguments.input)
        document = load_pilot_document(source)
        report = evaluate_pilot(document)
        if arguments.output:
            output = Path(arguments.output)
            if source.resolve() == output.resolve():
                raise ValueError("--output не должен совпадать с --input")
            _write_report(output, report)
        else:
            json.dump(report, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
            sys.stdout.write("\n")
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"Ошибка оценки пилота: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
