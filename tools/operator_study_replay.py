"""Build labeled synthetic shifts and replay them through the real ORI archive API."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from random import Random
from time import perf_counter_ns
from urllib.parse import quote, urlencode, urlsplit

from radioinspector.archive_ingest import ARCHIVE_FORMAT, ArchiveIngestClient, import_archive, parse_archive_document
from tools.operator_study import intersects, score_shift, validate_split

PLANS = ("crosscheck", "coverage_split")
SHIFTS = {
    "cal-crosscheck": ("crosscheck", 0),
    "cal-coverage-split": ("coverage_split", 1),
    "eval-crosscheck-a": ("crosscheck", 2),
    "eval-crosscheck-b": ("crosscheck", 3),
    "eval-coverage-split-a": ("coverage_split", 4),
    "eval-coverage-split-b": ("coverage_split", 5),
}
CONFIRMATION = {f"confirmation-crosscheck-{scene:02}": ("crosscheck", 10 + scene)
                for scene in range(1, 9)}
FRAME_PERIOD = 3_000
DWELL = 2_400
BURN_IN = 78_000
STOP = 213_000


class StudyClient(ArchiveIngestClient):
    """Use the ingest client's HTTP envelope, limits, and error handling."""

    def create_session(self, payload):
        return self._request("POST", "/sessions", payload)

    def start_session(self, session_id):
        return self._request("POST", f"/sessions/{quote(session_id, safe='')}/start", {})

    def stop_session(self, session_id):
        return self._request("POST", f"/sessions/{quote(session_id, safe='')}/stop", {})

    def measurements(self, session_id, collection):
        return self._request("GET", f"/sessions/{quote(session_id, safe='')}/{collection}?limit=200")

    def evidence(self, session_id, at, hz):
        query = urlencode({"at": at, "frequency_hz": hz})
        return self._request("GET", f"/sessions/{quote(session_id, safe='')}/duty-evidence?{query}")


def split(cohort="original"):
    if cohort not in ("original", "confirmation"):
        raise ValueError("unknown replay cohort")
    return {"calibration": [key for key in SHIFTS if key.startswith("cal-")],
            "evaluation": ([key for key in SHIFTS if key.startswith("eval-")]
                           if cohort == "original" else list(CONFIRMATION))}


