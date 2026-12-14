"""Offline synthetic reference gate. Supply WIN1 WIN2 ARM1 ARM2 private run folders.

Reads only the supplied build, producer, overlap and restore evidence. No hardware,
installer, physical display or independent backup-media acceptance is inferred.
"""

from contextlib import closing
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import sys

from benchmarks.ori_bench.config import BenchmarkError
from benchmarks.ori_bench.concurrent_proof import reference_config
from benchmarks.ori_bench.metrics import Histogram
from benchmarks.ori_bench.observe import MAX_OBSERVER_BYTES, records
from benchmarks.ori_bench.paged_history import PAGE_SIZE, active
from benchmarks.ori_bench.phase_latency import _wall_ns
from benchmarks.ori_bench.source import identifier, pcm_chunks
from tools.modernization.api_parity import load_json
from .linux_bench import producer_counts
from .release_artifacts import sha


STANDS = {
    "windows-x64": ("Windows-", ("amd64", "x86_64")),
    "linux-arm64": ("Linux-", ("aarch64", "arm64")),
}
COUNTS = {"sweep": 18_000, "observation": 18_000, "audio": 180}
FRAMES = 86_400_000
RENDERS = 54_000
SECOND = 1_000_000_000


class InvalidEvidence(ValueError):
    """Only constant codes, never evidence text or paths, may leave the verifier."""


def check(ok, code):
    if not ok:
        raise InvalidEvidence(code)


def fields(row, code, **expected):
    for key, value in expected.items():
        check(key in row and type(row[key]) is type(value) and row[key] == value, code)


def positive(value):
    return type(value) is int and value > 0


def file(root, relative, maximum):
    path = root
    for part in relative.split("/"):
        path = path / part
        check(not path.is_symlink(), "linked_evidence")
    check(path.is_file() and 0 < path.stat().st_size <= maximum, "missing_or_oversized_evidence")
    return path


def receipt(root, relative):
    size = 16 << 20
    with file(root, relative, size).open("rb") as handle:
        row = load_json(handle.read(size + 1), size)
    check(isinstance(row, dict), "invalid_report")
    return row


def build_info(root, stand, attempt):
    check(root.is_dir() and not root.is_symlink(), "invalid_directory")
    row = receipt(root, "reference-build.json")
    fields(row, "not_reference_build", stand_id=stand, attempt=attempt, smoke_seconds=None,
           diagnostic_only=None, full_requested=True, history_profile="paged-history", hardware_tested=False)
    check(sha(row["source_revision"], 40) and all(sha(row[k]) for k in
          ("candidate_sha256", "web_sha256", "host_sha256")), "invalid_build_digest")
    prefix, machines = STANDS[stand]
    check(row["os"].startswith(prefix) and row["architecture"].lower() in machines, "wrong_platform")
    check(re.fullmatch("[A-Za-z0-9_-]{1,38}", row["series_id"])
          and row["run_id"] == f"{row['series_id']}-{stand}-{attempt}", "invalid_series")
    fields(row, "run_failed", exit_code=0)
    check(row["browser_sha256"] is None or sha(row["browser_sha256"]), "invalid_browser_digest")
    check(_wall_ns(row["finish_utc"]) - _wall_ns(row["start_utc"]) >= 1800 * SECOND, "short_run")
    return row


@lru_cache(maxsize=1)
def pcm_digest():
    digest = hashlib.sha256()
    for block in pcm_chunks(0, FRAMES):
        digest.update(block)
    return digest.hexdigest()


