"""Collect native receive-only duty shift evidence from an exclusive local Rust node."""

import argparse
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from http.client import IncompleteRead
import json
import math
from pathlib import Path
from platform import machine, platform
import signal
from threading import Event
from time import monotonic, perf_counter_ns, sleep
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

from radioinspector.archive_export_stream import fetch_archive_ndjson
from radioinspector.archive_ingest import ArchiveIngestClient, ArchiveIngestError
from radioinspector.contracts import ReceiverObservation, Sweep
from radioinspector.sweep_research import _rf_window
from tools.operator_study import merge, percentile95, window_ms
from tools.release.hardware_runs import receiver_identity, valid_id

ROLES = ("tiny", "rf", "ar")
ADAPTERS = dict(zip(ROLES, ("tinysa-serial", "rf-explorer-3g-serial", "ardv1-serial")))
DEVICES = dict(zip(ROLES, ("tinySA Ultra", "RF Explorer 3G Combo", "AR-DV1")))
PLANS = ("crosscheck", "coverage_split")
MIN_SHIFT_SECONDS = 28_800
RECEIVER_HZ = 100_010_000
TINY_RECEIVE_PROFILE = "tinysa-ultra-zs405-receive-v1"
DEFAULT_GAP_SECONDS = 10
EXPORT_BACKOFF_SECONDS = (1, 2, 4, 8)
TRANSIENT_READ_ERRORS = {
    "acquisition_pressure", "archive_export_busy", "archive_query_budget",
    "archive_queue_full", "request_byte_budget", "request_queue_full",
}
HOST_WINDOW_BASIS = {
    "tiny": "host_sweep_request_reply",
    "rf": "host_frame_read",
    "ar": "host_receiver_RX_request_reply",
}
COMPLETED_STATES = {"measured_full_duration", "smoke_measured"}
INSTRUMENT_TIMEOUT = "Instrument operation failed: instrument I/O deadline exceeded"
RESTART_BACKOFF_SECONDS = 30
RESTART_WINDOW_SECONDS = 600
RESTART_MAX_ATTEMPTS = 2
RESTART_DISPATCH_RESERVE_SECONDS = 30


class FieldClient(ArchiveIngestClient):
    def get(self, path):
        return self._request("GET", path)

    def post(self, path, payload):
        return self._request("POST", path, payload)


def require_live(capabilities):
    candidate, features = capabilities["candidate"], capabilities["features"]
    if candidate.get("mode") != "live" or candidate.get("native_connector_enabled") is not True:
        raise ValueError("requires ori-core --mode live --allow-serial")
    required = ("duty_evidence", "explicit_serial_adapters", "serial_port_candidates",
                "session_archive_export_ndjson", "rf_explorer_normal_selection")
    missing = [name for name in required if features.get(name) is not True]
    if missing:
        raise ValueError("native duty core capability missing: " + ", ".join(missing))


def duty_session(identifier, plan, ports):
    if plan not in PLANS:
        raise ValueError("unknown duty plan")
    if (set(ports) != set(ROLES) or any(not value.strip() or value.strip() != value or "://" in value
                                       or any(ord(letter) < 32 for letter in value) for value in ports.values())
            or len({value.casefold() if value.upper().startswith("COM") else value
                    for value in ports.values()}) != len(ROLES)):
        raise ValueError("three distinct explicit serial port names required")
    rf_start = 100_000_000 if plan == "crosscheck" else 101_120_000
    settings = {
        "tiny": {"start_hz": 100_000_000, "stop_hz": 101_110_000, "points": 112, "rbw_hz": 10_000,
                 "receive_profile": TINY_RECEIVE_PROFILE},
        "rf": {"start_hz": rf_start, "stop_hz": rf_start + 1_110_000,
               "baud": 500_000, "survey_step_hz": 10_000, "detector": "normal"},
        "ar": {"frequency_hz": RECEIVER_HZ, "mode": "FM", "receiver_profile": "ardv1-monitor-v1",
               "monitoring_rx_readback": True},
    }
    streams = [
        {"id": f"{identifier}-{role}", "device": DEVICES[role], "port": ports[role],
         "role": "receiver" if role == "ar" else "spectrum_analyzer",
         "level_unit": "s_meter_count" if role == "ar" else "dBm",
         "settings": {**settings[role], "adapter": ADAPTERS[role], "period_s": 1}}
        for role in ROLES
    ]
    return {"id": identifier, "name": f"Physical operator study {plan}",
            "metadata": {"receive_only": True, "duty_plan": plan}, "streams": streams}


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def format_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def watch_frequencies(session):
    rf = next(stream["settings"]["start_hz"] for stream in session["streams"]
              if stream["settings"]["adapter"] == ADAPTERS["rf"])
    return {"tiny": RECEIVER_HZ, "ar": RECEIVER_HZ, "rf": rf + 10_000}


