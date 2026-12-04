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

    def test_worker_python_prefers_base_executable_on_venv(self):
        # Windows CI runs under a venv launcher. Spawning that launcher with
        # piped stdio deadlocks the sealed stream; the base interpreter must
        # be selected instead.
        import os
        import sys
        from radioinspector._sealed_archive_source import _worker_python
        worker = _worker_python()
        base = getattr(sys, "_base_executable", None)
        if base and os.path.isfile(base) and os.path.normcase(base) != os.path.normcase(sys.executable):
            self.assertEqual(os.path.normcase(worker), os.path.normcase(base))
        else:
            self.assertEqual(worker, sys.executable)

    def test_idle_timeout_kills_a_stuck_stream_worker(self):
        import hashlib
        import io
        import time
        from unittest import mock
        from radioinspector import _sealed_archive_source as sealed

        class FakeProc:
            def __init__(self):
                self.killed = False
            def kill(self):
                self.killed = True

        class HangStream(io.RawIOBase):
            def readable(self):
                return True
            def read(self, size=-1):
                time.sleep(5)
                return b""

        proc = FakeProc()
        reader = sealed._IdleTimedReader(HangStream(), proc, idle_seconds=0.2)
        started = time.time()
        with self.assertRaises(TimeoutError):
            reader.read(16)
        self.assertTrue(proc.killed)
        self.assertLess(time.time() - started, 3.0)
