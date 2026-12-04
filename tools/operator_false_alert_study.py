"""Measure false-alert episodes on a fixed, seeded synthetic crosscheck holdout."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
from random import Random
from time import perf_counter_ns, sleep
from urllib.parse import urlsplit

from radioinspector.archive_ingest import ARCHIVE_FORMAT
from tools.operator_study import MODES, overlaps, score_shift, shared_exposure, window_ms
from tools.operator_study_replay import StudyClient, ingest, milliseconds, source_payload, utc, write_json

COHORT = "ori-20261201-joint-false-alert-holdout-v1"
SCENE_COUNT = 24
BURN_IN_MS = 105_000
SCENE_MS = 720_000
FRAME_MS = 3_000
DWELL_MS = 2_400
RF_OFFSET_MS = 250
QUIET_KINDS = {"quiet", "artifact"}


def digest(value):
    content = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode()).hexdigest()


def poisson_rate(episodes, exposure_ms):
    """Invert the Poisson CDF for a one-sided 95% upper rate."""
    if type(episodes) is not int or episodes < 0 or exposure_ms <= 0:
        raise ValueError("a nonnegative episode count and positive exposure are required")

    def cumulative(mean):
        term = math.exp(episodes * math.log(mean) - mean - math.lgamma(episodes + 1))
        total = term
        for count in range(episodes, 0, -1):
            term *= count / mean
            total += term
        return total

    lower = max(episodes, 1)
    upper = lower * 2
    while cumulative(upper) > 0.05:
        upper *= 2
    for _ in range(60):
        middle = (lower + upper) / 2
        if cumulative(middle) > 0.05:
            lower = middle
        else:
            upper = middle
    hours = exposure_ms / 3_600_000
    return {"false_alarms": episodes, "exposure_hours": hours, "false_per_hour": episodes / hours,
            "upper_95_per_hour": upper / hours}


def usable_exposure_ms(coverage, labels):
    """Exclude measured known or true-signal intervals from time at risk."""
    return window_ms(
        span
        for label in labels if label["kind"] in QUIET_KINDS
        for _, span in overlaps(coverage.get(label["hz"], ()), (label["start_ms"], label["end_ms"]),
                               lambda window: window)
    )


def scene_labels(random, hz, end):
    events = [
        ("local-instrument-artifact", "artifact", 156_900, 1_250, 16, [random.choice(("tiny", "rf"))]),
        ("known-carrier", "known", 227_100, 34_000, 19, ["tiny", "rf"]),
        ("isolated-rf", "interference", 429_900, 5_000, 21, [random.choice(("tiny", "rf"))]),
        ("dual-visible-rf", "interference", 648_900, 2_000, 17, ["tiny", "rf"]),
    ]
    truth = []
    cursor = BURN_IN_MS
    for name, kind, start, duration, amplitude, roles in events:
        begin = start + random.randrange(-600, 601)
        truth.append({"id": f"quiet-{cursor}", "kind": "quiet", "hz": hz, "start_ms": cursor, "end_ms": begin})
        truth.append({"id": name, "kind": kind, "scenario": name, "hz": hz,
                      "start_ms": begin, "end_ms": begin + duration,
                      "visible_on": roles, "inject_db": amplitude})
        cursor = begin + duration
    truth.append({"id": f"quiet-{cursor}", "kind": "quiet", "hz": hz, "start_ms": cursor, "end_ms": end})
    return truth


def build_scene(number):
    if type(number) is not int or not 1 <= number <= SCENE_COUNT:
        raise ValueError("scene outside the fixed holdout")
    scene_id = f"joint-false-alert-{number:02}"
    epoch = datetime(2026, 9, 1, 12, tzinfo=timezone.utc) + timedelta(days=number - 1)
    grid = [102_000_000 + number * 2_000_000 + index * 50_000 for index in range(8)]
    watch = grid[3]
    end = BURN_IN_MS + SCENE_MS
    seed = f"{COHORT}:{scene_id}"
    common = Random(f"{seed}:common")
    labels = scene_labels(Random(f"{seed}:schedule"), watch, end)
    events = [label for label in labels if "inject_db" in label]
    # Background has a shared slow floor and rare common narrow disturbances
    # in either trace, as well as independently seeded receiver noise.
    phase = common.uniform(0, 2 * math.pi)
    common_noise = {
        start: (2.9 * math.sin(start / 38_000 + phase),
                common.uniform(7, 17) if common.random() < 0.0003 else 0)
        for start in range(0, end, FRAME_MS)
    }
    streams = {role: source_payload(role, grid, watch, scene_id) for role in ("tiny", "rf", "ar")}
    coverage_by_source = {"tiny": [], "rf": []}
    sweeps = []
    for role, offset in (("tiny", 0), ("rf", RF_OFFSET_MS)):
        noise = Random(f"{seed}:{role}")
        floor = noise.uniform(-105, -95)
        settings = {**streams[role]["settings"], "simulated": True, "artifact_kind": "raw_spectrum",
                    "detector": "normal", "settings_source": "synthetic_fixture"}
        for index, (start, (drift, common_peak)) in enumerate(common_noise.items()):
            if start >= BURN_IN_MS and noise.random() < 0.007:
                continue
            begin = start + offset
            stop = begin + DWELL_MS
            levels = [floor + drift + noise.uniform(-1.2, 1.2) for _ in grid]
            local_peak = noise.uniform(8, 18) if noise.random() < 0.006 else 0
            levels[3] += common_peak + local_peak + sum(
                label["inject_db"] for label in events if role in label["visible_on"]
                and max(begin, label["start_ms"]) < min(stop, label["end_ms"])
            )
            sweeps.append({"id": f"{scene_id}-{role}-{index:03}", "stream_id": streams[role]["id"],
                           "interval": {"started_at": utc(epoch, begin), "ended_at": utc(epoch, stop)},
                           "frequencies_hz": grid, "levels": [round(value, 3) for value in levels],
                           "level_unit": "dBm", "settings": settings})
            if begin >= BURN_IN_MS:
                coverage_by_source[role].append({"hz": watch, "start_ms": begin, "end_ms": stop})
    coverage = shared_exposure(coverage_by_source)
    common_windows = [
        {"hz": hz, "start_ms": start, "end_ms": stop}
        for hz, windows in coverage.items() for start, stop in windows
    ]
    packet = {"shift_id": scene_id, "plan": "crosscheck", "coverage": common_windows,
              "coverage_by_source": coverage_by_source, "truth": labels, "rows": [], "episode_gap_ms": FRAME_MS}
    return {
        "epoch": epoch, "watch_hz": watch, "seed": seed, "negative_ms": usable_exposure_ms(coverage, labels),
        "packet": packet,
        "session": {"id": scene_id, "name": f"ORI synthetic joint false-alert holdout {number}",
                    "streams": list(streams.values()),
                    "metadata": {"duty_plan": "crosscheck", "receive_only": True, "replay": True}},
        "archive": {"format": ARCHIVE_FORMAT, "format_version": 1, "sweeps": sweeps, "observations": []},
    }


def run_scene(client, scene, pace):
    packet = scene["packet"]
    archive_hash = digest(scene["archive"])
    labels_hash = digest({"truth": packet["truth"], "coverage_by_source": packet["coverage_by_source"]})
    receipt = ingest(client, scene)
    session_id, epoch, hz = receipt["session_id"], scene["epoch"], scene["watch_hz"]
    raw_hash = hashlib.sha256()
    for at in range(BURN_IN_MS + 2_700, BURN_IN_MS + SCENE_MS, FRAME_MS):
        clock = perf_counter_ns()
        result = client.evidence(session_id, utc(epoch, at), hz)
        latency = (perf_counter_ns() - clock) / 1_000_000
        if (result["schema_version"] != 1 or result["session_id"] != session_id or result["plan"] != "crosscheck"
                or result["frequency_hz"] != hz or milliseconds(epoch, result["as_of"]) != at
                or result["alert"] is not False):
            raise ValueError("unexpected result from the duty-evidence snapshot")
        raw_hash.update(bytes.fromhex(digest(result)))
        tiny = next(row for row in result["sources"] if row["stream_id"] == f"{session_id}-tiny")
        baseline = tiny["candidate"]
        corroborated = result["classification"] == "corroborated_candidate"
        row = {"at_ms": at, "hz": hz, "http_ms": latency, "baseline": baseline, "corroborated": corroborated}
        if baseline:
            row.update(source_start_ms=milliseconds(epoch, tiny["interval"]["started_at"]),
                       source_end_ms=milliseconds(epoch, tiny["interval"]["ended_at"]))
        packet["rows"].append(row)
        if pace:
            sleep(pace)
    score = score_shift(packet)
    return {
        "shift_id": score["shift_id"], "seed": scene["seed"], "epoch_utc": utc(epoch, 0), "watch_hz": hz,
        "shared_exposure_ms": score["shared_coverage_ms"], "shared_negative_exposure_ms": scene["negative_ms"],
        "queries": score["queries"], "archive_input_sha256": archive_hash, "labels_and_coverage_sha256": labels_hash,
        "ordered_duty_response_digests_sha256": raw_hash.hexdigest(), "ingest": receipt["import"],
        "modes": score["modes"], "signals": {name: score["truth_by_id"][name] for name in ("isolated-rf", "dual-visible-rf")},
    }


def summary(results):
    exposure = sum(scene["shared_negative_exposure_ms"] for scene in results)
    coverage = sum(scene["shared_exposure_ms"] for scene in results)
    arms = {}
    for mode in MODES:
        counts = Counter()
        for scene in results:
            source = scene["modes"][mode]
            for kind in ("false_alarms", "real_signals_mislabeled", "unknown_alerts", "outside_coverage_alerts"):
                counts[kind] += source[kind]
            for identifier, signal in scene["signals"].items():
                counts[f"{identifier}_eligible"] += int(signal["eligible"])
                counts[f"{identifier}_misses"] += int(signal["eligible"] and mode not in signal.get("detection_ms", {}))
        diagnostic = poisson_rate(counts["false_alarms"], exposure)
        arms[mode] = {**dict(counts), **diagnostic,
                      "meets_one_per_hour_bound": diagnostic["upper_95_per_hour"] <= 1
                      and not (counts["unknown_alerts"] or counts["outside_coverage_alerts"])}
    return {
        "cohort": COHORT, "scenes": len(results), "queries": sum(scene["queries"]["n"] for scene in results),
        "shared_exposure_ms": coverage, "shared_negative_exposure_ms": exposure, "modes": arms,
        "statistical_model": "One-sided exact Garwood limit for a Poisson episode count under an independent "
                             "stationary rate conditional on the generated negative coverage. Scene seeds vary, "
                             "but the generator and its nuisance distribution are fixed. No field inference.",
        "coverage_basis": "Union of overlapping valid intervals at one exact watched bin per scene; negative "
                          "coverage excludes intervals independently labeled known or true interference.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--core-revision", required=True)
    parser.add_argument("--core-sha256", required=True)
    parser.add_argument("--pace-seconds", type=float, default=.02, help="sleep between sequential HTTP requests")
    args = parser.parse_args()
    url = urlsplit(args.server)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("--server must be HTTP on loopback")
    if not 0 <= args.pace_seconds <= 2:
        parser.error("--pace-seconds must be between zero and two")
    client = StudyClient(args.server)
    capabilities = client.capabilities()
    if (capabilities["candidate"]["mode"] != "replay" or capabilities["features"].get("duty_evidence") is not True
            or capabilities["candidate"].get("native_connector_enabled") is not False):
        parser.error("a separate replay core with native connectors disabled is required")
    args.output_dir.mkdir(mode=0o700)
    write_json(args.output_dir, "run", {
        "cohort": COHORT, "scene_count": SCENE_COUNT, "frame_ms": FRAME_MS, "dwell_ms": DWELL_MS,
        "pace_seconds": args.pace_seconds, "core_revision": args.core_revision, "core_sha256": args.core_sha256,
        "generator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "capabilities": capabilities,
    })
    results = []
    for number in range(1, SCENE_COUNT + 1):
        result = run_scene(client, build_scene(number), args.pace_seconds)
        results.append(result)
        write_json(args.output_dir, result["shift_id"], result)
        print(f"Scene {number}/{SCENE_COUNT} complete.", flush=True)
    write_json(args.output_dir, "summary", summary(results))


if __name__ == "__main__":
    main()