def qualified(role, kind, row, hz):
    try:
        if not isinstance(row, dict) or not all(valid_id(row.get(key)) for key in ("id", "session_id", "stream_id")):
            return False
        receiver = role == "ar"
        metadata = row["metadata" if receiver else "settings"]
        if not isinstance(metadata, dict) or metadata.get("simulated") is not False:
            return False
        if (kind, row["level_unit"], metadata.get("adapter")) != (
                "observation" if receiver else "sweep", "s_meter_count" if receiver else "dBm", ADAPTERS[role]):
            return False
        if receiver:
            observation = ReceiverObservation.from_dict(row)
            if (observation.frequency_hz != hz or type(observation.squelch_open) is not bool
                    or observation.mode != "FM" or metadata.get("receiver_profile") != "ardv1-monitor-v1"
                    or metadata.get("mode_source") != "receiver_RX"):
                return False
            receiver_identity(row, primary=True)
            return metadata.get("raw_mode_status") == metadata["raw_receiver_status"].split(" ")[4]

        sweep = Sweep.from_dict(row)
        if hz not in sweep.frequencies_hz or any(metadata.get(key) is True
                                                 for key in ("overload", "incomplete", "stitched")):
            return False
        if role == "rf":
            if (len(sweep.frequencies_hz) != 112 or metadata.get("step_hz") != 10_000
                    or metadata.get("detector_code") != 0):
                return False
            _rf_window(sweep)
            return True

        # The legacy-monitoring projection emits this receipt after verified
        # identity and an acknowledged receive-mode preparation.
        identity = metadata.get("device_identity")
        measured = metadata.get("measurement_qualification")
        return (
            metadata.get("receive_profile") == TINY_RECEIVE_PROFILE
            and metadata.get("device_mode", "input") == "input"
            and metadata.get("settings_source") == "command_acknowledged"
            and metadata.get("generator_output") == "off"
            and metadata.get("generator_output_source") == "command_acknowledged"
            and metadata.get("generator_output_readback") is False
            and isinstance(identity, dict) and all(isinstance(identity.get(key), str) and identity[key].strip()
                                                   for key in ("info", "firmware"))
            and (measured is None or (isinstance(measured, dict) and measured.get("status") == "supported"))
        )
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return False


def summarize_intervals(intervals, start, stop, permitted_gap):
    union = merge(intervals)
    gaps = [(left, right) for left, right in zip(
        [start, *(end for _, end in union)], [*(begin for begin, _ in union), stop]) if right > left]
    long_gaps = [(left, right) for left, right in gaps if right - left > permitted_gap]
    return {
        "covered_seconds": round(window_ms(union), 6),
        "window_p95_ms": percentile95([round((end - begin) * 1000, 3) for begin, end in intervals]),
        "revisit_p95_ms": percentile95([round((right[0] - left[0]) * 1000, 3)
                                           for left, right in zip(intervals, intervals[1:])]),
        "max_gap_seconds": round(max((end - begin for begin, end in gaps), default=0), 6),
        "long_gap_count": len(long_gaps),
        "long_gaps": [{"started_at": format_time(begin), "ended_at": format_time(end),
                       "seconds": round(end - begin, 6)} for begin, end in long_gaps],
    }