def check_reports(build, outer, producer):
    fields(outer, "incomplete_reference", report_version=1, run_status="passed", successful=True,
           errors=[], producer_status=0, producer_report="producer/report.json", history_profile="paged-history",
           full_30_minute_reference=True, actual_30_minute_run_observed=True,
           candidate_sha256=build["candidate_sha256"], hardware_tested=False, pi_acceptance_claimed=False,
           scientific_worker="not_requested", worker_provenance=None)
    fields(producer, "incomplete_producer", report_version=1, run_status="completed", errors=[],
           accelerated_source_time=False, observer_completed=True, hardware_tested=False, pi_acceptance_claimed=False)
    check("diagnostic_only" not in outer and "diagnostic_only" not in producer, "diagnostic_run")
    host = producer["host"]
    check(host["hardware_tested"] is False and host["platform"] == build["os"]
          and host["machine"].lower() == build["architecture"].lower(),
          "producer_host_mismatch")
    # concurrent.run binds the OS-assigned process root after readiness.
    # Both platforms record the same PID in the sampler, even when Windows
    # cannot measure process-tree RSS. PID reuse between launches is valid.
    pid = outer["workload"]["pids"]["owned_node_tree"]
    check(positive(pid) and positive(producer["workload"]["pids"]["owned_node_tree"]),
          "invalid_node_pid")
    fields(producer["resources"]["process_trees"]["owned_node_tree"], "invalid_node_pid", root_pid=pid)
    nodes = outer["owned_nodes"]
    check(isinstance(nodes, list) and len(nodes) == 1, "unexpected_node_count")
    fields(nodes[0], "unclean_shutdown", epoch=0, joined=True, graceful=True, exit_code=0)
    check(not nodes[0].get("forced_cleanup") and not nodes[0].get("cleanup_failed"), "unclean_shutdown")
    config = reference_config("http://127.0.0.1:1", Path("."), build["run_id"], pids={"owned_node_tree": pid})
    expected = config.public()
    check(expected["planned_counts"] == COUNTS and expected["planned_audio_frames"] == FRAMES,
          "unsupported_reference_profile")
    for report in (outer, producer):
        workload = report["workload"]
        # The executable path is local. All schedule, queue and clock settings are part of the profile.
        for key, value in expected.items():
            if key != "observer_node":
                check(type(workload[key]) is type(value) and workload[key] == value, "profile_mismatch")
    check(outer["workload"] == producer["workload"], "profile_mismatch")
    production = producer["production"]
    elapsed = production["production_elapsed_seconds"]
    wall = (_wall_ns(build["finish_utc"]) - _wall_ns(build["start_utc"])) / SECOND
    check(production["scheduled_wall_seconds"] == 1800 and type(elapsed) in (int, float)
          and 1800 <= elapsed <= wall, "duration_mismatch")
    ready, stopped = nodes[0]["ready_monotonic"], nodes[0]["stopped_monotonic"]
    runtime = producer["elapsed_seconds"]
    check(all(type(t) in (int, float) and t >= 0 for t in (ready, stopped, runtime))
          and elapsed <= runtime <= stopped - ready, "node_lifetime")
    setup = producer["observer_setup"]
    fields(setup, "observer_setup", session_id=config.run_id, clients=3)
    fields(setup["readiness"], "observer_setup", ready=True, session_id=config.run_id,
           clients=3, project_id=setup["project_id"])
    fields(producer["producer_diagnostics"]["queue"], "producer_queue",
           enqueued=sum(COUNTS.values()), rejections=0)
    checks = producer["checks"]
    fields(checks["complete_delivery"], "delivery_failed", status="passed")
    check(outer["producer_complete_delivery"] == checks["complete_delivery"], "delivery_mismatch")
    fields(checks["offered_accounting"], "accounting_failed", status="passed", all_planned_inputs_offered=True)
    for kind, count in COUNTS.items():
        producer_counts(producer, kind, count)
    archive = checks["archive_integrity"]
    fields(archive, "archive_mismatch", status="passed", source_counts={"sweep": 18_000, "observation": 18_000})
    check(sha(archive["ndjson_sha256"]) and positive(archive["ndjson_bytes"]), "archive_mismatch")
    fields(producer["audio"], "pcm_mismatch", offered_frames=FRAMES, acknowledged_frames=FRAMES,
           verified_frames=FRAMES, listed_segments=180, all_offered_pcm_preserved=True,
           expected_pcm_sha256=pcm_digest(), retained_pcm_sha256=pcm_digest())
    return config


