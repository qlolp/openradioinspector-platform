"""Synthetic full-cardinality evidence, using the actual producer schema and clock units."""

from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from benchmarks.ori_bench.concurrent_proof import reference_config
from benchmarks.ori_bench.ledger import Ledger
from benchmarks.ori_bench.metrics import Histogram
from benchmarks.ori_bench.phase_latency import phase_latency
from benchmarks.ori_bench.source import identifier, scheduled
from tools.release import stand_stability as gate


SHA = "c" * 64
BUILD = "reference-build.json"
OUTER = "reference/report.json"
PRODUCER = "reference/producer/report.json"
RESTORE = "reference/restored/receipt.json"
LEDGER = "reference/producer/offers.sqlite"
DRAWS = "reference/producer/render-events.ndjson"
SECOND = 10**9


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def fixture(root, stand, attempt):
    arm = stand == "linux-arm64"
    host = "a" * 64 if arm else "b" * 64
    machine, platform = ("aarch64", "Linux-6.8-aarch64") if arm else ("AMD64", "Windows-11-AMD64")
    run = f"private-{stand}-{attempt}"
    config = reference_config("http://127.0.0.1:1", root, run, pids={"owned_node_tree": 5000 + attempt})
    begin = 1_790_000_000 + attempt * 3600
    anchor = 100 * SECOND

    def utc(offset):
        return datetime.fromtimestamp(begin + offset, timezone.utc).isoformat().replace("+00:00", "Z")

    write(root / BUILD, dict(source_revision="1" * 40, full_requested=True, smoke_seconds=None,
          diagnostic_only=None, history_profile="paged-history", hardware_tested=False,
          architecture=machine.lower(), os=platform, host_sha256=host, candidate_sha256=SHA,
          web_sha256="d" * 64, browser_sha256=None, run_id=run, series_id="private", exit_code=0, stand_id=stand,
          attempt=attempt, start_utc=utc(0), finish_utc=utc(1930)))
    folder = root / "reference/producer"
    folder.mkdir(parents=True)
    with closing(Ledger(root / LEDGER)) as ledger:
        def offers():
            for us, kind, index in scheduled(config):
                due = anchor + us * 1000
                yield (identifier(config, kind, index), kind, index, due, due, begin * SECOND + us * 1000,
                       due + 1_000_000, 480_000 if kind == "audio" else 0, int(kind == "audio"))

        db = ledger.db
        db.executemany("""INSERT INTO offers(id,kind,idx,due_ns,offered_ns,offered_wall_ns,acknowledged_ns,
                        frames,listed,status,verified,http_status) VALUES(?,?,?,?,?,?,?,?,?,'accepted',1,201)""",
                       offers())
        db.execute("""INSERT INTO rendered SELECT id, client, offered_wall_ns+10000000 FROM offers
                      CROSS JOIN (SELECT '0' AS client UNION ALL SELECT '1' UNION ALL SELECT '2')
                      WHERE kind='sweep'""")
        db.commit()
        counts = ledger.counts()
        with (root / DRAWS).open("wb") as f:
            def emit(**row):
                f.write(json.dumps(row).encode() + b"\n")
            emit(kind="observer_metadata", version=1, clients=3, clock="unix-wall-ns",
                 draw_contract="data-sweep-id-after-draw", host_sha256=host)
            for key, client, stamp in db.execute("SELECT * FROM rendered"):
                emit(kind="render", id=key, client=client, rendered_wall_ns=str(stamp))
            emit(kind="observer_summary", records=54_000, dropped=0, failed=False, queue_dropped_by_client=[0, 0, 0])

    bins = Histogram()
    bins.add(10.0)
    p95 = bins.report()["p95_upper_ms"]
    render = dict(status="passed", clients=3, observed_unique_renders=54_000, expected_renders=54_000,
                  observer_completed=True, committed_to_render_measured=False, observer_dropped=0,
                  target_ms=250, p95_upper_ms=p95, duplicate_markers=0,
                  observer_sha256=hashlib.sha256((root / DRAWS).read_bytes()).hexdigest(),
                  client_coverage=[dict(client=str(i), observed=18_000, missing=0) for i in range(3)])
    passed = dict(status="passed")
    common = dict(report_version=1, errors=[], hardware_tested=False, pi_acceptance_claimed=False,
                  workload=config.public())
    audio = dict(offered_frames=86_400_000, acknowledged_frames=86_400_000, verified_frames=86_400_000,
                 expected_pcm_sha256=gate.pcm_digest(), retained_pcm_sha256=gate.pcm_digest(),
                 listed_segments=180, all_offered_pcm_preserved=True)
    process = dict(root_pid=5000 + attempt, status="measured" if arm else "unmeasured")
    ready = dict(ready=True, session_id=run, project_id="test-project", clients=3)
    write(root / PRODUCER, dict(**common, run_status="completed",
          host=dict(machine=machine, platform=platform, hardware_tested=False),
          resources=dict(process_trees=dict(owned_node_tree=process)), elapsed_seconds=1810.0,
          observer_setup=dict(session_id=run, project_id="test-project", clients=3, readiness=ready),
          producer_diagnostics=dict(queue=dict(enqueued=36_180, rejections=0)),
          observer_completed=True, accelerated_source_time=False, counts=counts, audio=audio,
          production=dict(production_elapsed_seconds=1800.5, scheduled_wall_seconds=1800.0),
          latency=dict(offered_to_render_ms=dict(count=54_000, p95_upper_ms=p95)),
          checks=dict(render_latency=render, complete_delivery=passed,
                      offered_accounting=dict(**passed, all_planned_inputs_offered=True),
                      archive_integrity=dict(**passed, ndjson_sha256=SHA, ndjson_bytes=1000,
                                             source_counts={"sweep": 18_000, "observation": 18_000}))))
    manifest = dict(archive_schema=7, backup_version=1, purpose="private-recovery",
                    counts=dict(sweeps=9000, observations=9000, artifacts=90),
                    archive=dict(sha256=SHA, bytes=1000), artifacts=dict(sha256=SHA))
    restored = dict(**passed, manifest=manifest, new_destination="private-location",
                    physical_carrier_independence="unmeasured")
    write(root / RESTORE, restored)
    export_counts = dict(sweep=9000, observation=9000)
    snapshot = dict(backup=dict(phase="running", started_at=utc(901)),
                    export=dict(phase="streaming", verified_records=2, started_monotonic_ns=1001 * SECOND,
                                source_boundary=18_095, declared_counts=export_counts),
                    qos=dict(registered_work=2, cleanup_failed=False, acquisition_pressure=False))
    overlap = dict(verified_offers_bracket_ns=[anchor, anchor + 17_999 * 100_000_000],
                   before=snapshot, after=snapshot, verified_indices=[8988, 8987],
                   observed_at=utc(903), started_monotonic_ns=1002 * SECOND, finished_monotonic_ns=1003 * SECOND)
    work = dict(**passed, threads_joined=True, errors=[], overlap=overlap, started_at=utc(900), finished_at=utc(955),
                started_monotonic_ns=1000 * SECOND, finished_monotonic_ns=1055 * SECOND,
                backup=dict(phase="completed", error=None, manifest=manifest, started_at=utc(901), finished_at=utc(930)),
                live_export=dict(**passed, phase="completed", source_boundary=18_095, ndjson_sha256=SHA, ndjson_bytes=1000,
                                 all_planned_inputs_claimed=False, source_counts=export_counts, verified_records=18_000,
                                 declared_counts=export_counts, started_monotonic_ns=1001 * SECOND,
                                 finished_monotonic_ns=1040 * SECOND),
                history=dict(kind="cursor_paged_sweep_summaries", pages=202, cursor_pages=201,
                             verified_summaries=2020, started_monotonic_ns=1001 * SECOND,
                             finished_monotonic_ns=1050 * SECOND, last_verified_monotonic_ns=1050 * SECOND))
    phases = phase_latency(root / LEDGER, work, render)
    write(root / OUTER, dict(**common, run_status="passed", successful=True, history_profile="paged-history",
          producer_status=0, producer_report="producer/report.json", actual_30_minute_run_observed=True,
          full_30_minute_reference=True, candidate_sha256=SHA, producer_complete_delivery=passed,
          scientific_worker="not_requested", worker_provenance=None,
          owned_nodes=[dict(epoch=0, joined=True, graceful=True, exit_code=0,
                            ready_monotonic=95.0, stopped_monotonic=1920.0)],
          restore=dict(restored, joined=True), background=work, phase_latency=phases))


class StabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.roots = []
        for stand in ("windows-x64", "linux-arm64"):
            for n in (1, 2):
                root = Path(temp.name) / f"private-{stand}-{n}"
                fixture(root, stand, n)
                cls.roots.append(root)

    def command(self, folders, success=False):
        output = io.StringIO()
        with redirect_stdout(output):
            code = gate.main(folders)
        result = json.loads(output.getvalue())
        self.assertNotIn("private", output.getvalue())
        self.assertNotIn(str(self.roots[0].parent), output.getvalue())
        self.assertEqual(code, 0 if success else 1, result)
        self.assertFalse(result["physical_acceptance"])
        self.assertEqual(result["status"], "passed" if success else "failed")
        return result

    def test_whole_pair_for_each_native_architecture(self):
        result = self.command(self.roots, True)
        self.assertEqual(len(result["runs"]), 4)
        self.assertTrue(all(row["unique_renders"] == 54_000 for row in result["runs"]))

    def test_missing_reordered_and_duplicate_runs(self):
        for folders in (self.roots[:-1], self.roots[::-1], [self.roots[0], *self.roots[:1], *self.roots[2:]]):
            self.command(folders)

    def test_report_contradictions_fail_closed(self):
        for relative, key, value in (
            (BUILD, "host_sha256", SHA), (BUILD, "source_revision", "3" * 40),
            (BUILD, "candidate_sha256", "9" * 64), (BUILD, "web_sha256", SHA), (BUILD, "series_id", "other"),
            (BUILD, "attempt", True), (BUILD, "finish_utc", "2030-01-01T00:00:00Z"),
            (BUILD, "exit_code", 1), (BUILD, "browser_sha256", SHA),
            (BUILD, "full_requested", False), (BUILD, "smoke_seconds", 60), (BUILD, "run_id", "private-new"),
            (OUTER, "workload.pids", {}), (OUTER, "workload.pids.owned_node_tree", False),
            (PRODUCER, "workload.pids", {"owned_node_tree": 2020}),
            (PRODUCER, "workload.pids.owned_node_tree", 5001.0),
            (OUTER, "owned_nodes", []), (OUTER, "owned_nodes.0.forced_cleanup", True),
            (OUTER, "owned_nodes.0.stopped_monotonic", 94.0),
            (OUTER, "owned_nodes.0.ready_monotonic", 101.0),
            (PRODUCER, "elapsed_seconds", 1.0), (PRODUCER, "resources.process_trees.owned_node_tree.root_pid", 9),
            (PRODUCER, "observer_setup.session_id", "foreign"), (PRODUCER, "observer_setup.readiness.ready", False),
            (PRODUCER, "observer_setup.readiness.project_id", "foreign"),
            (PRODUCER, "producer_diagnostics.queue.rejections", 1),
            (OUTER, "phase_latency.phases.all.unacknowledged_sweeps", 1),
            (OUTER, "phase_latency.phases.all.queue_dropped_sweeps", 1),
            (OUTER, "phase_latency.phases.all.clients.2.observed", 17_999),
            (OUTER, "owned_nodes", [dict(epoch=0, joined=True, graceful=False, exit_code=0)]),
            (OUTER, "diagnostic_only", "history"), (OUTER, "actual_30_minute_run_observed", False),
            (PRODUCER, "production.production_elapsed_seconds", 1799.99), (PRODUCER, "workload.speed", 100.0),
            (PRODUCER, "counts.audio.queue_dropped", 1), (PRODUCER, "audio.retained_pcm_sha256", SHA),
            (PRODUCER, "checks.render_latency.observed_unique_renders", 53999),
            (OUTER, "background.overlap.before.export.verified_records", 0),
            (OUTER, "background.overlap.after.export.started_monotonic_ns", 5),
            (OUTER, "background.overlap.before.export.source_boundary", 5),
            (OUTER, "background.overlap.after.export.declared_counts.sweep", 1),
            (OUTER, "background.history.verified_summaries", 2010),
            (OUTER, "background.overlap.finished_monotonic_ns", 1051 * SECOND),
            (OUTER, "background.overlap.verified_indices", [17990, 17989]),
            (PRODUCER, "checks.render_latency.p95_upper_ms", 0.01),
            (OUTER, "background.overlap.after.backup.phase", "completed"),
            (OUTER, "background.overlap.verified_indices", [100, 100]),
            (OUTER, "background.overlap.verified_offers_bracket_ns", [0, 2000]),
            (OUTER, "background.history.cursor_pages", 0), (OUTER, "background.threads_joined", False),
            (OUTER, "background.live_export.verified_records", 10), (OUTER, "restore.joined", False),
            (RESTORE, "manifest.archive.sha256", "a" * 64),
        ):
            with self.subTest(key=key):
                path = self.roots[0] / relative
                raw = path.read_bytes()
                data = json.loads(raw)
                item = data
                *steps, field = key.split(".")
                for step in steps:
                    item = item[int(step) if isinstance(item, list) else step]
                item[field] = value
                try:
                    write(path, data)
                    self.command(self.roots)
                finally:
                    path.write_bytes(raw)

    def test_missing_completion_code_rejected(self):
        path = self.roots[0] / BUILD
        raw = path.read_bytes()
        build = json.loads(raw)
        del build["exit_code"]
        try:
            write(path, build)
            self.assertEqual(self.command(self.roots)["code"], "run_failed")
        finally:
            path.write_bytes(raw)

    def test_same_clock_tick_still_requires_verified_active_page_and_ledger(self):
        root = self.roots[0]
        path = root / OUTER
        raw = path.read_bytes()
        report = json.loads(raw)
        page = report["background"]["overlap"]
        page["finished_monotonic_ns"] = page["started_monotonic_ns"]
        try:
            write(path, report)
            result = gate.check_run(root, gate.build_info(root, "windows-x64", 1))
            self.assertEqual(result["verified_cursor_pages"], 201)
            for key, value, code in (
                ("finished_monotonic_ns", page["started_monotonic_ns"] - 1, "overlap_interval"),
                ("verified_indices", [], "invalid_page"),
                ("verified_indices", [17999], "page_outside_acquisition"),
                ("verified_offers_bracket_ns", [0, 2000], "page_outside_acquisition"),
                ("after", dict(page["after"], backup={"phase": "completed"}), "inactive_overlap"),
                ("before", dict(page["before"], export=dict(page["before"]["export"], source_boundary=7)),
                 "changed_operation"),
            ):
                with self.subTest(key=key, code=code):
                    report["background"]["overlap"] = {**page, key: value}
                    write(path, report)
                    self.assertEqual(self.command(self.roots)["code"], code)
        finally:
            path.write_bytes(raw)

    def test_raw_draw_timestamps_and_sqlite_are_authoritative(self):
        path = self.roots[0] / DRAWS
        original = path.read_bytes()
        try:
            path.write_bytes(original.replace(b'"client": "0"', b'"client": "1"', 1))
            self.command(self.roots)
            path.write_bytes(original.replace(b'"rendered_wall_ns": "', b'"rendered_wall_ns": "0', 1))
            self.command(self.roots)
        finally:
            path.write_bytes(original)

        def update(column, value):
            with closing(sqlite3.connect(self.roots[0] / LEDGER)) as db:
                db.execute(f"UPDATE offers SET {column}=? WHERE kind='audio' AND idx=0", (value,))
                db.commit()

        for column, invalid, valid in (("verified", 0, 1), ("frames", 1, 480_000), ("due_ns", 0, 110 * SECOND)):
            with self.subTest(column=column):
                try:
                    update(column, invalid)
                    self.command(self.roots)
                finally:
                    update(column, valid)
