"""Score a room comparison against a separate, independently timed source log.

The demo imports synthetic records into an explicit loopback replay core.
The score command reads files only and can also evaluate physical surveys.
"""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from tools.operator_false_alert_study import poisson_rate
from tools.operator_study_replay import (
    CONFIRMATION,
    SHIFTS,
    StudyClient,
    build_shift,
    ingest,
    utc,
)


def instant(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.utcoffset() is None:
        raise ValueError("expected a timestamp with UTC offset")
    return value


def window(row):
    start, end = (instant(row[k]) for k in ("started_at", "ended_at"))
    if end < start:
        raise ValueError("reversed acquisition interval")
    return start, end


def reviewed_exposure(truth, report, labels):
    """Validate independently observed negative RF dwell by receiving stream and Hz."""
    by_channel = {}
    streams = {stream["current_stream"] for stream in report["streams"]}
    for row in truth.get("negative_exposure", []):
        start, end = window(row)
        stream, hz = row["stream_id"], row["frequency_hz"]
        if stream not in streams or type(hz) is not int or hz <= 0 or end <= start:
            raise ValueError("invalid negative RF exposure")
        if any(
            label["frequency_hz"] == hz
            and window(label)[0] < end
            and start < window(label)[1]
            for label in labels
        ):
            raise ValueError("negative RF exposure overlaps an activation")
        by_channel.setdefault((stream, hz), []).append((start, end))
    for windows in by_channel.values():
        windows.sort()
        if any(first[1] > second[0] for first, second in zip(windows, windows[1:])):
            raise ValueError("overlapping negative RF exposure intervals")
    return by_channel


def score(export, truth):
    report = export["report"]
    if (
        report["schema_version"] != 1
        or report["method_version"] != "room-survey-v1"
        or truth["current_session_id"] != report["current"]["id"]
        or truth["reference_session_id"] != report["reference"]["id"]
    ):
        raise ValueError("truth must identify the same two visits and report version")
    originals = {
        (r["stream_id"], r["id"]): r
        for stream in report["current"]["originals"]
        for r in stream
    }
    labels = truth["activations"]
    if len({e["id"] for e in labels}) != len(labels):
        raise ValueError("duplicate activation ID")
    for e in labels:
        if (
            type(e["frequency_hz"]) is not int
            or e["frequency_hz"] <= 0
            or window(e)[0] == window(e)[1]
            or not (e["covered"] is None or type(e["covered"]) is bool)
        ):
            raise ValueError("invalid independent activation")
    negative = reviewed_exposure(truth, report, labels)
    exposure_ms = sum(
        (b - a).total_seconds() * 1000
        for ranges in negative.values()
        for a, b in ranges
    )
    findings = {}
    for group in report["streams"]:
        for grid in group["grids"]:
            for ep in grid["episodes"]:
                key = (
                    group["current_stream"],
                    grid["fingerprint"],
                    ep["frequency_hz"],
                    ep["first_source"],
                )
                for source_id, methods in ep["hits"]:
                    source = originals[group["current_stream"], source_id]
                    findings.setdefault(key, []).append(
                        (*window(source["interval"]), set(methods))
                    )
    reviewed = {}
    for row in truth.get("reviewed_episodes", []):
        key = (
            row["stream_id"],
            row["fingerprint"],
            row["frequency_hz"],
            row["first_source"],
        )
        if (
            key not in findings
            or key in reviewed
            or row["outcome"] not in ("false", "other_emitter")
        ):
            raise ValueError("invalid independent episode review")
        reviewed[key] = row["outcome"]
    seconds = truth.get("survey_seconds")
    if seconds is not None and (
        type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0
    ):
        raise ValueError("invalid survey duration")
    results = {}
    for name, methods in [
        ("standard", {"robust-city-v1"}),
        ("with_shadow", {"robust-city-v1", "repeated-shadow", "persistent-shadow"}),
    ]:
        active = {
            key: [hit for hit in hits if hit[2] & methods]
            for key, hits in findings.items()
        }
        active = {key: hits for key, hits in active.items() if hits}
        matched, rows = set(), []
        for e in labels:
            start, end = window(e)
            times = []
            for key, hits in active.items():
                if key[2] != e["frequency_hz"]:
                    continue
                overlap = [b for a, b, _ in hits if a < end and b > start]
                if overlap:
                    times.extend(overlap)
                    matched.add(key)
            rows.append(
                {
                    "id": e["id"],
                    "frequency_hz": e["frequency_hz"],
                    "covered": e["covered"],
                    "duration_seconds": (end - start).total_seconds(),
                    "source_level": e.get("source_level"),
                    "detected": bool(times),
                    "first_evidence_seconds": (
                        (min(times) - start).total_seconds() if times else None
                    ),
                }
            )
        positives = sum(r["detected"] for r in rows)
        covered = [r for r in rows if r["covered"] is True]
        unmatched = set(active) - matched
        complete = (
            truth.get("complete_negative_review") is True
            and unmatched <= reviewed.keys()
        )
        false_episodes = sum(reviewed.get(key) == "false" for key in unmatched)
        results[name] = {
            "all_activations": len(rows),
            "detected": positives,
            "unconditional_recall": positives / len(rows) if rows else None,
            "covered_activations": len(covered),
            "covered_recall": (
                sum(r["detected"] for r in covered) / len(covered) if covered else None
            ),
            "unmatched_stream_episodes": len(unmatched),
            "activations": rows,
            "false_stream_episodes_per_survey_hour": (
                false_episodes * 3600 / seconds if complete and seconds else None
            ),
        }
        if exposure_ms > 0:
            # A long episode can contain unrelated activity outside a labelled activation.
            # A confirmed negative hit in a reviewed interval counts once per episode.
            false_in_exposure = sum(
                any(
                    start <= a and b <= end
                    for a, b, _ in hits
                    for start, end in negative.get((key[0], key[2]), ())
                )
                for key, hits in active.items()
            )
            results[name]["exposure_rate"] = poisson_rate(
                false_in_exposure, exposure_ms
            )
    return results


def run_demo(server, directory, scene):
    if urlsplit(server).hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("choose a local replay core")
    client = StudyClient(server)
    caps = client._request("GET", "/capabilities")
    if caps["candidate"]["mode"] != "replay" or not caps["features"].get(
        "room_visit_comparison"
    ):
        raise ValueError("a replay core with room comparisons is required")
    directory.mkdir(parents=True, exist_ok=False)
    current = build_shift(scene)
    current["session"]["metadata"]["room_visit"] = {
        "site": "Replay",
        "room": "Lab",
        "receive_path": "synthetic-v1",
    }
    reference = deepcopy(current)
    reference["session"]["name"] += " (reference)"
    for bucket in ("sweeps", "observations"):
        for r in reference["archive"][bucket]:
            r["id"] = "reference-" + r["id"]
            r["interval"] = {
                k: (instant(v) - timedelta(days=1)).isoformat()
                for k, v in r["interval"].items()
            }
            if bucket == "sweeps":
                r["levels"] = [-100] * len(r["levels"])
    # Stream IDs are globally unique in the canonical archive.
    for s in reference["session"]["streams"]:
        s["id"] = "reference-" + s["id"]
    for bucket in ("sweeps", "observations"):
        for r in reference["archive"][bucket]:
            r["stream_id"] = "reference-" + r["stream_id"]
    ref_id = ingest(client, reference)["session_id"]
    now_id = ingest(client, current)["session_id"]
    report = client._request(
        "GET",
        f"/sessions/{quote(now_id,safe='')}/room-comparison?"
        + urlencode({"reference": ref_id}),
    )
    packet = current["packet"]
    labels = [
        {
            "id": e["id"],
            "frequency_hz": e["hz"],
            "started_at": utc(current["epoch"], e["start_ms"]),
            "ended_at": utc(current["epoch"], e["end_ms"]),
            "covered": any(
                c["hz"] == e["hz"]
                and c["start_ms"] < e["end_ms"]
                and c["end_ms"] > e["start_ms"]
                for role in e["visible_on"]
                for c in packet["coverage_by_source"][role]
            ),
        }
        for e in packet["truth"]
        if e["kind"] == "interference"
    ]
    truth = {
        "current_session_id": now_id,
        "reference_session_id": ref_id,
        "activations": labels,
    }
    export = {"report": report, "decisions": {}}
    for name, obj in [
        ("comparison", export),
        ("truth", truth),
        ("scores", score(export, truth)),
    ]:
        (directory / (name + ".json")).write_text(
            json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo")
    demo.add_argument(
        "--scene",
        choices=sorted(set(SHIFTS) | set(CONFIRMATION)),
        default="eval-crosscheck-a",
    )
    demo.add_argument("--server", required=True)
    demo.add_argument("--output-dir", type=Path, required=True)
    evaluate = commands.add_parser("score")
    evaluate.add_argument("comparison", type=Path)
    evaluate.add_argument("truth", type=Path)
    args = parser.parse_args()
    if args.command == "demo":
        run_demo(args.server, args.output_dir, args.scene)
    else:
        export = json.loads(args.comparison.read_text(encoding="utf-8"))
        truth = json.loads(args.truth.read_text(encoding="utf-8"))
        print(json.dumps(score(export, truth), indent=2))


if __name__ == "__main__":
    main()