def check_background(root, outer):
    work = outer["background"]
    fields(work, "background_failed", status="passed", errors=[], threads_joined=True)
    history, export, backup = work["history"], work["live_export"], work["backup"]
    fields(history, "history_incomplete", kind="cursor_paged_sweep_summaries")
    pages, cursors, total = history["pages"], history["cursor_pages"], history["verified_summaries"]
    # Each followed cursor proves its preceding page was full (limit + 1 query).
    # A terminal page can be partial, and the scan can restart at the newest row.
    check(all(positive(n) for n in (pages, cursors, total)) and cursors < pages
          and cursors * PAGE_SIZE + (pages - cursors) <= total <= pages * PAGE_SIZE,
          "history_incomplete")
    fields(export, "export_failed", status="passed", phase="completed", all_planned_inputs_claimed=False)
    counts = export["source_counts"]
    check(sha(export["ndjson_sha256"]) and positive(export["ndjson_bytes"]) and positive(export["source_boundary"])
          and set(counts) == {"sweep", "observation"} and export["declared_counts"] == counts
          and all(positive(n) and n <= COUNTS[k] for k, n in counts.items())
          and export["verified_records"] == sum(counts.values()), "export_mismatch")
    fields(backup, "backup_failed", phase="completed", error=None)
    manifest = backup["manifest"]
    fields(manifest, "backup_manifest", archive_schema=7, purpose="private-recovery", backup_version=1)
    check(sha(manifest["archive"]["sha256"]) and positive(manifest["archive"]["bytes"])
          and sha(manifest["artifacts"]["sha256"]), "backup_manifest")
    for name, kind in (("sweeps", "sweep"), ("observations", "observation"), ("artifacts", "audio")):
        value = manifest["counts"][name]
        check(positive(value) and value <= COUNTS[kind], "backup_counts")
    restored = receipt(root, "reference/restored/receipt.json")
    fields(restored, "restore_failed", status="passed", manifest=manifest, physical_carrier_independence="unmeasured")
    check(outer["restore"] == dict(restored, joined=True) and outer["restore"]["joined"] is True,
          "restore_mismatch")

    overlap = work["overlap"]
    before, after = overlap["before"], overlap["after"]
    check(active(before) and active(after)
          and before["export"]["verified_records"] <= after["export"]["verified_records"] <= export["verified_records"],
          "inactive_overlap")
    for snapshot in (before, after):
        check(snapshot["backup"]["started_at"] == backup["started_at"]
              and snapshot["export"]["started_monotonic_ns"] == export["started_monotonic_ns"]
              and snapshot["export"]["source_boundary"] == export["source_boundary"]
              and snapshot["export"]["declared_counts"] == counts,
              "changed_operation")
    start, finish = overlap["started_monotonic_ns"], overlap["finished_monotonic_ns"]
    # PagedHistoryWork.check_production_overlap uses inclusive ticks. A verified
    # cursor response may finish in the same tick on Windows. Both active snapshots,
    # the positive full history interval and the source ledger remain mandatory.
    check(positive(start) and positive(finish) and start <= finish
          and work["started_monotonic_ns"] <= history["started_monotonic_ns"] < start
          and finish <= history["last_verified_monotonic_ns"] == history["finished_monotonic_ns"] <= work["finished_monotonic_ns"]
          and work["started_monotonic_ns"] <= export["started_monotonic_ns"] <= start
          and finish <= export["finished_monotonic_ns"] <= work["finished_monotonic_ns"], "overlap_interval")
    check(_wall_ns(work["started_at"]) <= _wall_ns(backup["started_at"])
          <= _wall_ns(overlap["observed_at"]) <= _wall_ns(work["finished_at"])
          and _wall_ns(backup["started_at"]) < _wall_ns(backup["finished_at"]) <= _wall_ns(work["finished_at"])
          and _wall_ns(backup["finished_at"]) - _wall_ns(work["started_at"]) >= finish - work["started_monotonic_ns"],
          "backup_interval")
    indices = overlap["verified_indices"]
    check(isinstance(indices, list) and 1 <= len(indices) <= PAGE_SIZE
          and all(type(i) is int and 0 <= i < COUNTS["sweep"] for i in indices)
          and indices == sorted(set(indices), reverse=True), "invalid_page")
    return overlap