def utc(epoch, milliseconds):
    return (epoch + timedelta(milliseconds=milliseconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def milliseconds(epoch, timestamp):
    instant = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return (instant - epoch) // timedelta(milliseconds=1)


def source_payload(role, grid, target, identifier):
    device, adapter = {
        "tiny": ("tinySA Ultra", "tinysa-serial"),
        "rf": ("RF Explorer 3G Combo", "rf-explorer-3g-serial"),
        "ar": ("AR-DV1", "ardv1-serial"),
    }[role]
    settings = ({"frequency_hz": target, "mode": "FM"} if role == "ar" else
                {"start_hz": grid[0], "stop_hz": grid[-1], "points": len(grid), "rbw_hz": 10000})
    return {"id": f"{identifier}-{role}", "device": device,
            "role": "receiver" if role == "ar" else "spectrum_analyzer",
            "level_unit": "s_meter_count" if role == "ar" else "dBm",
            "settings": {**settings, "adapter": adapter}}


def truth_events(grid, variant):
    alternate = variant % 2 == 1
    timing_shift = FRAME_PERIOD if alternate else 0
    return [
        ("weak", "interference", grid[2], 96_000 + timing_shift, 107_500 + timing_shift, 8, None),
        ("between-visits", "interference", grid[2], 113_700, 113_950, 18, "between_visits"),
        ("short", "interference", grid[5], 117_600, 117_850, 18, None),
        ("single-source-artifact", "artifact", grid[2], 123_500, 124_800, 20, None),
        ("known-carrier", "known", grid[4], 130_000 + timing_shift, 140_500 + timing_shift, 17, None),
        ("floor-drift", "artifact", grid[2], 145_000, 153_500, 7, None),
        ("edge", "interference", grid[-1] if alternate else grid[0], 156_000, 162_000, 18, None),
        ("usb-gap", "interference", grid[2], 178_000, 179_000, 20, "usb_gap"),
        ("overload-hint", "interference", grid[5], 193_000, 193_800, 25, "quality_excluded"),
        ("window-stitch", "interference", grid[4], 196_000, 196_700, 13, "quality_excluded"),
        ("isolated-rf", "interference", grid[2], 203_000, 208_000, 16, None),
    ]


def vary_events(cases, random):
    for name, kind, hz, start, end, amplitude, reason in cases:
        offset = random.randint(-300, 300) if kind == "interference" and reason is None else 0
        if name == "weak":
            amplitude = round(random.uniform(7.5, 11.5), 2)
        yield name, kind, hz, start + offset, end + offset, amplitude, reason


def build_shift(identifier):
    confirmation = identifier in CONFIRMATION
    plan, variant = (CONFIRMATION if confirmation else SHIFTS)[identifier]
    month = 10 if confirmation else 11
    day = 1 if confirmation else 20
    epoch = datetime(2026, month, day, 12, tzinfo=timezone.utc) + timedelta(days=variant)
    grid = [120_000_000 + variant * 2_000_000 + i * 100_000 for i in range(8)]
    grids = {"tiny": grid, "rf": grid} if plan == "crosscheck" else {"tiny": grid[:4], "rf": grid[4:]}
    cases = truth_events(grid, variant)
    if confirmation:
        cases = list(vary_events(cases, Random(f"ori-duty-independent-v1:scene:{identifier}")))
    target = grid[2]
    primary = {hz: "tiny" if hz in grids["tiny"] else "rf" for hz in grid}
    streams = {role: source_payload(role, grids.get(role), target, identifier) for role in ("tiny", "rf", "ar")}
    labels = [
        dict(id=name, kind=kind, hz=hz, start_ms=start, end_ms=end, scenario=name,
             **({"uncovered_reason": reason} if reason else {}))
        for name, kind, hz, start, end, _, reason in cases
    ]
    for label in labels:
        if label["kind"] == "interference":
            label["visible_on"] = ([primary[label["hz"]]] if label["id"] == "isolated-rf" else
                                   [role for role in grids if label["hz"] in grids[role]])

    # All other selected-channel periods are independently labeled quiet. Instrument
    # intervals are constructed below and determine how much of each label was observable.
    for hz in grid:
        boundaries = [BURN_IN, *(time for row in labels if row["hz"] == hz
                                  for time in (row["start_ms"], row["end_ms"])), STOP]
        for start, end in zip(boundaries[::2], boundaries[1::2]):
            labels.append(dict(id=f"quiet-{hz}-{start}", kind="quiet", hz=hz, start_ms=start, end_ms=end))

    sweeps = []
    coverage = []
    coverage_by_source = {role: [] for role in grids}
    for role, frequencies in grids.items():
        noise = Random(f"ori-duty-independent-v1:source:{identifier}:{role}") if confirmation else None
        floor = noise.uniform(-103, -97) if noise else -100
        for frame, start in enumerate(range(0, STOP, FRAME_PERIOD)):
            if role == "tiny" and 168_000 <= start < 192_000:
                continue
            begin = start + (250 if role == "rf" else 0)
            end = begin + DWELL
            quality_flags = {192_000: {"overload": True}, 195_000: {"stitched": True}}.get(start, {})
            levels = ([round(floor + noise.uniform(-0.5, 0.5), 3) for _ in frequencies]
                      if noise else [-100] * len(frequencies))
            for name, _, hz, event_start, event_end, amplitude, _ in cases:
                if not intersects((event_start, event_end), (begin, end)):
                    continue
                if name in ("single-source-artifact", "isolated-rf") and role != primary[hz]:
                    continue
                if name == "floor-drift":
                    # Model a raised floor over multiple bins plus a local maximum.
                    levels = [level + 4 for level in levels]
                    if hz in frequencies:
                        levels[frequencies.index(hz)] += amplitude - 4
                elif hz in frequencies:
                    levels[frequencies.index(hz)] += amplitude
            for hz in frequencies:
                if begin >= BURN_IN and not quality_flags:
                    sampled = dict(hz=hz, start_ms=begin, end_ms=end)
                    coverage_by_source[role].append(sampled)
                    if role == primary[hz]:
                        coverage.append(sampled)
            settings = {**streams[role]["settings"],
                        "simulated": True, "artifact_kind": "raw_spectrum", "detector": "normal",
                        "settings_source": "synthetic_fixture", **quality_flags}
            sweeps.append({"id": f"{identifier}-{role}-{frame:03}", "stream_id": streams[role]["id"],
                           "interval": {"started_at": utc(epoch, begin), "ended_at": utc(epoch, end)},
                           "frequencies_hz": frequencies, "levels": levels, "level_unit": "dBm",
                           "settings": settings})
    observations = [
        {"id": f"{identifier}-ar-{number:03}", "stream_id": streams["ar"]["id"],
         "interval": {"started_at": utc(epoch, start), "ended_at": utc(epoch, start + 100)},
         "frequency_hz": target, "level": level, "level_unit": "s_meter_count", "mode": "FM",
         "squelch_open": level == 37, "metadata": {"simulated": True, "requested_frequency_hz": target,
                                                     "observed_frequency_hz": target}}
        for number, (start, level) in enumerate(((93_000, 2), (104_000, 37)))
    ]
    return {
        "epoch": epoch, "grid": grid, "primary": primary, "streams": streams,
        "session": {"name": f"ORI synthetic duty study {identifier}", "streams": list(streams.values()),
                    "metadata": {"duty_plan": plan, "receive_only": True, "replay": True}},
        "archive": {"format": ARCHIVE_FORMAT, "format_version": 1, "sweeps": sweeps, "observations": observations},
        "packet": {"shift_id": identifier, "plan": plan, "coverage": coverage,
                   "coverage_by_source": coverage_by_source, "truth": labels,
                   "rows": [], "episode_gap_ms": FRAME_PERIOD, "planned_ms": STOP - BURN_IN,
                   "epoch_utc": utc(epoch, 0)},
    }


def ingest(client, shift):
    session = client.create_session(shift["session"])
    identifier = session["id"]
    client.start_session(identifier)
    try:
        document = parse_archive_document(shift["archive"], identifier)
        imported = import_archive(client, document, identifier)
    finally:
        client.stop_session(identifier)
    return {"session_id": identifier, "import": imported}


def capture(client, fixture, session_id):
    epoch = fixture["epoch"]
    evidence = []
    for start in range(BURN_IN, STOP, FRAME_PERIOD):
        at = start + 2_700
        for hz in fixture["grid"]:
            clock = perf_counter_ns()
            result = client.evidence(session_id, utc(epoch, at), hz)
            http_ms = (perf_counter_ns() - clock) / 1_000_000
            if (result["schema_version"] != 1 or result["session_id"] != session_id
                    or result["frequency_hz"] != hz or result["plan"] != fixture["packet"]["plan"]
                    or milliseconds(epoch, result["as_of"]) != at or result["alert"] is not False):
                raise ValueError("unexpected response from duty-evidence")
            primary = fixture["streams"][fixture["primary"][hz]]["id"]
            source = next(item for item in result["sources"] if item["stream_id"] == primary)
            baseline = source["candidate"]
            fusion = result["classification"] == "corroborated_candidate" and baseline
            row = {"hz": hz, "at_ms": at, "baseline": baseline, "corroborated": fusion,
                   "http_ms": http_ms, "classification": result["classification"]}
            if baseline:
                row.update(source_start_ms=milliseconds(epoch, source["interval"]["started_at"]),
                           source_end_ms=milliseconds(epoch, source["interval"]["ended_at"]))
            evidence.append({"response": result, "row": row})
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="private loopback ORI core with the duty-evidence endpoint")
    parser.add_argument("--output-dir", required=True, type=Path, help="new local evidence directory")
    parser.add_argument("--cohort", choices=("original", "confirmation"), default="original")
    args = parser.parse_args()
    if urlsplit(args.server).hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("--server must be loopback")
    client = StudyClient(args.server)
    manifest = split(args.cohort)
    validate_split(manifest)
    args.output_dir.mkdir()
    shifts = []
    for identifier in manifest["calibration"] + manifest["evaluation"]:
        fixture = build_shift(identifier)
        folder = args.output_dir / identifier
        folder.mkdir()
        for name in ("session", "archive", "packet"):
            write_json(folder, name, fixture[name])
        receipt = ingest(client, fixture)
        write_json(folder, "import", receipt)
        evidence = capture(client, fixture, receipt["session_id"])
        write_json(folder, "evidence", evidence)
        off_grid = fixture["grid"][3] + (fixture["grid"][4] - fixture["grid"][3]) // 2
        probe_at = utc(fixture["epoch"], 161_700)
        gap_probe = client.evidence(receipt["session_id"], probe_at, off_grid)
        if (gap_probe["classification"] != "insufficient_evidence"
                or any(row["coverage"] == "measured" for row in gap_probe["sources"])):
            raise ValueError("unmeasured band-gap or between-bin frequency was reported as measured")
        write_json(folder, "off-grid-probe", gap_probe)
        packet = fixture["packet"]
        packet["rows"] = [sample["row"] for sample in evidence]
        shifts.append(packet)
        write_json(folder, "score", score_shift(packet))
    write_json(args.output_dir, "shifts", {"split": manifest, "shifts": shifts})


def write_json(folder, name, data):
    (folder / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