def analyze_archive(records, session, measured_started_at, measured_ended_at, permitted_gap):
    begin, end = timestamp(measured_started_at), timestamp(measured_ended_at)
    if begin >= end:
        raise ValueError("invalid measured interval")
    roles_by_id = {stream["id"]: role for role, stream in zip(ROLES, session["streams"])}
    watch = watch_frequencies(session)
    stats = {role: {"records": 0, "duplicates": 0, "unqualified": 0, "watch_hz": watch[role],
                    "coverage_time_basis": HOST_WINDOW_BASIS[role], "rf_acquisition_dwell_seconds": None}
             for role in ROLES}
    windows = defaultdict(list)
    ids = {role: set() for role in ROLES}
    digests = {role: hashlib.sha256() for role in ROLES}
    for record in records:
        row = record["measurement"]
        stream_id = row.get("stream_id")
        role = roles_by_id.get(stream_id) if isinstance(stream_id, str) else None
        if role is None or row.get("session_id") != session["id"]:
            raise ValueError("source session or stream mismatch")
        current = stats[role]
        current["records"] += 1
        identifier = row.get("id")
        if not valid_id(identifier):
            current["unqualified"] += 1
            continue
        if identifier in ids[role]:
            current["duplicates"] += 1
            continue
        ids[role].add(identifier)
        digests[role].update((identifier + "\n").encode("utf-8"))
        if not qualified(role, record["kind"], row, watch[role]):
            current["unqualified"] += 1
            continue
        start = max(begin, timestamp(row["interval"]["started_at"]))
        stop = min(end, timestamp(row["interval"]["ended_at"]))
        if start < stop:
            windows[role].append((start, stop))

    for role in ROLES:
        intervals = sorted(windows[role])
        stats[role].update(summarize_intervals(intervals, begin, end, permitted_gap))
        stats[role]["qualified_intervals"] = len(intervals)
        stats[role]["ids_sha256"] = digests[role].hexdigest()
    primary = ("tiny",) if session["metadata"]["duty_plan"] == "crosscheck" else ("tiny", "rf")
    covered = merge(window for role in primary for window in windows[role])
    return {"study_coverage_seconds": round(window_ms(covered), 6), "sources": stats,
            "recall": None, "false_per_covered_hour": None,
            "truth_status": "requires_independent_event_annotations",
            "coverage_method": "union_of_qualified_host_observation_windows_at_declared_bins",
            "rf_acquisition_dwell_seconds": None}


def read_records(path):
    with path.open(encoding="utf-8") as source:
        next(source)  # fetch_archive_ndjson has already verified the header and counts.
        for line in source:
            if line.strip():
                yield json.loads(line)


def save_json(path, value):
    with path.open("x", encoding="utf-8") as target:
        json.dump(value, target, ensure_ascii=False, indent=2, allow_nan=False)
        target.write("\n")


def locate_source(session_id, stream_id, kind, identifier):
    return f"/sessions/{session_id}/streams/{stream_id}/duty-source/{kind}/{quote(identifier, safe='')}"


def native_original(client, session, role, stream, source_id):
    kind = "observation" if role == "ar" else "sweep"
    href = locate_source(session["id"], stream, kind, source_id)
    raw = client.get(href)
    if (not isinstance(raw, dict) or raw.get("id") != source_id
            or raw.get("stream_id") != stream or raw.get("session_id") != session["id"]):
        raise ValueError("original source does not match worker")
    if qualified(role, kind, raw, watch_frequencies(session)[role]):
        return {"href": f"/api/v1{href}", "measurement": raw}
    return None


def worker_originals(client, session, workers):
    by_id = {item["stream_id"]: item for item in workers}
    records = {}
    for role, definition in zip(ROLES, session["streams"]):
        stream = definition["id"]
        worker = by_id.get(stream, {})
        source_id = worker.get("last_measurement_id")
        if worker.get("alive") and valid_id(source_id):
            item = native_original(client, session, role, stream, source_id)
            if item is not None:
                records[role] = item
    return records


def worker_timestamp(value):
    if isinstance(value, str) and value.endswith(("Z", "+00:00")):
        try:
            return timestamp(value)
        except (OverflowError, ValueError):
            pass
    return None


@dataclass
class RestartSource:
    role: str
    generation: str
    recent_attempts: list = field(default_factory=list)
    first_seen: float | None = None
    pending: dict | None = None
    blocked: bool = False