def ledger(root, build, config, overlap, elapsed, node):
    """Recreate the real-time schedule and bind every observation to its original source ID."""
    path = file(root, "reference/producer/offers.sqlite", 256 << 20)
    for suffix in ("-wal", "-journal"):
        extra = path.with_name(path.name + suffix)
        # The benchmark's final mode=ro phase scan can leave an empty WAL.
        check(not extra.is_symlink() and (not extra.exists() or
              (extra.is_file() and extra.stat().st_size == 0)), "unclosed_ledger")
    first_wall, last_wall = _wall_ns(build["start_utc"]), _wall_ns(build["finish_utc"])
    sweeps, rendered = {}, {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        check(db.execute("PRAGMA application_id").fetchone() == (0x4F524942,)
              and db.execute("PRAGMA user_version").fetchone()[0] in (1, 2)
              and {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
              == {"offers", "rendered"}, "unknown_ledger")
        rows = db.execute("""SELECT kind,idx,id,due_ns,offered_ns,offered_wall_ns,acknowledged_ns,
                             status,http_status,verified,frames,listed FROM offers ORDER BY kind,idx""")
        anchor = None
        for kind in sorted(COUNTS):
            for index in range(COUNTS[kind]):
                row = rows.fetchone()
                check(row is not None, "missing_offer")
                key = identifier(config, kind, index)
                frames = 480_000 if kind == "audio" else 0
                check(row[:3] == (kind, index, key) and row[7:] == ("accepted", 201, 1, frames, int(bool(frames))),
                      "unverified_offer")
                due, offered, wall, ack = row[3:7]
                offset = (index + 1) * 10 * SECOND if frames else index * (SECOND // 10)
                if anchor is None:
                    anchor = due - offset
                check(all(positive(t) for t in (due, offered, wall, ack))
                      and due == anchor + offset and due <= offered <= ack
                      and ack - anchor <= round(elapsed * SECOND) and first_wall <= wall <= last_wall,
                      "offer_timing")
                if kind == "sweep":
                    sweeps[key] = (offered, wall)
        check(rows.fetchone() is None, "extra_offer")
        check(node["ready_monotonic"] <= anchor / SECOND
              and (anchor + round(elapsed * SECOND)) / SECOND <= node["stopped_monotonic"], "node_lifetime")
        first, last = sweeps[identifier(config, "sweep", 0)][0], sweeps[identifier(config, "sweep", 17_999)][0]
        start, end = overlap["started_monotonic_ns"], overlap["finished_monotonic_ns"]
        check(overlap["verified_offers_bracket_ns"] == [first, last] and first <= start <= end <= last
              and all(sweeps[identifier(config, "sweep", i)][0] <= start for i in overlap["verified_indices"]),
              "page_outside_acquisition")
        for key, client, when in db.execute("SELECT id,client,rendered_wall_ns FROM rendered"):
            check(client in ("0", "1", "2") and key in sweeps and (key, client) not in rendered
                  and positive(when) and sweeps[key][1] <= when <= last_wall, "invalid_render_ledger")
            rendered[key, client] = when
    check(len(rendered) == RENDERS, "missing_renders")
    return sweeps, rendered


def check_draws(root, build, outer, producer, sweeps, rendered):
    result = producer["checks"]["render_latency"]
    fields(result, "render_failed", status="passed", clients=3, expected_renders=RENDERS,
           observed_unique_renders=RENDERS, observer_completed=True, observer_dropped=0,
           committed_to_render_measured=False, target_ms=250)
    coverage = result["client_coverage"]
    check(len(coverage) == 3, "client_coverage")
    for i, item in enumerate(coverage):
        fields(item, "client_coverage", client=str(i), observed=18_000, missing=0)
        check(item.get("observer_queue_dropped", 0) == 0, "client_drops")
    path = file(root, "reference/producer/render-events.ndjson", MAX_OBSERVER_BYTES)
    digest, histogram = hashlib.sha256(), Histogram()
    count, summary, seen = 0, None, set()
    last_wall = _wall_ns(build["finish_utc"])
    for n, raw in enumerate(records(path)):
        digest.update(raw)
        row = load_json(raw, 65_536)
        check(summary is None and raw.endswith(b"\n"), "invalid_observer_log")
        if n == 0:
            fields(row, "observer_identity", kind="observer_metadata", version=1, clients=3,
                   clock="unix-wall-ns", draw_contract="data-sweep-id-after-draw", host_sha256=build["host_sha256"])
        elif row["kind"] == "observer_summary":
            fields(row, "observer_summary", records=count, dropped=0, failed=False)
            check(row.get("queue_dropped_by_client", [0, 0, 0]) == [0, 0, 0], "client_drops")
            summary = row
        else:
            check(row["kind"] == "render" and re.fullmatch("[0-9]{1,19}", row["rendered_wall_ns"]),
                  "invalid_render_record")
            pair = (row["id"], row["client"])
            stamp = int(row["rendered_wall_ns"])
            check(pair in rendered and sweeps[pair[0]][1] <= stamp <= last_wall, "foreign_render")
            count += 1
            # Repeated draws are diagnostic. The producer retains the first draw for each pair.
            if pair not in seen:
                check(rendered[pair] == stamp, "render_time_mismatch")
                histogram.add((stamp - sweeps[pair[0]][1]) / 1e6)
                seen.add(pair)
    check(summary is not None and digest.hexdigest() == result["observer_sha256"] and len(seen) == RENDERS
          and count - len(seen) == result["duplicate_markers"], "render_evidence_mismatch")
    p95 = histogram.report()["p95_upper_ms"]
    metric = producer["latency"]["offered_to_render_ms"]
    check(0 <= p95 <= 250 and metric["count"] == RENDERS
          and all(type(value) in (int, float) and math.isclose(value, p95, rel_tol=1e-12)
                  for value in (result["p95_upper_ms"], metric["p95_upper_ms"])), "render_latency")
    phase = outer["phase_latency"]
    fields(phase, "phase_unmeasured", status="measured")
    totals = phase["phases"]["all"]
    fields(totals, "phase_mismatch", sweep_offers=18_000, accepted_acks=18_000,
           observed_renders=RENDERS, missing_renders=0, queue_dropped_sweeps=0,
           unacknowledged_sweeps=0)
    for i in range(3):
        fields(totals["clients"][str(i)], "phase_mismatch", observed=COUNTS["sweep"])
    check(totals["offer_to_render_p95_upper_ms"] == result["p95_upper_ms"], "phase_mismatch")
    return p95


def validate(paths):
    check(len(paths) == 4, "expected_win1_win2_arm1_arm2")
    roots = list(map(Path, paths))
    order = [(stand, attempt) for stand in STANDS for attempt in (1, 2)]
    builds = [build_info(root, stand, attempt) for root, (stand, attempt) in zip(roots, order)]
    check(len({b["source_revision"] for b in builds}) == 1, "mixed_revision")
    check(builds[0]["host_sha256"] != builds[2]["host_sha256"], "same_host")
    for a, b in (builds[:2], builds[2:]):
        check(all(a[key] == b[key] for key in ("host_sha256", "series_id", "candidate_sha256", "web_sha256")),
              "inconsistent_pair")
        check(a["browser_sha256"] == b["browser_sha256"], "browser_mismatch")
        check(a["run_id"] != b["run_id"] and _wall_ns(a["finish_utc"]) <= _wall_ns(b["start_utc"]),
              "repeated_or_overlapping_run")
    return [check_run(root, build) for root, build in zip(roots, builds)]


def check_run(root, build):
    """Verify one run against its checked build. Only validate() decides series stability."""
    outer = receipt(root, "reference/report.json")
    producer = receipt(root, "reference/producer/report.json")
    config = check_reports(build, outer, producer)
    overlap = check_background(root, outer)
    check(_wall_ns(build["start_utc"]) <= _wall_ns(outer["background"]["started_at"])
          < _wall_ns(outer["background"]["finished_at"]) <= _wall_ns(build["finish_utc"]),
          "background_outside_run")
    elapsed = producer["production"]["production_elapsed_seconds"]
    sweeps, renders = ledger(root, build, config, overlap, elapsed, outer["owned_nodes"][0])
    p95 = check_draws(root, build, outer, producer, sweeps, renders)
    return dict(stand_id=build["stand_id"], attempt=build["attempt"], seconds=elapsed,
                   sweeps=COUNTS["sweep"], observations=COUNTS["observation"], pcm_frames=FRAMES,
                   unique_renders=len(renders), offer_to_render_p95_upper_ms=p95,
                   verified_cursor_pages=outer["background"]["history"]["cursor_pages"])


def main(argv=None):
    result = dict(status="failed", scope="synthetic-paged-history", hardware_tested=False,
                  physical_acceptance=False)
    try:
        result.update(runs=validate(sys.argv[1:] if argv is None else argv), status="passed")
    except InvalidEvidence as error:
        result["code"] = str(error)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError,
            RecursionError, sqlite3.Error, BenchmarkError):
        result["code"] = "malformed_or_missing_evidence"
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return int(result["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
