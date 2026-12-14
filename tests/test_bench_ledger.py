"""Exercise both release readers with the real producer's current disk schema."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import unittest

from benchmarks.ori_bench.ledger import Ledger
from tools.release.bench_receipt import display_ledger
from tools.release.linux_bench import ledger_counts


class BenchLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "offers.sqlite"
        self.workload = dict(run_id="fixture", planned_counts=dict(sweep=18000, observation=2, audio=1))
        with closing(Ledger(self.path)) as ledger, ledger.db as db:
            for kind, count in self.workload["planned_counts"].items():
                db.executemany(
                    "INSERT INTO offers(id,kind,idx,status,verified,offered_ns,frames,listed)"
                    " VALUES(?,?,?,'accepted',1,?,?,?)",
                    (
                        (f"fixture-{kind}-{i:09d}", kind, i, i, 48000 if kind == "audio" else 0, int(kind == "audio"))
                        for i in range(count)
                    ),
                )
            for client in ("0", "1", "2"):
                db.execute("INSERT INTO rendered SELECT id,?,offered_ns+1 FROM offers WHERE kind='sweep'", (client,))

    def linux_counts(self):
        ledger_counts(self.path, self.workload, dict(pcm_samples=48000), [0, 17999])

    def change(self, sql):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(sql)

    def test_current_producer_preserves_all_three_display_sets_and_source_counts(self):
        before = sha256(self.path.read_bytes()).digest()
        report = display_ledger(self.path)
        self.assertEqual([18000] * 3, [d["presented_sweeps"] for d in report["displays"]])
        self.linux_counts()
        self.assertEqual(before, sha256(self.path.read_bytes()).digest())
        self.assertFalse(Path(str(self.path) + "-wal").exists())
        self.change("UPDATE rendered SET id='different' WHERE client='1' AND id='fixture-sweep-000000099'")
        with self.assertRaises(ValueError):
            display_ledger(self.path)

    def test_current_display_reader_rejects_one_missing_presentation(self):
        self.change("DELETE FROM rendered WHERE client='2' AND id='fixture-sweep-000000000'")
        with self.assertRaises(ValueError):
            display_ledger(self.path)

    def test_version_two_must_have_the_producer_timing_columns(self):
        self.change("ALTER TABLE offers RENAME COLUMN dequeued_ns TO missing_stage")
        for read in (lambda: display_ledger(self.path), self.linux_counts):
            with self.assertRaises(ValueError):
                read()

    def test_current_linux_reader_requires_all_source_ids_and_verified_pcm(self):
        self.linux_counts()
        self.change("UPDATE offers SET listed=0 WHERE kind='audio'")
        with self.assertRaises(ValueError):
            self.linux_counts()
        self.change("UPDATE offers SET listed=1 WHERE kind='audio'")
        self.change("UPDATE offers SET verified=0 WHERE kind='observation' AND idx=1")
        with self.assertRaises(ValueError):
            self.linux_counts()

    def test_linux_reader_rejects_a_substituted_index_even_when_totals_match(self):
        self.change("UPDATE offers SET idx=2, id='fixture-observation-000000002' WHERE kind='observation' AND idx=1")
        with self.assertRaises(ValueError):
            self.linux_counts()

    def test_both_readers_reject_unfinished_unknown_or_foreign_ledgers(self):
        wal = Path(str(self.path) + "-wal")
        wal.touch()
        for read in (lambda: display_ledger(self.path), self.linux_counts):
            with self.assertRaises(ValueError):
                read()
        wal.unlink()
        for sql in ("PRAGMA user_version=3", "PRAGMA application_id=0"):
            self.change("PRAGMA user_version=2")
            self.change(sql)
            for read in (lambda: display_ledger(self.path), self.linux_counts):
                with self.assertRaises(ValueError):
                    read()