class TimedOutRestarts:
    """Authorize at most one native reopen for each confirmed failed generation."""

    def __init__(self, client, session, started_workers, deadline, cancel, emit, *, clock=monotonic, wall_clock=now):
        self.client, self.session = client, session
        self.deadline, self.cancel, self.emit = deadline, cancel, emit
        self.clock, self.wall_clock = clock, wall_clock
        self.attempts = []
        self.sources = {}
        for role, definition in zip(ROLES, session["streams"]):
            stream = definition["id"]
            worker = self.scoped_worker(started_workers, stream, role)
            if (worker and worker.get("alive") is True and worker.get("state") == "running"
                    and worker_timestamp(worker.get("started_at")) is not None):
                self.sources[stream] = RestartSource(role, worker["started_at"])

    def scoped_worker(self, workers, stream, role):
        if not isinstance(workers, list):
            return None
        rows = [worker for worker in workers if isinstance(worker, dict) and worker.get("stream_id") == stream]
        if (len(rows) == 1 and rows[0].get("session_id") == self.session["id"]
                and rows[0].get("adapter") == ADAPTERS[role]):
            return rows[0]
        return None

    @staticmethod
    def terminal_timeout(worker, source):
        if (not worker or worker.get("started_at") != source.generation or worker.get("state") != "error"
                or worker.get("alive") is not False or worker.get("stopping") is True
                or worker.get("last_error") != INSTRUMENT_TIMEOUT
                or type(worker.get("consecutive_errors")) is not int or worker["consecutive_errors"] <= 0
                or type(worker.get("measurements")) is not int or worker["measurements"] <= 0
                or not valid_id(worker.get("last_measurement_id"))):
            return False
        started, last, ended = (worker_timestamp(worker.get(key))
                                 for key in ("started_at", "last_measurement_at", "ended_at"))
        return None not in (started, last, ended) and started <= last <= ended

    def can_dispatch(self):
        return not self.cancel.is_set() and self.deadline - self.clock() >= RESTART_DISPATCH_RESERVE_SECONDS

    def log(self, event, attempt, **fields):
        self.emit({"event": event, "at": self.wall_clock(), "attempt": attempt["attempt"],
                   "stream_id": attempt["stream_id"], **fields})

    def outcome(self, event, attempt, outcome, **fields):
        attempt.update(outcome=outcome, outcome_at=self.wall_clock(), **fields)
        self.log(event, attempt, outcome=outcome, **fields)

    def observe(self, workers):
        for stream, source in self.sources.items():
            if self.cancel.is_set() or self.clock() >= self.deadline:
                return
            if source.blocked:
                continue
            worker = self.scoped_worker(workers, stream, source.role)
            if source.pending is not None:
                if worker is not None:
                    self.verify(stream, source, worker)
                continue
            if not self.terminal_timeout(worker, source):
                source.first_seen = None
                continue
            moment = self.clock()
            if source.first_seen is None:
                source.first_seen = moment
            source.recent_attempts = [previous for previous in source.recent_attempts
                                      if moment - previous < RESTART_WINDOW_SECONDS]
            allowed_at = max(source.first_seen, *source.recent_attempts) if source.recent_attempts else source.first_seen
            if (moment - allowed_at >= RESTART_BACKOFF_SECONDS
                    and len(source.recent_attempts) < RESTART_MAX_ATTEMPTS and self.can_dispatch()):
                self.reopen(stream, source, worker)

    def reopen(self, stream, source, previous_worker):
        identifier = self.session["id"]
        base = f"/sessions/{quote(identifier, safe='')}"
        try:
            session = self.client.get_session(identifier)
            if session.get("id") != identifier or session.get("state") != "running" or not self.can_dispatch():
                return
            worker = self.scoped_worker(self.client.get(f"{base}/workers"), stream, source.role)
        except ArchiveIngestError:
            # No write was dispatched. A later sample can recheck fresh state.
            return
        if (not self.terminal_timeout(worker, source)
                or worker["ended_at"] != previous_worker["ended_at"] or not self.can_dispatch()):
            return

        attempt = {"attempt": len(self.attempts) + 1, "stream_id": stream, "adapter": ADAPTERS[source.role],
                   "trigger": INSTRUMENT_TIMEOUT, "started_at": self.wall_clock(),
                   "terminal_at": worker["ended_at"], "previous_measurement_id": worker["last_measurement_id"],
                   "previous_measurement_at": worker["last_measurement_at"]}
        self.attempts.append(attempt)
        self.log("attempt", attempt, trigger=attempt["trigger"], terminal_at=attempt["terminal_at"],
                 previous_measurement_id=attempt["previous_measurement_id"])
        if not self.can_dispatch():
            self.outcome("start_outcome", attempt, "not_dispatched_before_boundary")
            return
        source.recent_attempts.append(self.clock())
        source.first_seen = None
        try:
            reply = self.client.post(f"{base}/streams/{quote(stream, safe='')}/start", {})
        except (ArchiveIngestError, OSError) as error:
            source.blocked = True
            self.outcome("start_outcome", attempt, "start_failed", error=str(error),
                         error_code=getattr(error, "code", type(error).__name__),
                         http_status=getattr(error, "status", None))
            return

        opened = self.scoped_worker([reply], stream, source.role)
        generation = worker_timestamp(opened.get("started_at")) if opened else None
        if (generation is None or generation <= worker_timestamp(worker["ended_at"])
                or opened.get("alive") is not True or opened.get("state") != "running"):
            source.blocked = True
            self.outcome("start_outcome", attempt, "start_failed",
                         error=(opened or {}).get("last_error") or "new running worker not confirmed")
            return
        source.generation = opened["started_at"]
        source.pending = attempt
        self.outcome("start_outcome", attempt, "awaiting_original", new_worker_started_at=source.generation)

    def verify(self, stream, source, worker):
        attempt = source.pending
        identifier = worker.get("last_measurement_id")
        try:
            if worker.get("started_at") != source.generation or worker.get("alive") is not True:
                raise ValueError(worker.get("last_error") or "replacement ended or changed before original verification")
            count = worker.get("measurements")
            if count == 0 and identifier is None:
                return
            measured_at = worker_timestamp(worker.get("last_measurement_at"))
            if (type(count) is not int or count <= 0 or not valid_id(identifier)
                    or identifier == attempt["previous_measurement_id"]
                    or measured_at is None or measured_at <= worker_timestamp(attempt["previous_measurement_at"])):
                raise ValueError("replacement has no strictly newer original")
            item = native_original(self.client, self.session, source.role, stream, identifier)
            if (item is None or timestamp(item["measurement"]["interval"]["started_at"]) < worker_timestamp(source.generation)
                    or timestamp(item["measurement"]["interval"]["ended_at"]) != measured_at):
                raise ValueError("replacement original did not verify")
        except (ArchiveIngestError, ValueError, KeyError) as error:
            source.blocked = True
            self.outcome("verification", attempt, "original_unverified", error=str(error))
        else:
            self.outcome("verification", attempt, "verified", new_measurement_id=identifier,
                         new_measurement_at=worker["last_measurement_at"])
        source.pending = None

    def finish(self):
        for source in self.sources.values():
            if source.pending is not None:
                self.outcome("verification", source.pending, "unverified_before_boundary")
                source.pending = None


