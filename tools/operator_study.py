"""Score independent labels and captured decisions for the duty study."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import json
import math
from operator import itemgetter
from pathlib import Path
from statistics import median

MODES = ("baseline", "corroborated")
KINDS = {"interference", "known", "artifact", "quiet", "unknown"}
POPULATIONS = ("all_positive", "primary_measured", "both_measured", "both_measured_and_visible")
SOURCE_ROLES = {"tiny", "rf"}
COHORTS = {"novice", "experienced"}
OUTCOMES = {"correct", "incorrect", "timeout", "abandoned", "technical_loss"}
OPERATOR_TRIAL_LIMIT_SECONDS = 600


def percentile95(values):
    """Nearest-rank p95, reported with its sample count elsewhere."""
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def validate_split(split):
    calibration, evaluation = split["calibration"], split["evaluation"]
    identifiers = calibration + evaluation
    if (not calibration or not evaluation or any(not isinstance(key, str) or not key.strip()
            for key in identifiers) or len(set(identifiers)) != len(identifiers)):
        raise ValueError("calibration and evaluation require distinct shift IDs")


def interval(record):
    hz, start, end = (record[key] for key in ("hz", "start_ms", "end_ms"))
    if not all(type(item) is int for item in (hz, start, end)) or hz <= 0 or not 0 <= start < end:
        raise ValueError("expected positive integer Hz and a nonempty half-open millisecond interval")
    return start, end


def intersects(left, right):
    return max(left[0], right[0]) < min(left[1], right[1])


def merge(windows):
    union = []
    for start, end in sorted(windows):
        if union and start <= union[-1][1]:
            union[-1] = (union[-1][0], max(end, union[-1][1]))
        else:
            union.append((start, end))
    return union


def window_ms(windows):
    return sum(end - start for start, end in windows)


def overlaps(items, span, bounds):
    """Find the relevant part of a sorted, disjoint interval sequence."""
    start, stop = span
    index = max(0, bisect_right(items, start, key=lambda item: bounds(item)[0]) - 1)
    while index < len(items):
        item = items[index]
        lower, upper = bounds(item)
        if lower >= stop:
            break
        if upper > start:
            yield item, (max(lower, start), min(upper, stop))
        index += 1


def group_coverage(records):
    grouped = defaultdict(list)
    for exposure in records:
        grouped[exposure["hz"]].append(interval(exposure))
    return {hz: merge(windows) for hz, windows in grouped.items()}


def shared_exposure(records):
    if set(records) != SOURCE_ROLES:
        raise ValueError("expected eligibility coverage for both analyzer sources")
    tiny, rf = (group_coverage(records[role]) for role in ("tiny", "rf"))
    return {hz: [part for window in tiny[hz]
                 for _, part in overlaps(rf[hz], window, lambda item: item)]
            for hz in tiny.keys() & rf.keys()}


def classify_alert(label, covered):
    if covered and label:
        return {
            "interference": "detected", "known": "real_signals_mislabeled",
            "artifact": "false_alarms", "quiet": "false_alarms", "unknown": "unknown_alerts",
        }[label["kind"]]
    return "unknown_alerts" if covered else "outside_coverage_alerts"


def score_shift(packet):
    """Use independently surveyed coverage and retained application decision rows."""
    if packet["plan"] not in ("crosscheck", "coverage_split"):
        raise ValueError("unknown duty plan")
    gap = packet["episode_gap_ms"]
    if type(gap) is not int or gap <= 0:
        raise ValueError("episode_gap_ms must be a positive integer")
    coverage = group_coverage(packet["coverage"])
    joint_coverage = (shared_exposure(packet["coverage_by_source"])
                      if "coverage_by_source" in packet else None)
    all_windows = merge(window for windows in coverage.values() for window in windows)
    covered_ms = window_ms(all_windows)

    labels = defaultdict(list)
    events = {}
    labeled_ms = Counter()
    for label in packet["truth"]:
        span = interval(label)
        identifier = label["id"]
        if not isinstance(identifier, str) or not identifier or identifier in events or label["kind"] not in KINDS:
            raise ValueError("expected unique truth ID and known kind")
        windows = coverage.get(label["hz"], ())
        exposure_ms = window_ms(joint for _, joint in overlaps(windows, span, lambda item: item))
        eligible = exposure_ms > 0
        if label["kind"] != "unknown":
            labeled_ms[label["hz"]] += exposure_ms
        events[identifier] = {"kind": label["kind"], "scenario": label.get("scenario", label["kind"]),
                              "eligible": eligible}
        if label["kind"] == "interference" and joint_coverage is not None:
            roles = label.get("visible_on")
            if roles is not None and (not isinstance(roles, list) or set(roles) - SOURCE_ROLES
                                      or len(roles) != len(set(roles))):
                raise ValueError("visible_on requires distinct analyzer source names")
            events[identifier].update(
                both_measured=any(overlaps(joint_coverage.get(label["hz"], ()), span, lambda item: item)),
                dual_visible=(set(roles) == SOURCE_ROLES if roles is not None else None),
                visible_on=roles,
            )
        if label["kind"] == "interference" and not eligible:
            reason = label.get("uncovered_reason", "between_visits")
            if reason not in ("between_visits", "usb_gap", "quality_excluded"):
                raise ValueError("invalid uncovered reason")
            events[identifier]["uncovered_reason"] = reason
        labels[label["hz"]].append((span, label))
    for channel in labels.values():
        channel.sort(key=lambda pair: pair[0])
        if any(intersects(left[0], right[0]) for left, right in zip(channel, channel[1:])):
            raise ValueError("truth intervals on a frequency must not overlap")

    coverage_by_hz = {hz: window_ms(windows) for hz, windows in coverage.items()}
    unlabeled = {hz: total - labeled_ms[hz] for hz, total in coverage_by_hz.items()}
    modes = {mode: Counter() for mode in MODES}
    active = {mode: {} for mode in MODES}
    discoveries = {mode: {} for mode in MODES}
    audit = []
    http = []
    seen = set()
    for row in sorted(packet["rows"], key=lambda item: (item["at_ms"], item["hz"])):
        hz, at = row["hz"], row["at_ms"]
        if (type(hz) is not int or hz <= 0 or type(at) is not int or at < 0
                or (hz, at) in seen or any(type(row[m]) is not bool for m in MODES)):
            raise ValueError("expected unique decision rows by frequency and time with Boolean modes")
        if row["corroborated"] and not row["baseline"]:
            raise ValueError("corroborated arm must be a subset of baseline candidates")
        seen.add((hz, at))
        duration = row["http_ms"]
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
            raise ValueError("http_ms must be finite and nonnegative")
        http.append(duration)
        if not row["baseline"]:
            for mode in MODES:
                active[mode].pop(hz, None)
            continue

        source = interval({"hz": hz, "start_ms": row["source_start_ms"], "end_ms": row["source_end_ms"]})
        if source[1] > at:
            raise ValueError("decision source ends after the decision")
        joint = [window for _, window in overlaps(coverage.get(hz, ()), source, lambda item: item)]
        matches = {label["id"]: label for window in joint
                   for (_, label), _ in overlaps(labels[hz], window, itemgetter(0))}
        nonquiet = [event for event in matches.values() if event["kind"] != "quiet"]
        if nonquiet:
            label = nonquiet[0] if len(nonquiet) == 1 else None
        else:
            label = next(iter(matches.values()), None)
        bucket = classify_alert(label, bool(joint))
        key = (bucket, label["id"] if label else None)
        for mode in MODES:
            if not row[mode]:
                active[mode].pop(hz, None)
                continue
            previous = active[mode].get(hz)
            active[mode][hz] = (at, key)
            if previous and previous[1] == key and at - previous[0] <= gap:
                continue
            if bucket == "detected":
                discoveries[mode].setdefault(label["id"], at - label["start_ms"])
            else:
                modes[mode][bucket] += 1
            audit.append({"mode": mode, "hz": hz, "at_ms": at, "bucket": bucket, "truth_id": key[1]})

    eligible = sum(item["eligible"] for item in events.values() if item["kind"] == "interference")
    output = {}
    for mode, counts in modes.items():
        delays = discoveries[mode]
        for identifier, elapsed_ms in delays.items():
            events[identifier].setdefault("detection_ms", {})[mode] = elapsed_ms
        errors = ("false_alarms", "real_signals_mislabeled", "unknown_alerts", "outside_coverage_alerts")
        indeterminate = [name for name in errors[2:] if counts[name]]
        if not covered_ms:
            indeterminate.append("no_covered_time")
        if any(unlabeled.values()):
            indeterminate.append("incomplete_ground_truth")
        output[mode] = {
            "detected": len(delays),
            "missed_eligible": eligible - len(delays), "recall": len(delays) / eligible if eligible else None,
            **{name: counts[name] for name in errors},
            "false_per_covered_hour": counts["false_alarms"] * 3_600_000 / covered_ms if covered_ms else None,
            "latency": {"n": len(delays), "p95_ms": percentile95(list(delays.values()))},
            "indeterminate_reasons": indeterminate,
        }

    uncovered = Counter(item["uncovered_reason"] for item in events.values() if "uncovered_reason" in item)
    positives = {identifier: item for identifier, item in events.items() if item["kind"] == "interference"}
    cohorts = {
        "all_positive": set(positives),
        "primary_measured": {identifier for identifier, item in positives.items() if item["eligible"]},
    }
    if joint_coverage is not None:
        shared = {identifier for identifier, item in positives.items() if item["both_measured"]}
        cohorts["both_measured"] = shared
        cohorts["both_measured_and_visible"] = {identifier for identifier in shared
                                                if positives[identifier]["dual_visible"] is True}
    return {
        "shift_id": packet["shift_id"], "plan": packet["plan"], "covered_ms": covered_ms,
        "planned_ms": packet.get("planned_ms"), "coverage_by_hz_ms": coverage_by_hz,
        "unlabeled_coverage_by_hz_ms": unlabeled,
        "interference_events": sum(item["kind"] == "interference" for item in events.values()),
        "eligible_interference": eligible, "between_visits": uncovered["between_visits"],
        "usb_gap": uncovered["usb_gap"], "quality_excluded": uncovered["quality_excluded"],
        "queries": {"n": len(http), "p95_http_ms": percentile95(http)},
        "modes": output, "truth_by_id": events, "episodes": audit,
        "recall_populations": {
            mode: {name: recall_result(len(identifiers & discoveries[mode].keys()), len(identifiers))
                   for name, identifiers in cohorts.items()} for mode in MODES
        },
        "shared_coverage_ms": (window_ms(merge(span for windows in joint_coverage.values() for span in windows))
                               if joint_coverage is not None else None),
        "shared_visibility_unknown": sum(item.get("both_measured", False) and item.get("dual_visible") is None
                                         for item in positives.values()),
    }


def recall_result(detected, total):
    return {"detected": detected, "total": total, "recall": detected / total if total else None}


def wilson_95(successes, trials):
    if not trials:
        return None
    ratio = successes / trials
    z = 1.959963984540054
    scale = 1 + z * z / trials
    center = (ratio + z * z / (2 * trials)) / scale
    radius = z * math.sqrt((ratio * (1 - ratio) + z * z / (4 * trials)) / trials) / scale
    return [max(0.0, center - radius), min(1.0, center + radius)]


def summarize_scenes(shifts):
    """Keep shifts independent when estimating the proportion meeting the recall target."""
    groups = defaultdict(list)
    for shift in shifts:
        groups[shift["plan"]].append(shift)
    summary = {}
    for plan, scenes in groups.items():
        summary[plan] = arms = {mode: {} for mode in MODES}
        for mode, panels in arms.items():
            for name in POPULATIONS:
                tallies = [(scene["shift_id"], scene["recall_populations"][mode][name]) for scene in scenes
                           if name in scene["recall_populations"][mode]]
                if not tallies:
                    continue
                detected = sum(row["detected"] for _, row in tallies)
                total = sum(row["total"] for _, row in tallies)
                eligible = [row for _, row in tallies if row["total"]]
                passing = sum(row["detected"] * 10 >= row["total"] * 9 for row in eligible)
                panels[name] = {
                    **recall_result(detected, total), "by_scene": dict(tallies),
                    "scenes_with_denominator": len(eligible), "scenes_meeting_90pct": passing,
                    "scene_pass_95pct_wilson": wilson_95(passing, len(eligible)),
                }
    return summary


def score_operator_trials(rows):
    participants = defaultdict(list)
    for row in rows:
        seconds = row["elapsed_seconds"]
        if row["outcome"] not in OUTCOMES or row["cohort"] not in COHORTS:
            raise ValueError("invalid operator outcome or cohort")
        if type(seconds) not in (int, float) or not 0 < seconds <= OPERATOR_TRIAL_LIMIT_SECONDS:
            raise ValueError(f"operator duration must be positive and no more than {OPERATOR_TRIAL_LIMIT_SECONDS} seconds")
        participants[row["participant"]].append(row)

    cohorts = Counter()
    outcomes = defaultdict(Counter)
    times = defaultdict(list)
    cohort_outcomes = {cohort: defaultdict(Counter) for cohort in sorted(COHORTS)}
    cohort_times = {cohort: defaultdict(list) for cohort in sorted(COHORTS)}
    assignments = Counter()
    novice_pass = 0
    pairs = []
    for operator, trials in sorted(participants.items()):
        if (len(trials) != 2 or {trial["period"] for trial in trials} != {1, 2}
                or {trial["interface"] for trial in trials} != {"current", "prototype"}
                or {trial["case"] for trial in trials} != {"A", "B"}
                or trials[0]["cohort"] != trials[1]["cohort"]):
            raise ValueError("paired trials must include both interfaces and both cases")
        current, prototype = sorted(trials, key=lambda trial: trial["interface"])
        first = min(trials, key=lambda trial: trial["period"])
        cohort = first["cohort"]
        cohorts[cohort] += 1
        assignments[(cohort, first["interface"], first["case"])] += 1
        for trial in trials:
            name, outcome = trial["interface"], trial["outcome"]
            outcomes[name][outcome] += 1
            cohort_outcomes[cohort][name][outcome] += 1
            if outcome == "correct":
                times[name].append(trial["elapsed_seconds"])
                cohort_times[cohort][name].append(trial["elapsed_seconds"])
        ratio = (prototype["elapsed_seconds"] / current["elapsed_seconds"]
                 if all(trial["outcome"] == "correct" for trial in trials) else None)
        novice_pass += int(cohort == "novice" and ratio is not None and ratio <= 0.7)
        pairs.append({"participant": operator, "cohort": cohort, "first_interface": first["interface"],
                      "first_case": first["case"], "prototype_to_current": ratio})

    if cohorts != {"novice": 5, "experienced": 5}:
        raise ValueError("paired trials must include five novice and five experienced operators")
    if len(assignments) != 8 or any(sum(row[key] == value for row in pairs) != 5 for key, value in
                                    (("first_interface", "current"), ("first_case", "A"))):
        raise ValueError("operator assignments must be counterbalanced")
    technical_loss = sum(counter["technical_loss"] for counter in outcomes.values())
    return {
        "pairs_by_cohort": dict(cohorts), "novices_30pct_faster": novice_pass,
        "trial_limit_seconds": OPERATOR_TRIAL_LIMIT_SECONDS,
        "passes_novice_gate": novice_pass >= 4 and not technical_loss,
        **trial_summary(outcomes, times),
        "by_cohort": {cohort: trial_summary(cohort_outcomes[cohort], cohort_times[cohort])
                      for cohort in cohort_outcomes},
        "pairs": pairs,
    }


def trial_summary(outcomes, times):
    return {
        "outcomes_by_interface": {name: dict(counts) for name, counts in outcomes.items()},
        "time_to_correct_seconds": {
            name: {"n": len(times[name]), "median": median(times[name]) if times[name] else None,
                   "p95": percentile95(times[name])} for name in outcomes
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("shifts", "operators"))
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    with args.input.open(encoding="utf-8") as input_file:
        data = json.load(input_file)
    if args.kind == "operators":
        result = score_operator_trials(data)
    else:
        validate_split(data["split"])
        shifts = data["shifts"]
        ids = [shift["shift_id"] for shift in shifts]
        if sorted(ids) != sorted(data["split"]["calibration"] + data["split"]["evaluation"]):
            raise ValueError("shift data must match the predeclared split")
        held_out = set(data["split"]["evaluation"])
        scored = [score_shift(shift) for shift in shifts if shift["shift_id"] in held_out]
        result = {"split": data["split"], "shifts": scored, "by_plan": summarize_scenes(scored)}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
