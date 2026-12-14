"""Real schema-6/7 writes, UTC boundary selection and independently restored cold files."""
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import archive_history as history
from radioinspector.contracts import MonitoringSession, ReceiverObservation, SessionEvent, Sweep, TimeInterval, parse_time, to_primitive
from radioinspector.history_segment import verify_segment
from radioinspector.recovery_backup import create_backup, _digest, _readonly
from radioinspector.session_store import SQLiteSessionStore


DAY = "2025-02-10"
SWEEP = "sweep-e\u0301/雪"


def fixture(folder, *, compact=True, stopped=True, level=-0.0, encoding="UTF-8"):
    path = folder / "live.sqlite"
    with closing(sqlite3.connect(path)) as db:
        assert encoding in ("UTF-8", "UTF-16le", "UTF-16be")
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.execute("CREATE TABLE encoding_seed(x)")
        db.execute("DROP TABLE encoding_seed")
    session = MonitoringSession.from_dict({
        "id": "session", "name": "measurement", "created_at": DAY + "T21:00:00Z", "streams": [
            {"id": "spectrum", "role": "spectrum_analyzer", "device": "synthetic", "level_unit": "dBm"},
            {"id": "receiver", "role": "receiver", "device": "synthetic", "level_unit": "s_meter_count"}]})
    session.start(parse_time(DAY + "T23:00:00Z"))
    midnight = TimeInterval(parse_time(DAY + "T23:59:59.999999Z"), parse_time("2025-02-11T00:00:00.000001Z"))
    with closing(SQLiteSessionStore(str(path), compact_sweep_events=compact)) as store:
        store.save_session(session)
        one = Sweep(session.id, "spectrum", midnight, (96_000_000, 96_000_100), (-0.0, -85.00000000000001), "dBm",
                    id=SWEEP, settings={"calibration": "e\u0301", "large_int": 2**62 + 1})
        next_day = Sweep(session.id, "spectrum", TimeInterval(midnight.ended_at, midnight.ended_at),
                         one.frequencies_hz, one.levels, "dBm", id="next-utc-day")
        for seq, sweep in enumerate((one, next_day), 1):
            store.record_sweep(sweep, event=SessionEvent(seq, "sweep.received", sweep.interval.ended_at,
                                                        session.id, {"sweep": to_primitive(sweep)}))
        observation = ReceiverObservation(session.id, "receiver", midnight, 96_000_100, "FM",
                                          id="receiver-0", level=level, metadata={"exact": "値"})
        store.record_observation(observation)
        # Offset spelling and sub-millisecond UTC ordering from historical files.
        with store._connection:
            store._connection.execute("UPDATE observations SET started_at=?,ended_at=? WHERE id=?",
                                      ("2025-02-11T01:59:59.999999+02:00", "2025-02-10T19:00:00.000001-05:00",
                                       observation.id))
        audio = b"RIFF" + bytes(range(256)) * 125
        store.save_instrument_artifact({"id": "audio", "session_id": session.id, "stream_id": "receiver",
            "schema_version": 1, "kind": "audio", "mime_type": "audio/wav", "filename": "field.wav",
            "sha256": hashlib.sha256(audio).hexdigest(), "created_at": "2025-02-10T22:00:01Z",
            "payload": audio, "metadata": {"local": "α"}})
        if stopped:
            session.stop(parse_time("2025-02-11T01:00:00Z"))
            store.save_session(session)
        bundle = folder / "recovery"
        manifest = create_backup(path, bundle)
    return bundle, manifest


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ori-history-tests-")
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.catalog = self.folder / "catalog.sqlite"
        self.volume = self.folder / "local"
        self.other = self.folder / "offsite"
        for root, label in ((self.volume, "Archive disk"), (self.other, "Offline library")):
            root.mkdir()
            history.init_volume(root, label)

    def close(self, bundle, day=DAY):
        return history.close_day(self.catalog, bundle, day, self.volume)

    def test_original_columns_offsets_precision_and_private_watermarks_for_both_versions(self):
        for version, encoding in ((6, "UTF-16le"), (7, "UTF-16be")):
            with self.subTest(version=version, encoding=encoding):
                folder = self.folder / str(version)
                folder.mkdir()
                bundle, manifest = fixture(folder, compact=version == 7, encoding=encoding)
                with closing(_readonly(folder / "live.sqlite")) as source, closing(_readonly(bundle / "archive.sqlite")) as backup:
                    self.assertEqual(source.execute("PRAGMA encoding").fetchone()[0], encoding)
                    self.assertEqual(backup.execute("PRAGMA encoding").fetchone()[0], encoding)
                result = self.close(bundle)
                digest = result["segment"]
                self.assertEqual((result["sweep_count"], result["observation_count"], result["artifact_count"]),
                                 (1, 1, 1))
                self.assertEqual(result["snapshot_sha256"], manifest["archive"]["sha256"])
                self.assertEqual((result["canonical_version"], result["event_watermark"],
                                  result["ingestion_watermark"]), (version, 2, 2))
                restored = folder / "restored.sqlite"
                self.assertEqual(history.restore(self.catalog, digest, self.volume, restored)["sha256"], digest)
                with closing(_readonly(restored)) as day, closing(_readonly(bundle / "archive.sqlite")) as full:
                    self.assertEqual(day.execute("PRAGMA encoding").fetchone()[0], encoding)
                    verify_segment(day)
                    for table in ("sweeps", "observations", "sweep_ingestion", "streams", "sessions",
                                  "instrument_artifacts", "ori_observation_level_bits"):
                        order = "1"
                        query = f"SELECT * FROM {table}"
                        limit = " WHERE id=?" if table == "sweeps" else " WHERE sweep_id=?" if table == "sweep_ingestion" else ""
                        expected = full.execute(query + limit + " ORDER BY " + order, (SWEEP,) if limit else ()).fetchall()
                        self.assertEqual(day.execute(query + " ORDER BY " + order).fetchall(), expected, table)
                    self.assertEqual(day.execute("SELECT level_bits_le FROM ori_observation_level_bits").fetchone()[0],
                                     struct.pack("<d", -0.0))
                    self.assertEqual(full.execute("SELECT count(*) FROM events").fetchone()[0], 2)
                self.assertEqual(self.close(bundle)["segment"], digest)
                self.assertEqual(_digest(bundle / "archive.sqlite"), manifest["archive"]["sha256"])
                with self.assertRaises(ValueError):
                    SQLiteSessionStore(str(restored))
                self.assertEqual(_digest(restored), digest)
        matches = history.find(self.catalog, kind="sweep", source_id=SWEEP)["records"]
        self.assertEqual(len(matches), 2)  # Separate immutable source snapshots/provenance.
        self.assertTrue(all(x["started_at"] == DAY + "T23:59:59.999999Z" for x in matches))
        self.assertTrue(all(x["ended_at"] == "2025-02-11T00:00:00.000001Z" for x in matches))
        self.assertEqual(history.find(self.catalog, source_id="next-utc-day")["records"], [])
        overlap = history.find(self.catalog, session_id="session", stream_id="receiver",
                               since="2025-02-11T00:00:00Z", until="2025-02-11T00:00:00.000002Z", limit=1)
        self.assertEqual(overlap["records"][0]["id"], "receiver-0")
        self.assertEqual(overlap["next_offset"], 1)

    def test_move_requires_independent_destination_restore_and_is_recoverable_and_idempotent(self):
        bundle, manifest = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        original = self.volume / history.STORE / digest / history.OBJECT
        target = self.other / history.STORE / digest / history.OBJECT
        with patch("radioinspector.archive_storage.unpack_archive", side_effect=ValueError("restore failed")):
            with self.assertRaisesRegex(ValueError, "restore failed"):
                history.transfer(self.catalog, digest, self.volume, self.other, move=True)
        self.assertTrue(original.is_file())
        self.assertTrue(target.is_file())  # Durable orphan can be adopted on retry.
        self.assertEqual(len(history.find(self.catalog, source_id=SWEEP)["records"][0]["volumes"]), 1)
        history.transfer(self.catalog, digest, self.volume, self.other)
        self.assertEqual(len(history.find(self.catalog, source_id=SWEEP)["records"][0]["volumes"]), 2)
        history.transfer(self.catalog, digest, self.volume, self.other, move=True)
        history.transfer(self.catalog, digest, self.volume, self.other, move=True)
        self.assertFalse(original.exists())
        self.assertTrue(target.is_file())
        self.assertEqual(_digest(bundle / "archive.sqlite"), manifest["archive"]["sha256"])
        disconnected = self.folder / "unmounted"
        self.other.rename(disconnected)
        self.other.mkdir()
        history.init_volume(self.other, "Different disk at same mount")
        found = history.find(self.catalog, source_id=SWEEP)["records"][0]
        self.assertEqual([(v["label"], v["available"]) for v in found["volumes"]], [("Offline library", False)])
        with self.assertRaisesRegex(ValueError, "no registered"):
            history.restore(self.catalog, digest, self.other, self.folder / "wrong.sqlite")
        history.register(self.catalog, digest, disconnected)
        rebuilt = self.folder / "rebuilt.sqlite"
        history.register(rebuilt, digest, disconnected)
        self.assertEqual(history.find(self.catalog, source_id=SWEEP), history.find(rebuilt, source_id=SWEEP))
        self.assertTrue(history.find(rebuilt, source_id=SWEEP)["records"][0]["volumes"][0]["available"])
        destination = self.folder / "new-day.sqlite"
        history.restore(rebuilt, digest, disconnected, destination)
        with self.assertRaises(FileExistsError):
            history.restore(rebuilt, digest, disconnected, destination)
        self.assertEqual(_digest(destination), digest)

    def test_corrupt_offsite_copy_and_existing_unrelated_catalog_preserve_originals(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        history.transfer(self.catalog, digest, self.volume, self.other)
        target = self.other / history.STORE / digest / history.OBJECT
        with target.open("r+b") as output:
            output.seek(-1, 2)
            output.write(b"!")
        with self.assertRaises(ValueError):
            history.transfer(self.catalog, digest, self.volume, self.other, move=True)
        original = self.volume / history.STORE / digest / history.OBJECT
        self.assertTrue(original.is_file())
        unrelated = bundle / "archive.sqlite"
        before = _digest(unrelated)
        with self.assertRaisesRegex(ValueError, "history catalog"):
            history.register(unrelated, digest, self.volume)
        self.assertEqual(_digest(unrelated), before)

    def test_refuses_open_empty_and_future_days(self):
        bundle, _ = fixture(self.folder, stopped=False)
        for day, message in ((DAY, "sessions to have ended"), ("2025-02-09", "No original measurements"),
                             (datetime.now(timezone.utc).date().isoformat(), "completed UTC days")):
            with self.subTest(day=day), self.assertRaisesRegex(ValueError, message):
                self.close(bundle, day)
        self.assertFalse(self.catalog.exists())
        self.assertEqual([p.name for p in (self.volume / history.STORE).iterdir()], ["volume.json"])

    def test_cli_local_lookup_by_id_and_paginated_utc_window(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        with redirect_stdout(io.StringIO()) as out:
            history.main(["find", str(self.catalog), "--id", SWEEP])
        self.assertEqual(json.loads(out.getvalue())["records"][0]["segment"], digest)
        self.assertEqual(history.find(self.catalog, check_volumes=False)["records"][0]["volumes"][0]["available"], None)
        first = history.find(self.catalog, limit=1)
        second = history.find(self.catalog, limit=1, offset=first["next_offset"])
        self.assertNotEqual(first["records"][0]["id"], second["records"][0]["id"])
        restored = self.folder / "restored.sqlite"
        history.restore(self.catalog, digest, self.volume, restored)
        with redirect_stdout(io.StringIO()) as out:
            history.main(["read", str(restored), "sweep", SWEEP, "--sha256", digest])
        sweep = json.loads(out.getvalue())
        self.assertEqual(sweep["frequencies_hz"], [96_000_000, 96_000_100])
        self.assertEqual(math.copysign(1, sweep["levels"][0]), -1)
        original = history.read_original(restored, "observation", "receiver-0", expected_sha256=digest)
        self.assertEqual(math.copysign(1, original["level"]), -1)
        wav = self.folder / "heard.wav"
        audio = history.read_original(restored, "artifact", "audio", output=wav, expected_sha256=digest)
        self.assertEqual(_digest(wav), audio["sha256"])
        with self.assertRaises(FileExistsError):
            history.read_original(restored, "artifact", "audio", output=wav, expected_sha256=digest)
        with self.assertRaisesRegex(ValueError, "Unverified standalone day"):
            history.read_original(restored, "sweep", SWEEP)
        with closing(sqlite3.connect(restored)) as modified, modified:
            modified.execute("UPDATE sweeps SET levels_json='[-81,-82]' WHERE id=?", (SWEEP,))
        with self.assertRaisesRegex(ValueError, "checksum"):
            history.read_original(restored, "sweep", SWEEP, expected_sha256=digest)
        output = self.folder / "unverified.wav"
        with self.assertRaisesRegex(ValueError, "checksum"):
            history.read_original(restored, "artifact", "audio", output=output, expected_sha256=digest)
        self.assertFalse(output.exists())

    def test_interruption_after_retirement_reconciles_only_after_destination_restore(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        origin = self.volume / history.STORE / digest / history.OBJECT
        retire = history._retire_checked_file

        def interrupted_before_catalog_commit(*args, **kwargs):
            retire(*args, **kwargs)
            self.assertFalse(origin.exists())
            raise OSError("simulated interruption")

        with patch.object(history, "_retire_checked_file", interrupted_before_catalog_commit):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                history.transfer(self.catalog, digest, self.volume, self.other, move=True)
        copies = history.find(self.catalog, source_id=SWEEP)["records"][0]["volumes"]
        self.assertEqual({v["status"] for v in copies}, {"missing", "available"})
        history.transfer(self.catalog, digest, self.volume, self.other, move=True)
        copies = history.find(self.catalog, source_id=SWEEP)["records"][0]["volumes"]
        self.assertEqual([(v["label"], v["status"]) for v in copies], [("Offline library", "available")])
        with self.assertRaises(ValueError):
            history.transfer(self.catalog, digest, self.other, self.other, move=True)

    def test_concurrent_initial_closure_and_repeated_registration_do_not_duplicate_originals(self):
        bundle, _ = fixture(self.folder)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(self.close, (bundle, bundle)))
        self.assertEqual(results[0]["segment"], results[1]["segment"])
        self.assertEqual(len(history.find(self.catalog)["records"]), 3)
        self.assertEqual(len(history.find(self.catalog, source_id=SWEEP)["records"][0]["volumes"]), 1)

    def test_running_session_late_import_and_final_closure_share_originals_and_keep_all_provenance(self):
        bundle, _ = fixture(self.folder, stopped=False)
        node = "field-recorder-1"
        with self.assertRaisesRegex(ValueError, "stable --node"):
            history.close_day(self.catalog, bundle, DAY, self.volume, as_of_snapshot=True)
        initial = history.close_day(self.catalog, bundle, DAY, self.volume, node=node, as_of_snapshot=True)
        self.assertEqual((initial["coverage"], initial["event_watermark"]), ("provisional", 2))
        with closing(SQLiteSessionStore(str(self.folder / "live.sqlite"))) as writer:
            session = writer.get_session("session")
            at = parse_time(DAY + "T23:45:00.000111Z")
            late = Sweep("session", "spectrum", TimeInterval(at, at), (96000000,), (-77.25,), "dBm", id="late")
            writer.record_sweep(late, event=SessionEvent(3, "sweep.received", at, "session", {"sweep": to_primitive(late)}))
            second = self.folder / "snapshot-after-late"
            create_backup(writer.path, second)
            amended = history.close_day(self.catalog, second, DAY, self.other, node=node, as_of_snapshot=True)
            self.assertEqual((amended["coverage"], amended["ingestion_watermark"]), ("provisional", 3))
            self.assertEqual(writer._connection.execute("SELECT max(sequence) FROM events").fetchone()[0], 3)
            self.assertEqual(writer.get_session("session").state.value, "running")
            session.stop(parse_time("2025-02-11T01:00:00Z"))
            writer.save_session(session, event=SessionEvent(4, "session.stopped", session.ended_at, session.id, {}))
            final = self.folder / "snapshot-after-stop"
            create_backup(writer.path, final)
            closed = history.close_day(self.catalog, final, DAY, self.other, node=node)
        self.assertEqual(closed["coverage"], "closed_sessions")
        sources = history.find(self.catalog, node=node)["records"]
        self.assertCountEqual([record["id"] for record in sources], ["late", SWEEP, "receiver-0", "audio"])
        result = history.find(self.catalog, node=node, source_id=SWEEP)["records"][0]
        self.assertEqual((result["segment"], result["event_watermark"]), (closed["segment"], 4))
        self.assertCountEqual([v["segment"] for v in result["other_generations"]],
                              [initial["segment"], amended["segment"]])
        self.other.rename(self.folder / "detached")
        fallback = history.find(self.catalog, source_id=SWEEP)["records"][0]
        self.assertEqual((fallback["segment"], fallback["coverage"]), (initial["segment"], "provisional"))
        self.assertFalse(history.find(self.catalog, source_id="late")["records"][0]["volumes"][0]["available"])

    def test_id_reuse_with_different_raw_bits_in_same_node_rolls_back_registration(self):
        first, _ = fixture(self.folder)
        other_node = self.folder / "replacement"
        other_node.mkdir()
        other, _ = fixture(other_node, level=0.0)
        sealed = history.close_day(self.catalog, first, DAY, self.volume, node="node")
        with self.assertRaisesRegex(ValueError, "Conflicting observation original"):
            history.close_day(self.catalog, other, DAY, self.other, node="node")
        records = history.find(self.catalog, node="node")["records"]
        self.assertEqual(len(records), 3)
        self.assertTrue(all(row["segment"] == sealed["segment"] and not row["other_generations"] for row in records))

    def test_bounded_batch_resumes_and_refreshes_a_past_day_after_late_import(self):
        first, _ = fixture(self.folder, stopped=False)
        options = dict(node="duty", as_of_snapshot=True, since=DAY, until="2025-02-12", max_days=1)
        with self.assertRaisesRegex(ValueError, "input byte budget"):
            history.close_days(self.catalog, first, self.volume, max_snapshot_bytes=1, **options)
        limited = history.close_days(self.catalog, first, self.volume, **options)
        self.assertEqual(([v["day"] for v in limited["sealed"]], limited["more_dates"]), ([DAY], 1))
        resumed = history.close_days(self.catalog, first, self.volume, **options)
        self.assertEqual(([v["day"] for v in resumed["sealed"]], resumed["more_dates"]), (["2025-02-11"], 0))
        self.assertEqual(history.close_days(self.catalog, first, self.volume, **options)["sealed"], [])
        with closing(SQLiteSessionStore(str(self.folder / "live.sqlite"))) as writer:
            at = parse_time(DAY + "T23:15:00Z")
            late = Sweep("session", "spectrum", TimeInterval(at, at), (96000000,), (-45.5,), "dBm", id="late")
            writer.record_sweep(late)
            second = self.folder / "current-recovery"
            create_backup(writer.path, second)
        correction = history.close_days(self.catalog, second, self.volume, **options)
        self.assertEqual(([v["day"] for v in correction["sealed"]], correction["previously_covered"]), ([DAY], 1))
        self.assertEqual(len(history.find(self.catalog, node="duty")["records"]), 5)

    def test_rotation_defaults_to_read_only_then_archives_before_the_utc_boundary(self):
        bundle, manifest = fixture(self.folder)
        original = {p: _digest(p) for p in (self.folder / "live.sqlite", bundle / "archive.sqlite")}
        args = ["rotate-days", str(self.catalog), str(bundle), str(self.volume), "--node", "test-node"]

        def invoke(*extra):
            output = io.StringIO()
            with patch.object(history, "datetime", wraps=datetime) as clock, redirect_stdout(output):
                clock.now.return_value = datetime(2025, 3, 13, 16, 30, tzinfo=timezone.utc)
                history.main([*args, *extra])
                clock.now.assert_called_with(timezone.utc)
            self.assertNotIn(str(self.folder), output.getvalue())
            self.assertNotIn("Archive disk", output.getvalue())
            self.assertNotIn("test-node", output.getvalue())
            return json.loads(output.getvalue())

        plan = invoke()
        self.assertEqual(plan["mode"], "plan")
        self.assertEqual(plan["until_exclusive"], "2025-02-11")
        self.assertEqual(plan["selected_days"], [DAY])
        self.assertEqual(plan["snapshot_sha256"], manifest["archive"]["sha256"])
        self.assertEqual((plan["sealed"], plan["pending_days"]), ([], 1))
        self.assertIsNone(plan["compression_saved_percent"])
        self.assertFalse(self.catalog.exists())
        self.assertEqual([p.name for p in (self.volume / history.STORE).iterdir()], ["volume.json"])
        self.assertFalse(invoke("--keep-days", "31")["selected_days"])

        result = invoke("--apply", "--expected-snapshot-sha256", plan["snapshot_sha256"])
        self.assertEqual(result["mode"], "apply")
        self.assertEqual((result["pending_days"], result["source_bytes_removed"]), (0, 0))
        self.assertGreater(result["sqlite_bytes"], result["compressed_bytes"])
        self.assertGreater(result["compression_saved_percent"], 0)
        copy, = result["sealed"]
        self.assertEqual(copy["day"], DAY)
        packed = self.volume / history.STORE / copy["segment"] / history.OBJECT
        self.assertEqual(packed.stat().st_size, result["compressed_bytes"])
        restored = self.folder / "restored.sqlite"
        history.restore(self.catalog, copy["segment"], self.volume, restored)
        self.assertEqual(_digest(restored), copy["segment"])
        self.assertEqual(restored.stat().st_size, result["sqlite_bytes"])
        with closing(_readonly(restored)) as db:
            self.assertEqual([row[0] for row in db.execute("SELECT id FROM sweeps")], [SWEEP])
        repeat = invoke("--apply")
        self.assertEqual((repeat["already_verified"], repeat["sealed"]), (1, []))
        self.assertEqual({p: _digest(p) for p in original}, original)

    def test_rotation_refuses_changed_snapshot_bad_budget_and_corrupt_cold_copy(self):
        bundle, _ = fixture(self.folder)
        def rotate(**options):
            return history.rotate_days(self.catalog, bundle, self.volume, node="node", apply=True, **options)
        for kwargs in ({"keep_days": 0}, {"keep_days": -1}, {"max_days": 32},
                       {"max_snapshot_bytes": 1}, {"expected_snapshot_sha256": "0" * 64}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                rotate(**kwargs)
        self.assertFalse(self.catalog.exists())
        result = rotate()
        self.assertEqual(result["pending_days"], 1)
        digest = result["sealed"][0]["segment"]
        path = self.volume / history.STORE / digest / history.OBJECT
        path.write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "checksum"):
            rotate()
        self.assertEqual(path.read_bytes(), b"damaged")

    def test_rotation_omits_draft_sessions_and_redacts_private_paths_on_failure(self):
        fixture(self.folder)
        db_path = self.folder / "live.sqlite"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE sessions SET state='draft', started_at=NULL, ended_at=NULL")
        bundle = self.folder / "draft"
        create_backup(db_path, bundle)
        result = history.rotate_days(self.catalog, bundle, self.volume, node="station", apply=True)
        self.assertEqual((result["unclosed_days"], result["selected_days"]), (2, []))
        self.assertFalse(self.catalog.exists())
        errors = io.StringIO()
        with self.assertRaises(SystemExit), redirect_stderr(errors):
            history.main(["rotate-days", str(self.catalog), str(self.folder / "private-name"),
                          str(self.volume), "--node", "station"])
        self.assertIn("rotation stopped", errors.getvalue())
        self.assertNotIn("private-name", errors.getvalue())
        self.assertNotIn(str(self.folder), errors.getvalue())

    def test_rotation_skips_provisional_days_and_reports_older_generations_separately(self):
        bundle, _ = fixture(self.folder, stopped=False)
        result = history.rotate_days(self.catalog, bundle, self.volume, node="node", apply=True)
        self.assertEqual((result["unclosed_days"], result["sealed"]), (2, []))
        self.assertFalse(self.catalog.exists())
        with closing(SQLiteSessionStore(str(self.folder / "live.sqlite"))) as writer:
            session = writer.get_session("session")
            session.stop(parse_time("2025-02-11T01:00:00Z"))
            writer.save_session(session)
            closed = self.folder / "closed"
            create_backup(writer.path, closed)
            result = history.rotate_days(self.catalog, closed, self.volume, node="node", max_days=2, apply=True)
            self.assertEqual([c["day"] for c in result["sealed"]], [DAY, "2025-02-11"])
            self.assertEqual(result["sqlite_bytes"], sum(c["sqlite_bytes"] for c in result["sealed"]))
            at = parse_time(DAY + "T23:15:00Z")
            writer.record_sweep(Sweep("session", "spectrum", TimeInterval(at, at), (96000000,), (-45.5,), "dBm", id="late"))
            later = self.folder / "later"
            create_backup(writer.path, later)
        plan = history.rotate_days(self.catalog, later, self.volume, node="node", max_days=2)
        self.assertEqual((plan["selected_days"], plan["older_equal_counts"], plan["already_verified"]), ([DAY], 1, 0))
        refresh = history.rotate_days(self.catalog, later, self.volume, node="node", max_days=2, refresh_known=True)
        self.assertEqual(refresh["selected_days"], [DAY, "2025-02-11"])

    def test_managed_local_restore_checks_budget_ownership_and_durable_bytes(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        with self.assertRaisesRegex(ValueError, "byte budget"):
            history.register_restored(self.catalog, digest, self.volume, max_bytes=100)
        verified = history.register_restored(self.catalog, digest, self.volume)
        path = Path(verified["path"])
        self.assertEqual(path, self.folder / "cold-restored" / (digest + ".sqlite"))
        with closing(_readonly(self.catalog)) as catalog:
            self.assertEqual(catalog.execute("SELECT segment FROM local_restores").fetchall(), [(digest,)])
        self.assertEqual(history.register_restored(self.catalog, digest, self.volume), verified)
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o400)
        if os.name == "nt":
            self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
        self.assertFalse(path.stat().st_mode & stat.S_IWRITE)
        path.chmod(0o600)
        with path.open("r+b") as modified:
            modified.seek(100)
            modified.write(b"changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            history.register_restored(self.catalog, digest, self.volume)
        with closing(_readonly(self.catalog)) as catalog:
            self.assertEqual(catalog.execute("SELECT segment FROM local_restores").fetchall(), [])
        self.assertTrue((self.volume / history.STORE / digest / history.OBJECT).is_file())

    def test_release_explicit_local_day_keeps_independently_restorable_cold_original(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        local = Path(history.register_restored(self.catalog, digest, self.volume)["path"])
        size = local.stat().st_size
        packed = self.volume / history.STORE / digest / history.OBJECT
        packed_bytes = packed.read_bytes()
        packed.write_bytes(packed_bytes[:-8])
        with self.assertRaises(ValueError):
            history.release_restored(self.catalog, digest, self.volume)
        self.assertTrue(local.exists())
        with closing(_readonly(self.catalog)) as catalog:
            self.assertEqual(catalog.execute("SELECT segment FROM local_restores").fetchall(), [(digest,)])
        packed.write_bytes(packed_bytes)
        result = history.release_restored(self.catalog, digest, self.volume)
        self.assertEqual(result["removed_local_file_bytes"], size)
        self.assertFalse(local.exists())
        self.assertTrue(packed.exists())
        with closing(_readonly(self.catalog)) as catalog:
            self.assertEqual(catalog.execute("SELECT segment FROM local_restores").fetchall(), [])
        self.assertEqual(history.release_restored(self.catalog, digest, self.volume)["removed_local_file_bytes"], 0)
        restored = Path(history.register_restored(self.catalog, digest, self.volume)["path"])
        self.assertEqual(_digest(restored), digest)
        self.assertTrue((bundle / "archive.sqlite").is_file())

    def test_release_preserves_a_changed_local_file_and_an_unregistered_copy(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        path = Path(history.register_restored(self.catalog, digest, self.volume)["path"])
        path.chmod(0o600)
        with path.open("ab") as writer:
            writer.write(b"retain this independent edit")
        modified = path.read_bytes()
        with self.assertRaises(ValueError):
            history.release_restored(self.catalog, digest, self.volume)
        self.assertEqual(path.read_bytes(), modified)
        with closing(sqlite3.connect(self.catalog)) as catalog, catalog:
            catalog.execute("DELETE FROM local_restores WHERE segment=?", (digest,))
        with self.assertRaisesRegex(ValueError, "not a registered"):
            history.release_restored(self.catalog, digest, self.volume)
        self.assertEqual(path.read_bytes(), modified)

    def test_new_file_at_public_name_survives_final_volume_recheck(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        path = Path(history.register_restored(self.catalog, digest, self.volume)["path"])
        size = path.stat().st_size
        verify = history._verified_file
        replacement = b"operator file, sole copy"
        def recheck(volume, identifier):
            if not path.exists():
                path.write_bytes(replacement)
            return verify(volume, identifier)
        with patch.object(history, "_verified_file", side_effect=recheck):
            result = history.release_restored(self.catalog, digest, self.volume)
        self.assertEqual(result["removed_local_file_bytes"], size)
        self.assertEqual(path.read_bytes(), replacement)

    def test_acquired_snapshot_finishes_after_its_local_copy_is_released(self):
        # First close_day packs a fresh day.sqlite through sealed_source. On
        # Windows that stream must use the base interpreter and idle-kill a
        # stuck worker so this test cannot wedge the whole release suite.
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        path = Path(history.register_restored(self.catalog, digest, self.volume)["path"])
        with history._verified_day(path, digest, allow_retired=True) as (day, check):
            try:
                history.release_restored(self.catalog, digest, self.volume)
            except (PermissionError, ValueError) as error:
                if os.name != "nt" or not (isinstance(error, PermissionError) or "writer active" in str(error)):
                    raise
                self.assertTrue(path.exists())
            self.assertEqual(day.execute("SELECT id FROM sweeps").fetchone()[0], SWEEP)
            check()
        history.release_restored(self.catalog, digest, self.volume)
        self.assertFalse(path.exists())

    def test_wrong_file_arriving_before_capture_is_returned_without_removal(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        path = Path(history.register_restored(self.catalog, digest, self.volume)["path"])
        saved = self.folder / "operators-copy.sqlite"
        retire = history._retire_checked_file
        def incoming(source, *args, **kwargs):
            source.rename(saved)
            path.write_bytes(b"new file, sole copy")
            return retire(source, *args, **kwargs)
        with patch.object(history, "_retire_checked_file", incoming), self.assertRaises(ValueError):
            history.release_restored(self.catalog, digest, self.volume)
        self.assertEqual(path.read_bytes(), b"new file, sole copy")
        self.assertEqual(_digest(saved), digest)

    def test_retirement_reported_by_the_child_verifier_after_acquisition(self):
        bundle, _ = fixture(self.folder)
        digest = self.close(bundle)["segment"]
        path = Path(history.register_restored(self.catalog, digest, self.volume)["path"])
        original = history.sealed_source
        @contextmanager
        def verifier(selected, **options):
            with original(selected, **options) as (source, confirm):
                acquired = False
                def retire_after_acquisition(expected, **flags):
                    nonlocal acquired
                    if acquired:
                        # The child reports its OS error over the verification pipe.
                        raise ValueError("Snapshot disappeared during final verification")
                    confirm(expected, **flags)
                    acquired = True
                yield source, retire_after_acquisition
        with patch.object(history, "sealed_source", verifier):
            with self.assertRaisesRegex(ValueError, "disappeared"):
                history.read_original(path, "sweep", SWEEP, expected_sha256=digest)
            with history._verified_day(path, digest, allow_retired=True) as (db, check), patch.object(
                    Path, "lstat", side_effect=FileNotFoundError):
                self.assertEqual(db.execute("SELECT id FROM sweeps").fetchone()[0], SWEEP)
                check()

    def test_second_local_catalog_reader_preserves_cross_process_writer_lock(self):
        bundle, _ = fixture(self.folder)
        self.close(bundle)
        child = """import sqlite3, sys
with sqlite3.connect(sys.argv[1], timeout=0) as db:
    try:
        db.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as exc:
        if 'locked' in str(exc):
            sys.exit(0)
        raise
sys.exit('Unexpected second catalog writer')"""
        with history._catalog(self.catalog, write=True) as writer:
            writer.execute("BEGIN IMMEDIATE")
            self.assertTrue(history.find(self.catalog, source_id=SWEEP)["records"])
            result = subprocess.run([sys.executable, "-c", child, str(self.catalog)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejecting_closed_foreign_wal_database_cannot_create_sidecars(self):
        foreign = self.folder / "foreign.sqlite"
        with closing(sqlite3.connect(foreign)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE other(x)")
            db.commit()
        before = _digest(foreign)
        for write in (False, True):
            with self.assertRaisesRegex(ValueError, "history catalog"):
                with history._catalog(foreign, write=write):
                    pass
        self.assertEqual(list(self.folder.glob("foreign.sqlite*")), [foreign])
        self.assertEqual(_digest(foreign), before)

    def test_batch_repairs_missing_files_and_new_target_and_preserves_conflicting_contents(self):
        bundle, _ = fixture(self.folder)
        args = dict(node="station", since=DAY, until="2025-02-11")
        segment = history.close_days(self.catalog, bundle, self.volume, **args)["sealed"][0]["segment"]
        local = self.volume / history.STORE / segment / history.OBJECT
        packed_sha = _digest(local)
        local.unlink()  # The registered digest directory still exists and is empty.
        repaired = history.close_days(self.catalog, bundle, self.volume, **args)
        self.assertEqual(([v["segment"] for v in repaired["sealed"]], repaired["previously_covered"]), ([segment], 0))
        self.assertEqual(_digest(local), packed_sha)
        copied = history.close_days(self.catalog, bundle, self.other, **args)
        self.assertEqual([v["volume"]["label"] for v in copied["sealed"]], ["Offline library"])
        other = self.other / history.STORE / segment / history.OBJECT
        self.assertEqual(_digest(other), packed_sha)
        self.assertEqual(history.close_days(self.catalog, bundle, self.other, **args)["previously_covered"], 1)
        self.other.rename(self.folder / "detached")
        self.other.mkdir()
        history.init_volume(self.other, "Replacement")
        self.assertEqual(history.close_days(self.catalog, bundle, self.other, **args)["sealed"][0]["volume"]["label"],
                         "Replacement")
        other.write_bytes(b"damaged compressed bytes")
        with self.assertRaisesRegex(ValueError, "checksum"):
            history.close_days(self.catalog, bundle, self.other, **args)
        self.assertEqual(other.read_bytes(), b"damaged compressed bytes")
        local.unlink()
        foreign = local.parent / "operator-note"
        foreign.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unexpected contents"):
            history.close_days(self.catalog, bundle, self.volume, **args)
        self.assertEqual(foreign.read_text(encoding="utf-8"), "keep")