def retry_read(operation, wait):
    for delay in (*EXPORT_BACKOFF_SECONDS, None):
        try:
            return operation()
        except IncompleteRead as error:
            raise ArchiveIngestError("archive transport ended before the complete response",
                                     code="incomplete_stream") from error
        except ArchiveIngestError as error:
            if (error.status != 503 or error.code not in TRANSIENT_READ_ERRORS
                    or delay is None or wait(delay)):
                raise


def export_with_retry(client, session_id, destination, wait=sleep):
    return retry_read(lambda: fetch_archive_ndjson(client, session_id, destination), wait)


def export_evidence(client, session, folder, report, permitted_gap, wait):
    archive = folder / "originals.ndjson"
    try:
        report["archive"] = export_with_retry(client, session["id"], archive, wait)
        report["archive"]["export_bytes"] = archive.stat().st_size
        before = report.get("archive_capacity_before", {}).get("database_bytes")
        after = report.get("archive_capacity_after", {}).get("database_bytes")
        report["archive"]["node_database_growth_bytes"] = (
            after - before if before is not None and after is not None else None
        )
        if "measured_started_at" in report and "measured_ended_at" in report:
            report["coverage"] = analyze_archive(read_records(archive), session, report["measured_started_at"],
                                                 report["measured_ended_at"], permitted_gap)
    except (ArchiveIngestError, OSError, ValueError) as error:
        report["export_error"] = {"message": str(error), "code": getattr(error, "code", type(error).__name__),
                                  "http_status": getattr(error, "status", None)}


