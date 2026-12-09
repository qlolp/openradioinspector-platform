"""Read-only, bounded evidence for a three-instrument receive-only session."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from heapq import nlargest
import re
from typing import Any
from urllib.parse import quote

from .contracts import (
    DeviceRole, DeviceStream, MonitoringSession, ReceiverObservation, Sweep, TimeInterval,
    ensure_utc, parse_time, to_primitive,
)
from .monitoring.detector import Detector, build_baseline, fingerprint
from .sweep_research import RF_EXPLORER, RF_EXPLORER_PROFILE
from .tinysa_profile import MAX_FREQUENCY_HZ as TINYSA_MAX_HZ
from .tinysa_profile import PROFILE_ID as TINYSA_RECEIVE_PROFILE, matches_identity, validate_receive_settings


WINDOW_LIMIT = 70
DETECTION_WINDOW = 5
MAX_BINS = 65_536
MAX_HZ = 20_000_000_000
MAX_INPUT_BYTES = 4 * 1024 * 1024
BASELINE_MIN_SPAN = timedelta(seconds=60)
BASELINE_SAMPLE_STEP = timedelta(seconds=1.25)
PROFILES = {
    "tinysa-serial": (DeviceRole.SPECTRUM_ANALYZER, "dBm"),
    RF_EXPLORER: (DeviceRole.SPECTRUM_ANALYZER, "dBm"),
    "ardv1-serial": (DeviceRole.RECEIVER, "s_meter_count"),
}
PLANS = ("crosscheck", "coverage_split")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})")
RX_REPLY = re.compile(
    r"RX VFA RF([0-9]{4})\.([0-9]{5}) ST[0-9]{3}\.[0-9]{2} (MD[0-7]F0) LM([0-9]{1,6})([0-3])"
)


class DutyAdapterUnavailable(ValueError):
    """A requested duty plan requires an adapter unavailable in the Python node."""


class DutyEvidenceBusy(RuntimeError):
    """The bounded evidence worker pool is full."""


def validate_session(session: MonitoringSession, *, creating: bool = False) -> str | None:
    if "duty_plan" not in session.metadata:
        return None
    plan = session.metadata["duty_plan"]
    replay = session.metadata.get("replay", False)
    if plan not in PLANS or session.metadata.get("receive_only") is not True or type(replay) is not bool:
        raise ValueError("Three-source duty requires a known duty_plan, receive_only:true, and a Boolean replay flag")
    by_adapter = {stream.settings.get("adapter"): stream for stream in session.streams
                  if isinstance(stream.settings.get("adapter"), str)}
    if len(session.streams) != len(PROFILES) or set(by_adapter) != PROFILES.keys():
        raise ValueError("Three-source duty requires one tinySA, one RF Explorer 3G and one AR-DV1 profile")
    bands = []
    for adapter, (role, unit) in PROFILES.items():
        stream = by_adapter[adapter]
        if (stream.role, stream.level_unit) != (role, unit):
            raise ValueError(f"Duty profile {adapter} requires role {role.value} and original unit {unit}")
        if replay and stream.port is not None:
            raise ValueError("Duty replay streams cannot claim serial ports")
        if role == DeviceRole.RECEIVER:
            tuned = stream.settings.get("frequency_hz")
            if not _hz(tuned) or not 100_000 <= tuned <= 1_300_000_000 or tuned % 10:
                raise ValueError("AR-DV1 duty requires a supported integer Hz tuning point")
        else:
            low, high = stream.settings.get("start_hz"), stream.settings.get("stop_hz")
            if not _hz(low) or not _hz(high) or low >= high:
                raise ValueError(f"Duty profile {adapter} requires explicit increasing start_hz and stop_hz")
            bands.append((low, high))
    if not any(low <= tuned <= high for low, high in bands):
        raise ValueError("AR-DV1 duty frequency must be inside an analyzer band")
    overlap = max(low for low, _ in bands) <= min(high for _, high in bands)
    if (plan == "crosscheck") != overlap:
        raise ValueError("Crosscheck requires overlapping bands and coverage_split requires disjoint bands")
    if creating and not replay:
        raise DutyAdapterUnavailable("Physical three-source duty requires a node with RF Explorer 3G serial support")
    return plan


def _hz(value: Any) -> bool:
    return type(value) is int and 0 < value <= MAX_HZ


def _utc_text(value: datetime) -> str:
    return ensure_utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _wire_interval(interval: TimeInterval) -> dict[str, str]:
    return {"started_at": _utc_text(interval.started_at), "ended_at": _utc_text(interval.ended_at)}


def original_document(source: Sweep | ReceiverObservation) -> dict[str, Any]:
    raw = to_primitive(source)
    raw["interval"] = _wire_interval(source.interval)
    return raw


def baseline_cutoffs(newest_baseline_end: datetime, oldest_start: datetime) -> list[datetime]:
    """A high-cadence source needs older samples for the same 60-second baseline."""
    if newest_baseline_end - oldest_start >= BASELINE_MIN_SPAN:
        return []
    span = WINDOW_LIMIT - DETECTION_WINDOW
    try:
        return [newest_baseline_end - index * BASELINE_SAMPLE_STEP for index in range(span)]
    except OverflowError:
        return []


def latest_memory_sources(
    records: list[Sweep] | list[ReceiverObservation], stream: DeviceStream, at: datetime,
) -> list[Sweep | ReceiverObservation]:
    def scoped():
        return (item for item in records if item.session_id == stream.session_id
                and item.stream_id == stream.id and item.interval.ended_at <= at)

    def order(item):
        return item.interval.ended_at, item.id

    limit = 1 if stream.role is DeviceRole.RECEIVER else WINDOW_LIMIT
    latest = nlargest(limit, scoped(), key=order)
    if len(latest) < WINDOW_LIMIT:
        return latest
    cutoffs = baseline_cutoffs(latest[DETECTION_WINDOW].interval.ended_at, latest[-1].interval.started_at)
    if not cutoffs:
        return latest
    cutoffs.reverse()
    bins = [None] * len(cutoffs)
    for item in scoped():
        i = bisect_left(cutoffs, item.interval.ended_at)
        if i < len(bins) and (bins[i] is None or order(item) > order(bins[i])):
            bins[i] = item
    for i in range(1, len(bins)):
        if bins[i] is None:
            bins[i] = bins[i - 1]
    unique = {item.id: item for item in latest[:DETECTION_WINDOW]}
    for item in reversed(bins):
        if item is not None:
            unique.setdefault(item.id, item)
    return list(unique.values())


def evidence_query(query: dict[str, list[str]], *, now: datetime) -> tuple[datetime, int | None]:
    if query.keys() - {"at", "frequency_hz"} or any(len(values) != 1 for values in query.values()):
        raise ValueError("Duty evidence accepts at and frequency_hz once each")
    at = now
    if "at" in query:
        raw = query["at"][0]
        if not TIMESTAMP.fullmatch(raw):
            raise ValueError("Duty evidence at must be an RFC 3339 timestamp")
        at = parse_time(raw, "at")
    frequency = None
    if "frequency_hz" in query:
        raw = query["frequency_hz"][0]
        if not raw.isascii() or not raw.isdigit() or len(raw) > 20 or not _hz(int(raw)):
            raise ValueError("Duty evidence frequency_hz must be a positive integer number of Hz")
        frequency = int(raw)
    return at, frequency


def verified_rf_explorer_receive(sweep: Sweep) -> bool:
    """RF Explorer Standard 01.34 Normal frame qualification, as in ori-monitoring."""
    settings = sweep.settings
    identity = settings.get("device_identity")
    if not isinstance(identity, dict) or settings.get("generator_output", "off") != "off":
        return False
    facts = {
        "receive_profile": RF_EXPLORER_PROFILE, "device_mode": "spectrum_analyzer",
        "settings_readback": True, "settings_source": "device_readback",
        "timing_source": "host_frame_read", "simulated": False, "detector": "normal",
        "detector_code": 0, "artifact_kind": "raw_spectrum", "points": 112,
        "level_encoding": "dBm = offset_db - u8 / 2",
    }
    if any(type(settings.get(key)) is not type(value) or settings[key] != value for key, value in facts.items()):
        return False
    if (identity.get("firmware"), identity.get("main_model"), identity.get("expansion_model")) != ("01.34", 3, 5):
        return False
    board = settings.get("active_board")
    if board == "main":
        low, high, port = 240_000_000, 960_000_000, "left"
    elif board == "expansion":
        low, high, port = 15_000_000, 2_700_000_000, "right"
    else:
        return False
    if settings.get("active_input") != port:
        return False
    values = [settings.get(key) for key in (
        "start_hz", "stop_hz", "step_hz", "board_min_hz", "board_max_hz", "board_max_span_hz",
        "offset_db", "amplitude_top_dbm", "amplitude_bottom_dbm", "rbw_hz",
    )]
    if any(type(v) is not int for v in values):
        return False
    start, stop, step, board_low, board_high, span, offset, top, bottom, rbw = values
    if (not low <= board_low <= start < stop <= board_high <= high or not 0 < stop - start <= span
            or step <= 0 or start + step * 111 != stop or not 3000 <= rbw <= 600000 or bottom >= top
            or len(sweep.levels) != 112):
        return False
    return (all(hz == start + i * step for i, hz in enumerate(sweep.frequencies_hz))
            and all(0 <= (offset - v) * 2 <= 255 and ((offset - v) * 2).is_integer() for v in sweep.levels))


def verified_tinysa_receive(sweep: Sweep) -> bool:
    """Admit the archived receive acknowledgement supported by the ZS405 profile."""
    settings = sweep.settings
    rbw = settings.get("rbw_hz")
    requested_rbw = settings.get("rbw_requested_hz")
    if (settings.get("simulated") is not False
            or settings.get("receive_profile") != TINYSA_RECEIVE_PROFILE
            or settings.get("settings_source") != "command_acknowledged"
            or settings.get("generator_output_source") != "command_acknowledged"
            or settings.get("generator_output") != "off"
            or settings.get("settings_readback") is not False
            or settings.get("generator_output_readback") is not False
            or settings.get("device_mode", "input") != "input"
            or settings.get("device_mode_readback", False) is not False
            or settings.get("rbw_applied_state") != "unknown"
            or "instrument" in settings
            or type(requested_rbw) is not int or requested_rbw != rbw):
        return False
    try:
        validate_receive_settings(dict(start_hz=sweep.frequencies_hz[0], stop_hz=sweep.frequencies_hz[-1],
                                       points=len(sweep.frequencies_hz), rbw_hz=rbw))
    except ValueError:
        return False
    if "scan_rx_evidence" in settings:
        scan = settings["scan_rx_evidence"]
        if (not isinstance(scan, dict) or scan.get("device_mode") != "input"
                or scan.get("source") != "command_acknowledged" or scan.get("calculation") != "off"
                or type(scan.get("rbw_hz")) is not int or scan["rbw_hz"] != rbw):
            return False
    identity = settings.get("device_identity")
    if not isinstance(identity, dict):
        return False
    info, firmware = identity.get("info"), identity.get("firmware")
    if not isinstance(info, str) or not isinstance(firmware, str) or not matches_identity(info, firmware):
        return False
    qualification = settings.get("measurement_qualification")
    if not isinstance(qualification, dict) or qualification.get("status") != "supported":
        return False
    verified_through = qualification.get("verified_through_hz", TINYSA_MAX_HZ)
    return qualification.get("reason") is None and type(verified_through) is int and verified_through == TINYSA_MAX_HZ


def _eligible_sweep(sweep: Sweep, stream: DeviceStream, replay: bool) -> Sweep | None:
    settings = sweep.settings
    adapter = stream.settings.get("adapter")
    planned_start, planned_stop = (stream.settings.get(key) for key in ("start_hz", "stop_hz"))
    if (settings.get("adapter") != adapter
            or sweep.level_unit != "dBm" or stream.role is not DeviceRole.SPECTRUM_ANALYZER
            or any(settings.get(key) is True for key in ("overload", "incomplete", "stitched"))
            or ("artifact_kind" in settings and settings["artifact_kind"] != "raw_spectrum")
            or len(sweep.levels) > MAX_BINS
            or (type(planned_start) is int and sweep.frequencies_hz[0] < planned_start)
            or (type(planned_stop) is int and sweep.frequencies_hz[-1] > planned_stop)):
        return None
    simulated = settings.get("simulated") is True
    if simulated and not replay and adapter != "tinysa-sim":
        return None
    if adapter == "tinysa-sim":
        return sweep if simulated else None
    if adapter == "tinysa-serial":
        return (sweep if sweep.frequencies_hz[-1] <= TINYSA_MAX_HZ
                and (simulated or verified_tinysa_receive(sweep)) else None)
    if adapter != RF_EXPLORER:
        return None
    if simulated:
        if (settings.get("settings_source") == "synthetic_fixture"
                and settings.get("detector") == "normal"
                and settings.get("artifact_kind") == "raw_spectrum"):
            return replace(sweep, settings={**settings, "adapter": "rf-explorer-synthetic"})
        return None
    if not verified_rf_explorer_receive(sweep):
        return None
    if isinstance(settings.get("survey"), dict):
        survey = {key: value for key, value in settings["survey"].items() if key not in ("pass", "pass_id")}
        return replace(sweep, settings={**settings, "survey": survey})
    return sweep


def _verified_receiver(sample: ReceiverObservation, replay: bool) -> bool:
    metadata = sample.metadata
    observed_hz = metadata.get("observed_frequency_hz")
    if (type(observed_hz) is not int or observed_hz != sample.frequency_hz or sample.level_unit != "s_meter_count"
            or sample.level is None or sample.level < 0 or not sample.level.is_integer()):
        return False
    if metadata.get("simulated") is True:
        return replay
    if (metadata.get("simulated") is not False or metadata.get("adapter") != "ardv1-serial"
            or metadata.get("frequency_readback") is not True or metadata.get("frequency_source") != "receiver_RX"
            or metadata.get("receiver_profile") != "ardv1-monitor-v1" or metadata.get("receiver_firmware") != "2504A"
            or sample.mode != "FM" or metadata.get("observed_mode") != "FM" or metadata.get("mode_source") != "receiver_RX"
            or not 100_000 <= sample.frequency_hz <= 1_300_000_000 or sample.frequency_hz % 10):
        return False
    raw = metadata.get("raw_receiver_status")
    match = RX_REPLY.fullmatch(raw) if isinstance(raw, str) else None
    if match is None:
        return False
    squelch = int(match[5])
    return (int(match[1]) * 1_000_000 + int(match[2]) * 10 == sample.frequency_hz
            and int(match[4]) == sample.level
            and ("raw_mode_status" not in metadata or metadata["raw_mode_status"] == match[3])
            and ("raw_squelch_status" not in metadata or
                 (type(metadata["raw_squelch_status"]) is int and metadata["raw_squelch_status"] == squelch))
            and (not isinstance(sample.squelch_open, bool) or sample.squelch_open == (squelch != 0)))


@dataclass
class SweepAnalysis:
    quality: str
    baseline: dict[str, Any] | None = None
    excess: list[float] | None = None
    thresholds: list[float] | None = None
    candidates: dict[int, str] | None = None
    window_ids: tuple[str, ...] = ()


def _analyze_sweep(sources: list[Sweep], stream: DeviceStream, replay: bool) -> SweepAnalysis:
    head = _eligible_sweep(sources[0], stream, replay)
    if head is None:
        return SweepAnalysis("unqualified")
    try:
        signature = fingerprint(head)
    except (TypeError, ValueError):
        return SweepAnalysis("unqualified")
    comparable = [head]
    for source in sources[1:]:
        next_start = comparable[-1].interval.started_at
        if source.interval.ended_at > next_start or source.interval.started_at >= next_start:
            continue
        sweep = _eligible_sweep(source, stream, replay)
        try:
            matches = sweep is not None and fingerprint(sweep) == signature
        except (TypeError, ValueError):
            matches = False
        if matches:
            comparable.append(sweep)
    window = comparable[:DETECTION_WINDOW][::-1]
    try:
        baseline = build_baseline(comparable[DETECTION_WINDOW:][::-1])
    except ValueError:
        return SweepAnalysis("insufficient_baseline")
    detector = Detector(baseline, dict(margin_db=6, impulse_db=12, confirmations=3,
                                       window_sweeps=DETECTION_WINDOW))
    for sweep in window:
        regions, excess, thresholds = detector.step(sweep)
    return SweepAnalysis("measured", baseline, excess, thresholds,
                         {region["center_frequency_hz"]: region["kind"] for region in regions},
                         tuple(sweep.id for sweep in window))


def _source_href(session_id: str, stream_id: str, kind: str, source_id: str) -> str:
    session_part, stream_part, source_part = (quote(value, safe="") for value in (session_id, stream_id, source_id))
    return f"/api/v1/sessions/{session_part}/streams/{stream_part}/duty-source/{kind}/{source_part}"


def _step_hz(sweep: Sweep) -> int | None:
    grid = sweep.frequencies_hz
    if len(grid) > 1:
        step = grid[1] - grid[0]
        if all(right - left == step for left, right in zip(grid, grid[1:])):
            return step
    return None


def _source(
    stream: DeviceStream, head: Sweep | ReceiverObservation | None,
    analysis: SweepAnalysis | None, at: datetime, frequency: int | None, replay: bool,
) -> dict[str, Any]:
    kind = "observation" if stream.role == DeviceRole.RECEIVER else "sweep"
    row = dict(
        stream_id=stream.id, device=stream.device, role=stream.role.value, level_unit=stream.level_unit,
        source_kind=kind, source_id=None, interval=None, source_href=None, frequency_hz=None, level=None,
        coverage="missing", quality="missing", baseline_p95_dbm=None, mad_db=None, excess_db=None,
        age_seconds=None, step_hz=None, rbw_hz=None, bin_index=None, candidate=False,
        smaller_is_stronger=kind == "observation", simulated=None, baseline_source_ids=[],
        settings_source=None, settings_readback=None, rbw_applied_state=None, physical_profile=None,
        window_source_ids=[], threshold_db=None, region_kind=None, detector_version=None,
    )
    if head is None:
        return row
    age = (at - head.interval.ended_at).total_seconds()
    row.update(source_id=head.id, interval=head.interval, age_seconds=age,
               source_href=_source_href(stream.session_id, stream.id, kind, head.id),
               coverage="unmeasured", quality="unmeasured", level_unit=head.level_unit)
    raw_settings = head.metadata if isinstance(head, ReceiverObservation) else head.settings
    for key in ("simulated", "settings_source", "settings_readback", "rbw_applied_state"):
        row[key] = raw_settings.get(key)
    if isinstance(head, ReceiverObservation):
        if head.frequency_hz != frequency:
            return row
        if not _verified_receiver(head, replay):
            row["quality"] = "unverified_readback"
        else:
            if raw_settings.get("simulated") is False:
                row["physical_profile"] = dict(profile=raw_settings.get("receiver_profile"),
                    firmware=raw_settings.get("receiver_firmware"), mode=head.mode)
            row.update(coverage="measured", quality="stale" if age > 10 else "measured",
                       frequency_hz=head.frequency_hz, level=head.level)
        return row

    if frequency is None:
        return row
    row.update(step_hz=_step_hz(head), rbw_hz=head.settings.get("rbw_hz"))
    index = bisect_left(head.frequencies_hz, frequency)
    if index == len(head.frequencies_hz) or head.frequencies_hz[index] != frequency:
        return row

    if raw_settings.get("simulated") is False and _eligible_sweep(head, stream, replay) is not None:
        firmware = raw_settings.get("device_identity", {}).get("firmware", "").splitlines()
        row["physical_profile"] = dict(profile=raw_settings.get("receive_profile"),
            firmware=firmware[0] if firmware else None, input=raw_settings.get("active_input"),
            detector=raw_settings.get("detector"))
    quality = "stale" if age > 10 else analysis.quality
    kind = (analysis.candidates or {}).get(frequency)
    candidate = quality == "measured" and kind is not None
    row.update(coverage="measured", quality="candidate" if candidate else quality,
               frequency_hz=frequency, level=head.levels[index], bin_index=index, candidate=candidate)
    if analysis.baseline is not None:
        row.update(baseline_p95_dbm=analysis.baseline["p95_dbm"][index], mad_db=analysis.baseline["mad_db"][index],
                   excess_db=analysis.excess[index],
                   threshold_db=analysis.thresholds[index], region_kind=kind,
                   detector_version=analysis.baseline["detector_version"], window_source_ids=analysis.window_ids,
                   baseline_source_ids=[ref["sweep_id"] for ref in analysis.baseline["source_refs"]])
    return row


def build_evidence(
    session: MonitoringSession, at: datetime, frequency: int | None,
    archive: dict[str, list[Sweep | ReceiverObservation]],
) -> dict[str, Any]:
    replay = session.metadata.get("replay") is True
    plan = session.metadata.get("duty_plan")
    heads = {}
    analyses = {}
    for stream in session.streams:
        records = archive[stream.id]
        if not records:
            continue
        head = heads[stream.id] = records[0]
        if isinstance(head, Sweep):
            analyses[stream.id] = _analyze_sweep(records, stream, replay)

    if frequency is None:
        best = None
        for stream in session.streams:
            head = heads.get(stream.id)
            analysis = analyses.get(stream.id)
            if analysis is not None and (at - head.interval.ended_at).total_seconds() <= 10:
                for hz in analysis.candidates or {}:
                    excess = analysis.excess[bisect_left(head.frequencies_hz, hz)]
                    if best is None or excess > best[0]:
                        best = (excess, hz)
        if best is not None:
            frequency = best[1]
        else:
            first = next((head for head in heads.values() if isinstance(head, Sweep)), None)
            if first is not None:
                frequency = first.frequencies_hz[max(range(len(first.levels)), key=first.levels.__getitem__)]
            else:
                frequency = next((head.frequency_hz for head in heads.values()), None)

    rows = [
        _source(stream, heads.get(stream.id), analyses.get(stream.id), at, frequency, replay)
        for stream in session.streams
    ]
    candidates = [row for row in rows if row["candidate"]]
    if candidates:
        classification = "candidate"
        if plan == "crosscheck" and len(candidates) == 2 and candidates[0]["simulated"] == candidates[1]["simulated"]:
            intervals = [row["interval"] for row in candidates]
            gap = max(i.started_at for i in intervals) - min(i.ended_at for i in intervals)
            if gap.total_seconds() <= 2:
                classification = "corroborated_candidate"
    elif any(row["quality"] in ("measured", "insufficient_baseline") for row in rows):
        classification = "observed"
    else:
        classification = "insufficient_evidence"
    timing = None
    if len(rows) == 3 and all(r["coverage"] == "measured" for r in rows):
        intervals = [r["interval"] for r in rows]
        gap = max(x.started_at for x in intervals) - min(x.ended_at for x in intervals)
        tick = timedelta(microseconds=1)
        middles = [x.started_at + ((x.ended_at - x.started_at) // tick // 2) * tick for x in intervals]
        timing = dict(gap_us=max(0, gap // tick), midpoint_spread_us=(max(middles) - min(middles)) // tick)
    for row in rows:
        if row["interval"] is not None:
            row["interval"] = _wire_interval(row["interval"])
    return dict(schema_version=1, session_id=session.id, plan=plan, as_of=_utc_text(at),
                frequency_hz=frequency, classification=classification, sources=rows, alert=False, acquisition_timing=timing)
