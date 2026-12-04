"""Guards for the isolated SQLite snapshot reader used when packing archives."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from radioinspector._sealed_archive_source import sealed_source


class SealedSourceTests(unittest.TestCase):
    def test_sealed_source_accepts_a_sqlite_file_created_empty_then_written(self):
        # build_segment creates the destination with open("xb") and then writes
        # through SQLite. On Windows that in-place rewrite makes lstat/fstat
        # creation times disagree; the snapshot reader must still accept the
        # same inode.
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "day.sqlite"
            with source.open("xb"):
                pass
            with closing(sqlite3.connect(source.as_uri(), uri=True)) as db:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("CREATE TABLE t(x)")
                db.execute("INSERT INTO t VALUES (1)")
                db.commit()
            payload = source.read_bytes()
            self.assertTrue(payload.startswith(b"SQLite format 3\0"))
            with sealed_source(source, stream=True) as (original, confirm):
                data = original.read()
                self.assertEqual(data, payload)
                confirm(hashlib.sha256(data).digest())