def shift_status(report):
    seconds = report["requested_seconds"]
    if report.get("observed_seconds", 0) < seconds or report["failures"]:
        return "incomplete"
    if not report.get("coverage"):
        if report.get("export_error") and report.get("session", {}).get("state") == "stopped":
            return "postprocessing_pending"
        return "incomplete"
    sources = report["coverage"]["sources"]
    if report.get("restart_attempts") or report.get("sample_errors") or any(
            not source["qualified_intervals"] or source["duplicates"] or source["unqualified"] or source["long_gap_count"]
            for source in sources.values()):
        return "measured_with_exceptions"
    return "measured_full_duration" if seconds >= MIN_SHIFT_SECONDS else "smoke_measured"


def observe(client, session, folder, seconds, sample_every, startup_seconds, permitted_gap, cancel,
            *, restart_timed_out=False):
    identifier = session["id"]
    base = f"/sessions/{identifier}"
    report = {"id": identifier, "plan": session["metadata"]["duty_plan"], "requested_seconds": seconds,
              "minimum_full_shift_seconds": MIN_SHIFT_SECONDS, "physical": False, "status": "incomplete",
              "host": {"platform": platform(), "machine": machine()}, "started_at": now(), "failures": [],
              "permitted_gap_seconds": permitted_gap}
    save_json(folder / "session-request.json", session)
    timing = defaultdict(list)
    originals = {}

    try:
        initial_capacity = client.get("/archive/capacity")
        report["archive_capacity_before"] = initial_capacity
        if initial_capacity.get("measurement_writes_blocked") is True:
            raise ValueError("archive is at its configured capacity")
        client.post("/sessions", session)
        client.post(f"{base}/start", {})
        start_workers = client.post(f"{base}/workers/start", {})
        save_json(folder / "start-workers.json", start_workers)
        if len(start_workers) != len(ROLES) or any(worker["state"] == "error" for worker in start_workers):
            raise ValueError("native worker startup failed, see start-workers.json")

        deadline = monotonic() + startup_seconds
        while len(originals) < len(ROLES) and not cancel.is_set():
            workers = client.get(f"{base}/workers")
            originals.update(worker_originals(client, session, workers))
            if len(originals) == len(ROLES) or monotonic() >= deadline:
                break
            cancel.wait(1)
        save_json(folder / "first-originals.json", originals)
        if len(originals) != len(ROLES):
            raise ValueError("all three workers must provide qualified physical original measurements")
        report["physical"] = True

        started = monotonic()
        report["measured_started_at"] = now()
        with ExitStack() as stack:
            samples = stack.enter_context((folder / "samples.ndjson").open("x", encoding="utf-8", buffering=1))
            restarts = None
            if restart_timed_out:
                audit = stack.enter_context(
                    (folder / "restart-attempts.ndjson").open("x", encoding="utf-8", buffering=1)
                )
                restarts = TimedOutRestarts(
                    client, session, start_workers, started + seconds, cancel,
                    lambda entry: audit.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n"),
                    clock=monotonic, wall_clock=now,
                )
                report["restart_attempts"] = restarts.attempts
                stack.callback(restarts.finish)
            while not cancel.is_set():
                sample = {"sampled_at": now(), "elapsed_seconds": monotonic() - started}
                routes = {"workers": f"{base}/workers", "capacity": "/archive/capacity"}
                for hz in sorted(set(watch_frequencies(session).values())):
                    query = urlencode({"frequency_hz": hz})
                    routes[f"evidence_{hz}"] = f"{base}/duty-evidence?{query}"
                for label, route in routes.items():
                    stamp = perf_counter_ns()
                    try:
                        sample[label] = client.get(route)
                    except ArchiveIngestError as error:
                        sample[label] = {"error": error.code, "message": str(error)}
                        report["sample_errors"] = report.get("sample_errors", 0) + 1
                    timing[label].append((perf_counter_ns() - stamp) / 1_000_000)
                samples.write(json.dumps(sample, ensure_ascii=False, allow_nan=False) + "\n")
                if restarts is not None:
                    restarts.observe(sample.get("workers"))
                remaining = seconds - (monotonic() - started)
                if remaining <= 0 or cancel.wait(min(remaining, sample_every)):
                    break
        report["measured_ended_at"] = now()
        report["observed_seconds"] = monotonic() - started
        if cancel.is_set():
            report["failures"].append("operator_interrupted")
    except (ArchiveIngestError, ValueError, OSError, KeyboardInterrupt) as error:
        report["failures"].append(f"{type(error).__name__}: {error}")
    finally:
        # The client chooses the session ID before POST, so a lost response can
        # still be resolved and the known running session can be stopped.
        try:
            session_status = retry_read(lambda: client.get_session(identifier), cancel.wait)
            if session_status["state"] == "running":
                session_status = client.post(f"{base}/stop", {})
            report["session"] = session_status
            report["workers_after"] = retry_read(lambda: client.get(f"{base}/workers"), cancel.wait)
            report["archive_capacity_after"] = retry_read(lambda: client.get("/archive/capacity"), cancel.wait)
            if (session_status["state"] == "running" or
                    any(worker.get("alive") for worker in report["workers_after"])):
                raise RuntimeError("node did not confirm worker cleanup")
        except ArchiveIngestError as error:
            if error.status != 404:
                report["failures"].append(f"cleanup: {error}")
        except RuntimeError as error:
            report["failures"].append(str(error))

    report["api_latency_ms"] = {label: {"n": len(values), "p95": percentile95(values)}
                                for label, values in timing.items()}
    if report.get("session", {}).get("state") == "stopped":
        save_json(folder / "capture-report.json", report)
        export_evidence(client, session, folder, report, permitted_gap, cancel.wait)

    report["status"] = shift_status(report)
    report["closed_at"] = now()
    save_json(folder / "report.json", report)
    return report


