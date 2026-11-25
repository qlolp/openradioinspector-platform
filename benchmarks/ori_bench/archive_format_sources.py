"""Deterministic synthetic records shaped like the three native acquisition streams."""
from datetime import datetime, timedelta, timezone
import random


SESSION = {
    "id": "storage-fixture", "name": "Synthetic three-instrument archive",
    "created_at": "2026-01-01T00:00:00.123456Z",
    "streams": [
        {"id": stream, "device": "synthetic", "role": role, "level_unit": unit}
        for stream, role, unit in (("tiny", "spectrum_analyzer", "dBm"),
                                  ("rf", "spectrum_analyzer", "dBm"),
                                  ("receiver", "receiver", "s_meter_count"))
    ],
}


def interval(index):
    start = datetime(2026, 1, 1, 0, 0, 0, 123456, timezone.utc) + timedelta(milliseconds=index * 100)
    return {key: value.isoformat().replace("+00:00", "Z") for key, value in
            (("started_at", start), ("ended_at", start + timedelta(milliseconds=80)))}


def sweep(index, stream, rng):
    count, start = (290, 144_000_000) if stream == "tiny" else (112, 15_000_000)
    hz = [start + point * 10_000 for point in range(count)]
    if stream == "tiny":
        levels = [round(rng.uniform(-110, -35), 4) for _ in hz]
        if index == 0:
            levels[:3] = [-0.0, -1.0000000000000002, -5e-324]
        settings = {
            "adapter": "tinysa-serial", "receive_profile": "tinysa-receive-v1",
            "device_identity": {"model": "synthetic-tinySA", "firmware": "fixture"},
            "rbw_hz": 10_000, "rbw_requested_hz": 10_000, "rbw_applied_state": "unknown",
            "device_mode": "input", "device_mode_readback": False, "generator_output": "unknown",
            "generator_output_source": "command_acknowledged_no_physical_readback",
            "generator_output_readback": False, "sequence": index + 1,
            "settings_readback": False, "simulated": True, "hardware_validation": "not_run",
        }
    else:
        levels = [-rng.randrange(70, 221) / 2 for _ in hz]
        settings = {
            "adapter": "rf-explorer-3g-serial", "device_mode": "spectrum_analyzer",
            "receive_profile": "rf-explorer-3g-combo-standard-1.34",
            "device_identity": {"main_model": 3, "expansion_model": 5, "firmware": "01.34"},
            "active_board": "expansion", "active_input": "right", "board_min_hz": start,
            "board_max_hz": 2_700_000_000, "board_max_span_hz": 600_000_000,
            "start_hz": hz[0], "stop_hz": hz[-1], "step_hz": 10_000, "points": count,
            "rbw_hz": 15_000, "amplitude_top_dbm": -10, "amplitude_bottom_dbm": -120,
            "offset_db": 0, "level_encoding": "dBm = offset_db - u8 / 2",
            "detector": "normal", "detector_code": 0, "artifact_kind": "raw_spectrum",
            "settings_source": "device_readback", "settings_readback": True,
            "timing_source": "host_frame_read", "simulated": True,
            "survey": {"start_hz": hz[0], "stop_hz": hz[-1], "step_hz": 10_000,
                       "pass": index + 1, "tile": 1, "tiles": 1, "pass_id": f"pass-{index}"},
        }
    return {"id": f"{stream}-{index:06d}", "session_id": SESSION["id"], "stream_id": stream,
            "interval": interval(index), "level_unit": "dBm", "frequencies_hz": hz,
            "levels": levels, "settings": settings, "fixture_extra": {"ticks": 2**53 + index}}


def observation(index, rng):
    channel = index % 8
    hz = 88_000_000 + channel * 10_000
    level = rng.randrange(1, 192) if index else 0
    raw = f"RX VFA RF0088.{(hz - 88_000_000) // 10:05d} ST010.00 MD0F0 LM{level}1"
    # Exercise the indexed receiver format under the same synthetic qualification
    # used in ori-archive's receiver panorama tests.
    metadata = {
        "adapter": "ardv1-serial", "receiver_profile": "ardv1-monitor-v1",
        "receiver_firmware": "2504A", "scan_plan_key": "synthetic-plan", "scan_strategy_requested": "rf",
        "scope_source": "sequential_receiver_readback", "scan_pass": index // 8 + 1,
        "scan_index": channel, "scan_total": 8, "scan_start_hz": 88_000_000, "scan_stop_hz": 88_070_000,
        "scan_step_hz": 10_000, "settle_s": 0.025, "scan_segment_index": 0,
        "observed_frequency_hz": hz, "requested_frequency_hz": hz, "observed_mode": "FM",
        "requested_mode": "FM", "frequency_readback": True, "frequency_source": "receiver_RX",
        "mode_source": "receiver_RX", "raw_squelch_status": 1, "raw_mode_status": "MD0F0",
        "simulated": False, "raw_receiver_status": raw, "fixture_origin": "authored synthetic transcript",
    }
    return {"id": f"приём-{index:06d}", "session_id": SESSION["id"], "stream_id": "receiver",
            "interval": interval(index), "frequency_hz": hz, "mode": "FM",
            "level": float(level) if level else -0.0, "level_unit": "s_meter_count",
            "squelch_open": True, "metadata": metadata, "fixture_extra": {"ticks": 2**53 + index}}


def batches(cycles):
    rng = random.Random(42)
    for i in range(cycles):
        yield {"kind": "sweeps", "items": [sweep(i, stream, rng) for stream in ("tiny", "rf")]}
        yield {"kind": "observations", "items": [observation(i * 8 + j, rng) for j in range(8)]}
