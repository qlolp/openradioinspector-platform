"""Precision and replay checks for the offline format experiment."""
from contextlib import closing
import json
import random
import sqlite3
import struct
import unittest

from benchmarks.ori_bench import archive_format_trial as trial
from benchmarks.ori_bench.archive_format_trial import canonical, pack_levels, reference_observations, unpack_levels
from benchmarks.ori_bench.archive_format_sources import SESSION, observation, sweep
from radioinspector.contracts import MonitoringSession, ReceiverObservation, SessionEvent, Sweep, to_primitive
from radioinspector.session_store import SQLiteSessionStore


class FormatTrialTests(unittest.TestCase):
    def test_binary64_roundtrip_including_signed_zero_and_subnormal(self):
        for text in ("[-0.0,-1.0000000000000002,-5e-324]", "[1.1,-24.5,0.0]"):
            encoded = pack_levels(text)
            self.assertIsInstance(encoded, bytes)
            self.assertEqual(encoded, struct.pack("<3d", *json.loads(text)))
            self.assertEqual(unpack_levels(encoded), text)

    def test_source_spelling_and_large_integer_fall_back_to_exact_original(self):
        for text in ("[9007199254740993]", "[-0,0]", "[1e0,1.000]", "[  1.0 ]"):
            self.assertEqual(pack_levels(text), text)

    def test_observation_reference_keeps_event_metadata_and_signed_zero_overrides(self):
        with closing(SQLiteSessionStore(":memory:", compact_sweep_events=True)) as store:
            item = ReceiverObservation.from_dict(observation(0, random.Random(42)))
            store.save_session(MonitoringSession.from_dict(SESSION))
            source = to_primitive(item)
            body = {"observation": {**source, "level": 0.0, "unknown": 2**53 + 1}, "extra": "приём"}
            event = SessionEvent(1, "observation.received", item.interval.ended_at, item.session_id, body)
            store.record_observation(item, event=event)
            db = store._connection
            db.row_factory = sqlite3.Row
            reference_observations(db)
            frame, identifier = db.execute("SELECT payload_json,trial_observation FROM events").fetchone()
            self.assertEqual(identifier, item.id)
            checksum, residual = json.loads(frame)
            self.assertEqual(len(checksum), 64)
            self.assertEqual(canonical(residual), canonical({"extra": "приём", "observation": {
                "level": 0.0, "unknown": 2**53 + 1}}))

    def test_observation_grid_rollback_validates_before_restoring_v7(self):
        rng = random.Random(42)
        with closing(SQLiteSessionStore(":memory:", compact_sweep_events=True)) as store:
            store.save_session(MonitoringSession.from_dict(SESSION))
            for stream in ("tiny", "rf"):
                store.record_sweep(Sweep.from_dict(sweep(0, stream, rng)))
            item = ReceiverObservation.from_dict(observation(0, rng))
            body = {"observation": {**to_primitive(item), "level": 0.0, "unknown": 2**53 + 1}, "extra": "приём"}
            event = SessionEvent(1, "observation.received", item.interval.ended_at, item.session_id, body)
            store.record_observation(item, event=event)
            db = store._connection
            db.row_factory = sqlite3.Row
            replay_hash, count, _ = trial.replay(db, ())
            baseline = {"source_sha256": trial.sources(db), "events": count, "replay_sha256": replay_hash,
                        "occupancy_sha256": trial.occupancy(db)[0]}
            with self.assertRaisesRegex(ValueError, "sealed experimental"):
                trial.rehearse_v7_rollback(db, baseline)
            trial.encode_copy(db, ("observations", "grids"))
            with self.assertRaisesRegex(ValueError, "source_sha256"):
                trial.rehearse_v7_rollback(db, {**baseline, "source_sha256": "0" * 64})
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9007)
            self.assertEqual(db.execute("SELECT count(trial_grid) FROM sweeps").fetchone()[0], 2)
            self.assertEqual(trial.rehearse_v7_rollback(db, baseline), baseline)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