def recover(client, captured, output, gap_seconds=None, wait=sleep):
    """Recalculate a saved capture with read-only requests to its original stopped session."""
    finished = captured / "report.json"
    capture = captured / "capture-report.json"
    if not capture.is_file():
        capture = finished
    report = json.loads(capture.read_text(encoding="utf-8"))
    session = json.loads((captured / "session-request.json").read_text(encoding="utf-8"))
    identifier = session["id"]
    plan = session["metadata"]["duty_plan"]
    elapsed = report.get("observed_seconds")
    requested = report.get("requested_seconds")
    if (type(requested) is not int or requested < 1 or type(elapsed) not in (int, float)
            or elapsed <= 0 or not math.isfinite(elapsed)):
        raise ValueError("saved report must identify the measured and planned durations")
    if (not valid_id(identifier) or plan not in PLANS or report.get("physical") is not True
            or report.get("id") != identifier or report.get("plan") != plan):
        raise ValueError("saved report must identify the acquired native session and plan")
    stored = retry_read(lambda: client.get_session(identifier), wait)
    if stored.get("state") != "stopped":
        raise ValueError("recovery requires an already stopped session")
    if (stored.get("id") != identifier or stored["metadata"].get("duty_plan") != plan
            or stored["metadata"].get("receive_only") is not True or stored["metadata"].get("replay") is True
            or {stream["id"] for stream in stored["streams"]} != {stream["id"] for stream in session["streams"]}):
        raise ValueError("saved session does not match the stopped native archive")
    if not (timestamp(stored["started_at"]) <= timestamp(report["measured_started_at"])
            < timestamp(report["measured_ended_at"]) <= timestamp(stored["ended_at"])):
        raise ValueError("saved capture bounds are outside the stopped session")
    permitted_gap = report.get("permitted_gap_seconds", gap_seconds or DEFAULT_GAP_SECONDS)
    if type(permitted_gap) is not int or permitted_gap <= 0 or gap_seconds not in (None, permitted_gap):
        raise ValueError("recovery must reuse the saved positive gap limit")

    output.mkdir(mode=0o700)
    failures = report["failures"]
    report["failures"] = [failure for failure in failures if not failure.startswith("export or analysis:")]
    previous = [failure for failure in failures if failure.startswith("export or analysis:")]
    previous_error = report.pop("export_error", None)
    if capture != finished and finished.is_file():
        # A crash can leave an incomplete final receipt. The capture remains
        # authoritative, while a complete final receipt adds diagnostics.
        try:
            final_receipt = json.loads(finished.read_text(encoding="utf-8"))
            if isinstance(final_receipt, dict) and final_receipt.get("id") == identifier:
                previous_error = final_receipt.get("export_error", previous_error)
        except (OSError, ValueError):
            pass
    if previous_error:
        previous.append(previous_error)
    if previous:
        report["previous_export_errors"] = previous
    report.pop("coverage", None)
    report.pop("archive", None)
    report["session"] = stored
    report["permitted_gap_seconds"] = permitted_gap
    report["recovered_at"] = now()
    export_evidence(client, session, output, report, permitted_gap, wait)
    report["status"] = shift_status(report)
    report["closed_at"] = now()
    save_json(output / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="native loopback ori-core URL, i.e. file from --ready-file")
    parser.add_argument("--tinysa-port")
    parser.add_argument("--rf-explorer-port")
    parser.add_argument("--ardv1-port")
    parser.add_argument("--recover", type=Path, help="capture directory of an already stopped native session")
    parser.add_argument("--output-dir", required=True, type=Path, help="new local evidence directory")
    parser.add_argument("--plan", choices=(*PLANS, "both"), default="both")
    parser.add_argument("--seconds", type=int, default=MIN_SHIFT_SECONDS, help="measured duration per plan; default 28800")
    parser.add_argument("--sample-every", type=int, default=10, help="HTTP observation cadence in seconds")
    parser.add_argument("--restart-timed-out", action="store_true",
                        help="reopen only owned native streams after confirmed terminal I/O timeouts")
    parser.add_argument("--startup-seconds", type=int, default=90, help="time to await first native records")
    parser.add_argument("--gap-seconds", type=int, help="per-source continuity limit in seconds (default 10)")
    args = parser.parse_args()
    url = urlsplit(args.server)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("--server must be HTTP on loopback")
    gap = args.gap_seconds if args.gap_seconds is not None else DEFAULT_GAP_SECONDS
    if min(args.seconds, args.sample_every, args.startup_seconds, gap) < 1:
        parser.error("durations and polling intervals must be positive seconds")
    ports = {"tiny": args.tinysa_port, "rf": args.rf_explorer_port, "ar": args.ardv1_port}
    client = FieldClient(args.server, timeout=30)
    if args.recover is not None:
        if args.restart_timed_out:
            parser.error("--recover does not accept --restart-timed-out")
        if any(port is not None for port in ports.values()):
            parser.error("--recover does not accept serial ports")
        try:
            report = recover(client, args.recover, args.output_dir, args.gap_seconds)
        except (ArchiveIngestError, KeyError, OSError, TypeError, ValueError) as error:
            parser.error(str(error))
        print(f"{report['plan']}: {report['status']}", flush=True)
        return int(report["status"] not in COMPLETED_STATES)
    if any(port is None for port in ports.values()):
        parser.error("a live capture requires all three serial ports")
    plans = PLANS if args.plan == "both" else (args.plan,)
    try:
        sessions = [duty_session(f"field-study-{uuid4().hex}", plan, ports) for plan in plans]
        require_live(client.capabilities())
        available = client.get("/serial-ports")["ports"]
        if any(port not in available for port in ports.values()):
            raise ValueError("one or more requested ports absent from the core's /serial-ports inventory")
        if any(worker["alive"] for worker in client.get("/workers")):
            raise ValueError("use an idle core with exclusive ownership of the three USB serial ports")
    except (ArchiveIngestError, ValueError) as error:
        parser.error(str(error))

    args.output_dir.mkdir(mode=0o700)
    cancel = Event()
    signal.signal(signal.SIGINT, lambda *_: cancel.set())
    signal.signal(signal.SIGTERM, lambda *_: cancel.set())
    all_reports = []
    for session in sessions:
        plan = session["metadata"]["duty_plan"]
        folder = args.output_dir / plan
        folder.mkdir(mode=0o700)
        print(f"{plan}: {session['id']} -> {folder}", flush=True)
        report = observe(client, session, folder, args.seconds, args.sample_every,
                         args.startup_seconds, gap, cancel, restart_timed_out=args.restart_timed_out)
        all_reports.append({"plan": plan, "id": session["id"], "status": report["status"],
                            "physical": report["physical"], "failures": report["failures"]})
        print(f"{plan}: {report['status']}", flush=True)
        if cancel.is_set() or report["status"] == "incomplete":
            break
    save_json(args.output_dir / "run.json", all_reports)
    return int(len(all_reports) != len(plans)
               or any(report["status"] not in COMPLETED_STATES for report in all_reports))


if __name__ == "__main__":
    raise SystemExit(main())
