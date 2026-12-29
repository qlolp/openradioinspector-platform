"""Generate relative-period and mask-period parity evidence from the Python kernels."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from radioinspector.mask_period import build_mask, render_mask
from radioinspector.relative_period import build_relative, render_relative

GRID = [100_000_000 + 20_000 * offset for offset in range(11)]
OTHER = [433_920_000 + 10_000 * offset for offset in range(5)]
FLOOR = [-94.0] * 6 + [-88.0] * 5
MASK = {
    "format": "openradioinspector-spectral-mask",
    "format_version": 1,
    "name": "Lab",
    "frequency_unit": "Hz",
    "level_unit": "dBm",
    "interpolation": "linear_dbm",
    "vertices": [
        {"frequency_hz": 99_000_000, "limit_dbm": -90},
        {"frequency_hz": 100_100_000, "limit_dbm": -85.5},
        {"frequency_hz": 101_000_000, "limit_dbm": -80},
    ],
}


def stamp(second: int) -> str:
    return f"2026-11-11T12:00:{second:02d}Z"


def item(index: int, levels, grid=None, settings=None, stream="analyzer/alpha") -> dict:
    grid = GRID if grid is None else grid
    settings = {"adapter": "synthetic", "rbw_hz": 10_000} if settings is None else settings
    started = stamp(index)
    ended = f"2026-11-11T12:00:{index:02d}.500000Z"
    sweep_id = f"sweep-{index:02d}"
    row = (
        sweep_id,
        "synthetic-session",
        stream,
        started,
        ended,
        json.dumps(grid, separators=(",", ":")),
        json.dumps(levels, separators=(",", ":")),
        "dBm",
        json.dumps(settings, separators=(",", ":"), sort_keys=True),
    )
    digest = hashlib.sha256(
        b"".join(f"{len(text.encode())}:".encode() + text.encode() for text in row)
    ).hexdigest()
    return {
        "id": sweep_id,
        "session_id": "synthetic-session",
        "stream_id": stream,
        "started_at": started,
        "ended_at": ended,
        "frequencies_hz": list(grid),
        "levels": list(levels),
        "settings": settings,
        "sha256": digest,
    }


def raised(levels, indexes, peak):
    out = list(levels)
    for offset in indexes:
        out[offset] = peak
    return out


def cases():
    quiet = [item(index, FLOOR) for index in range(4)]
    signal = []
    for index in range(6):
        levels = FLOOR
        if index in (1, 2):
            levels = raised(FLOOR, (2,), -80.0)
        if index in (3, 4):
            levels = raised(FLOOR, (7, 8), -72.0)
        signal.append(item(index, levels))
    varied = [item(0, FLOOR), item(1, FLOOR, settings={"adapter": "synthetic", "rbw_hz": 20_000})]
    changed = signal[:3] + [item(3, [-90.0] * 5, grid=OTHER)]
    edges = [item(2, FLOOR), item(3, raised(FLOOR, (4, 5), -70.0))]
    short = [item(0, [-90.0, -89.0], grid=[100_000_000, 100_020_000])]
    outside = [item(0, [-90.0] * 5, grid=OTHER)]
    halfway_mask = {
        **MASK,
        "name": "Halfway",
        "vertices": [
            {"frequency_hz": 99_000_000, "limit_dbm": -80.1234565},
            {"frequency_hz": 101_000_000, "limit_dbm": -80.1234565},
        ],
    }
    halfway = [
        item(0, [0.0] * 11),
        item(1, [0.0000003] * 11),
    ]
    return [
        {"name": "relative-quiet", "kind": "relative", "items": quiet, "window_points": 5, "margin_db": 6.0},
        {"name": "relative-signals", "kind": "relative", "items": signal, "window_points": 5, "margin_db": 6.0,
         "start": "2026-11-11T11:59:00Z", "until": "2026-11-11T12:01:00Z"},
        {"name": "relative-varied-settings", "kind": "relative", "items": varied, "window_points": 21, "margin_db": 3.5},
        {"name": "relative-changed-grid", "kind": "relative", "items": changed, "window_points": 5, "margin_db": 6.0},
        {"name": "relative-short-sweep", "kind": "relative", "items": short, "window_points": 5, "margin_db": 6.0,
         "error": True},
        {"name": "mask-signals", "kind": "mask", "items": signal, "mask": MASK},
        {"name": "mask-edges", "kind": "mask", "items": edges, "mask": MASK,
         "start": "2026-11-11T11:59:00Z", "until": "2026-11-11T12:01:00Z"},
        {"name": "mask-outside", "kind": "mask", "items": outside, "mask": MASK, "error": True},
        {"name": "mask-halfway-rounding", "kind": "mask", "items": halfway, "mask": halfway_mask},
    ]


def python_items(entries):
    built = []
    for entry in entries:
        built.append({
            "id": entry["id"],
            "session_id": entry["session_id"],
            "stream_id": entry["stream_id"],
            "interval": {"started_at": entry["started_at"], "ended_at": entry["ended_at"]},
            "frequencies_hz": entry["frequencies_hz"],
            "levels": entry["levels"],
            "level_unit": "dBm",
            "settings": entry["settings"],
            "sha256": bytes.fromhex(entry["sha256"]),
        })
    return built


def main() -> None:
    output = []
    for case in cases():
        record = {"name": case["name"], "kind": case["kind"], "input": {
            "items": case["items"],
            "start": case.get("start"),
            "until": case.get("until"),
            "boundary": 4,
        }}
        items = python_items(case["items"])
        try:
            if case["kind"] == "relative":
                record["input"]["window_points"] = case["window_points"]
                record["input"]["margin_db"] = case["margin_db"]
                result = build_relative(
                    items, window_points=case["window_points"], margin_db=case["margin_db"],
                    start=case.get("start"), until=case.get("until"), boundary=4,
                )
                record["result"] = result
                record["report"] = render_relative(result)
            else:
                record["input"]["mask"] = case["mask"]
                result = build_mask(
                    items, case["mask"], start=case.get("start"), until=case.get("until"), boundary=4,
                )
                record["result"] = result
                record["report"] = render_mask(result, case["mask"])
            if case.get("error"):
                raise SystemExit(f"{case['name']}: expected refusal")
        except ValueError as exc:
            if not case.get("error"):
                raise
            record["error"] = str(exc)
        output.append(record)
    target = ROOT / "contracts/fixtures/monitoring-exceedance-v1.json"
    target.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(target)


if __name__ == "__main__":
    main()
