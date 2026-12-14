"""Transaction boundaries for attaching after-draw evidence to a completed run."""
from contextlib import closing, redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
import unittest

from benchmarks.ori_bench.config import BenchmarkError, Config
from benchmarks.ori_bench.ledger import Ledger
from benchmarks.ori_bench.metrics import Histogram
from benchmarks.ori_bench.observe import correlate, main


def seed(ledger, config, count):
    ledger.offer_many(config, 'sweep', range(count))
    # Synthetic pre-verified source rows, with production already over.
    with ledger.db:
        ledger.db.execute("UPDATE offers SET status='accepted', verified=1 WHERE kind='sweep'")


def evidence(path, ledger, *, clients=3, latency_ms=11, duplicate=False, invalid_summary=False):
    host = hashlib.sha256(socket.gethostname().encode()).hexdigest()
    with path.open('w', encoding='utf-8') as out:
        def write(**fields):
            out.write(json.dumps(fields) + '\n')

        write(kind='observer_metadata', clients=clients, version=1, clock='unix-wall-ns',
              host_sha256=host, draw_contract='data-sweep-id-after-draw')
        count = 0
        for row in ledger.rows('sweep'):
            stamp = row['offered_wall_ns'] + latency_ms * 1_000_000
            for client in range(clients):
                write(kind='render', id=row['id'], client=str(client), rendered_wall_ns=str(stamp))
                count += 1
            if duplicate:
                write(kind='render', id=row['id'], client='0', rendered_wall_ns=str(stamp + 999_000_000))
                count += 1
        write(kind='observer_summary', records=count, dropped=0,
              queue_dropped_by_client=[int(invalid_summary)] * clients)


class ObserverTransactionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = Config('http://127.0.0.1:1', self.root, run_id='synthetic')
        self.path = self.root / 'events.ndjson'
        self.db_path = self.root / 'offers.sqlite'
        self.histogram = Histogram()

    def attach(self, ledger):
        return correlate(self.path, self.config, ledger, self.histogram)

    def test_single_full_commit_first_draw_wins_and_repeat_replaces(self):
        with closing(Ledger(self.db_path)) as ledger:
            seed(ledger, self.config, 1024)
            evidence(self.path, ledger, duplicate=True)
            commits = []
            ledger.db.set_trace_callback(lambda sql: commits.append(sql) if sql == 'COMMIT' else None)
            first = self.attach(ledger)
            self.assertEqual(commits, ['COMMIT'])
            self.assertEqual(first['status'], 'passed')
            self.assertEqual((first['observed_unique_renders'], first['duplicate_markers']), (3072, 1024))
            self.assertEqual(self.histogram.report()['max_ms'], 11)
            self.assertEqual(first['observer_sha256'], hashlib.sha256(self.path.read_bytes()).hexdigest())
            evidence(self.path, ledger, clients=1, latency_ms=27)
            second = self.attach(ledger)
            self.assertEqual(commits, ['COMMIT', 'COMMIT'])
            self.assertEqual(second['status'], 'passed')
            self.assertEqual(second['duplicate_markers'], 0)
            self.assertEqual(self.histogram.report()['count'], 1024)
            self.assertEqual(self.histogram.report()['min_ms'], 27)
            self.assertEqual(ledger.db.execute('SELECT count(*) FROM rendered').fetchone()[0], 1024)
            self.assertEqual(ledger.db.execute('PRAGMA synchronous').fetchone()[0], 2)
            self.assertEqual(ledger.db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_late_validation_error_and_denied_commit_preserve_previous_evidence(self):
        with closing(Ledger(self.db_path)) as ledger:
            seed(ledger, self.config, 4)
            evidence(self.path, ledger)
            self.attach(ledger)
            before = self.histogram.report()
            saved = ledger.db.execute('SELECT * FROM rendered ORDER BY rowid').fetchall()
            evidence(self.path, ledger, clients=2, latency_ms=35, invalid_summary=True)
            with self.assertRaisesRegex(BenchmarkError, 'Invalid observer queue drop counts'):
                self.attach(ledger)
            self.assertFalse(ledger.db.in_transaction)
            self.assertEqual(ledger.db.execute('SELECT * FROM rendered ORDER BY rowid').fetchall(), saved)
            self.assertEqual(self.histogram.report(), before)
            evidence(self.path, ledger, clients=1, latency_ms=44)

            def deny_commit(action, sql, *args):
                if action == sqlite3.SQLITE_TRANSACTION and sql == 'COMMIT':
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            ledger.db.set_authorizer(deny_commit)
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    self.attach(ledger)
            finally:
                ledger.db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)  # Also works on Python 3.10.
            self.assertFalse(ledger.db.in_transaction)
            self.assertEqual(ledger.db.execute('SELECT * FROM rendered ORDER BY rowid').fetchall(), saved)
            self.assertEqual(self.histogram.report(), before)

    def test_import_does_not_commit_an_active_ledger_transaction(self):
        with closing(Ledger(self.db_path)) as ledger:
            seed(ledger, self.config, 1)
            evidence(self.path, ledger)
            ledger.db.execute('UPDATE offers SET verified=0')
            with self.assertRaisesRegex(BenchmarkError, 'idle benchmark ledger'):
                self.attach(ledger)
            self.assertTrue(ledger.db.in_transaction)
            ledger.db.rollback()
            self.assertEqual(ledger.counts()['sweep']['verified'], 1)

    def test_cli_failed_reimport_preserves_existing_report_and_render_rows(self):
        (self.root/'owner.json').write_text(json.dumps({'owner': 'ori-benchmarks', 'version': 1}))
        report = self.root/'report.json'
        report.write_text(json.dumps(dict(endpoint={'origin': self.config.base_url},
                                          workload=self.config.public(), checks={}, latency={})))
        with closing(Ledger(self.db_path)) as ledger:
            seed(ledger, self.config, 2)
            evidence(self.path, ledger)
        args = ['--report-dir', str(self.root), '--render-events', str(self.path)]
        with redirect_stdout(StringIO()):
            self.assertEqual(main(args), 0)
            previous = report.read_bytes()
            with self.path.open('ab') as out:
                out.write(b'broken\n')
            self.assertEqual(main(args), 2)
        self.assertEqual(report.read_bytes(), previous)
        with closing(Ledger(self.db_path, existing=True)) as ledger:
            self.assertEqual(ledger.db.execute('SELECT COUNT(*) FROM rendered').fetchone()[0], 6)
