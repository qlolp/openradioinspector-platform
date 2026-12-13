"""Closed-ledger verification retains exact data and the verified prefix on failure."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
import sqlite3
import tempfile
import unittest

from benchmarks.ori_bench.config import BenchmarkError, Config
from benchmarks.ori_bench.ledger import Ledger
from benchmarks.ori_bench.source import encode, sweep
from benchmarks.ori_bench.verify import archive


class ArchiveClient:
    def __init__(self, lines):
        self.response = BytesIO(b'\n'.join(lines) + b'\n')
        self.response.status = 200

    def session_path(self, _config):
        return '/synthetic'

    def open(self, _path, *, timeout):
        return self.response


class ArchiveVerificationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.config = Config('http://127.0.0.1:1', root, run_id='archive-proof', points=5)
        self.path = root / 'offers.sqlite'
        self.ledger = Ledger(self.path)
        self.addCleanup(self.ledger.close)
        self.ledger.offer_many(self.config, 'sweep', range(1025))
        with self.ledger.db:
            self.ledger.db.execute("UPDATE offers SET status='accepted'")
        self.header = encode(dict(format='openradioinspector-archive-ndjson', format_version=1,
                                  session_id=self.config.session_id))
        self.commits = 0

        def trace(sql):
            if sql == 'COMMIT':
                self.commits += 1

        self.ledger.db.set_trace_callback(trace)

    def frame(self, index):
        return encode(dict(kind='sweep', measurement=sweep(self.config, index)))

    def read(self, *frames):
        return archive(ArchiveClient([self.header, *frames]), self.config, self.ledger)

    def verified(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT SUM(verified) FROM offers').fetchone()[0]

    def test_full_batches_and_tail_are_committed(self):
        result = self.read(*(self.frame(index) for index in range(1025)))
        self.assertEqual(result['source_counts']['sweep'], 1025)
        self.assertEqual((self.commits, self.verified()), (3, 1025))

    def test_repeat_within_a_batch_preserves_exact_prefix(self):
        with self.assertRaises(BenchmarkError):
            self.read(self.frame(0), self.frame(0))
        self.assertEqual(self.verified(), 1)

    def test_repeat_across_batches_preserves_exact_prefix(self):
        with self.assertRaises(BenchmarkError):
            self.read(*(self.frame(index) for index in range(513)), self.frame(0))
        self.assertEqual(self.verified(), 513)

    def test_invalid_tail_cannot_be_verified(self):
        frame = self.frame(5)
        for i, bad in enumerate((b'{', frame.replace(b'-0.0', b'0.0'),
                                 frame.replace(b'100000001', b'100000001.0'),
                                 frame.replace(b'-1.0000000000000002', b'-1.0'),
                                 frame.replace(b'"kind":', b'"kind":"sweep","kind":'))):
            with self.subTest(i=i), self.assertRaises(BenchmarkError):
                self.read(self.frame(i), bad)
            self.assertEqual(self.verified(), i + 1)

    def test_failed_transaction_is_rolled_back_without_retry(self):
        with self.ledger.db:
            self.ledger.db.execute("""CREATE TRIGGER reject_tail BEFORE UPDATE ON offers
                                      WHEN OLD.idx=3 BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.read(*(self.frame(i) for i in range(512)))
        self.assertEqual(self.verified(), 0)
