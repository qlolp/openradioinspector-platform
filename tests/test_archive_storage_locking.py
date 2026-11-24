"""A maintenance call must preserve the host process's existing SQLite locks."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import archive_storage as storage
from radioinspector.panorama_events import initialize


PROBE = """
from contextlib import closing
import sqlite3, sys
with closing(sqlite3.connect(sys.argv[1], timeout=0)) as db:
    try:
        db.execute('BEGIN ' + sys.argv[2])
    except sqlite3.OperationalError as error:
        if 'locked' not in str(error):
            raise
        print('busy')
    else:
        db.rollback()
        print('available')
"""


class ArchiveStorageLockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.sqlite"
        self.packed = self.path.with_suffix(".sqlite.zst")
        initialize(self.path)

    def probe(self, transaction="IMMEDIATE"):
        return subprocess.run([sys.executable, "-I", "-S", "-c", PROBE, str(self.path), transaction],
                              capture_output=True, text=True, check=True, timeout=10).stdout.strip()

    def test_imported_pack_preserves_a_sidecarless_writer(self):
        with closing(sqlite3.connect(self.path)) as owner:
            owner.execute("BEGIN IMMEDIATE")
            self.assertFalse(list(self.path.parent.glob("test.sqlite-*")))
            self.assertEqual(self.probe(), "busy")
            try:
                storage.pack_archive(self.path, self.packed)
            except ValueError as error:
                failure = str(error)
            else:
                failure = ""
            self.assertEqual(self.probe(), "busy")
            self.assertRegex(failure, "writer|active")
            self.assertFalse(self.packed.exists())
            owner.execute("CREATE TABLE owned(value)")
            owner.commit()
        self.assertEqual(self.probe(), "available")

    def test_copy_audit_preserves_a_sidecarless_writer(self):
        storage.pack_archive(self.path, self.packed)
        with closing(sqlite3.connect(self.path)) as owner:
            owner.execute("BEGIN IMMEDIATE")
            report = storage.disk_report([("tests", self.path.parent)], tables=True, verify_copies=True)
            self.assertEqual(self.probe(), "busy")
            self.assertEqual(report["verified_test_copies"], [])
            owner.rollback()
        self.assertEqual(self.probe(), "available")

    def test_hard_link_cannot_hide_another_paths_active_wal(self):
        alias = self.path.with_name("alias.sqlite")
        os.link(self.path, alias)
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("BEGIN IMMEDIATE")
            self.assertFalse(list(alias.parent.glob("alias.sqlite-*")))
            with self.assertRaisesRegex(ValueError, "hard link"):
                storage.pack_archive(alias, self.packed)
            writer.rollback()
        self.assertFalse(self.packed.exists())

    def test_pack_and_verified_copy_preserve_the_callers_read_lock(self):
        with closing(sqlite3.connect(self.path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            self.assertEqual(self.probe("EXCLUSIVE"), "busy")
            storage.pack_archive(self.path, self.packed)
            self.assertEqual(self.probe("EXCLUSIVE"), "busy")
            audit = storage.disk_report([("tests", self.path.parent)], verify_copies=True)
            self.assertEqual([copy["path"] for copy in audit["verified_test_copies"]], [str(self.path)])
            self.assertEqual(self.probe("EXCLUSIVE"), "busy")
        self.assertEqual(self.probe("EXCLUSIVE"), "available")

    def test_validation_failure_releases_the_snapshot_lock_and_discards_staging(self):
        def fail_validation(_):
            self.assertEqual(self.probe(), "busy")
            raise ValueError("forced verification failure")

        with patch.object(storage, "_verify_sqlite", side_effect=fail_validation):
            with self.assertRaisesRegex(ValueError, "forced verification failure"):
                storage.pack_archive(self.path, self.packed)
        self.assertEqual(self.probe(), "available")
        self.assertEqual(set(self.path.parent.iterdir()), {self.path})

    @unittest.skipUnless(os.name == "posix", "uses POSIX shared locks on a read-only descriptor")
    def test_wal_writer_that_commits_and_closes_during_pack_is_detected(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        verify = storage._verify_sqlite

        def commit_during_restore(stage):
            verify(stage)
            with closing(sqlite3.connect(self.path, timeout=0)) as writer:
                writer.execute("CREATE TABLE concurrent(value)")

        with patch.object(storage, "_verify_sqlite", side_effect=commit_during_restore):
            with self.assertRaisesRegex(ValueError, "sidecar|changed"):
                storage.pack_archive(self.path, self.packed)
        self.assertFalse(self.packed.exists())
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM concurrent").fetchone(), (0,))

    def test_read_only_wal_snapshot_keeps_exact_bytes_and_creates_no_sidecars(self):
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        original = self.path.read_bytes()
        self.path.chmod(0o444)
        self.addCleanup(self.path.chmod, 0o600)
        storage.pack_archive(self.path, self.packed)
        restored = self.path.with_name("restored.sqlite")
        storage.unpack_archive(self.packed, restored)
        self.assertEqual(restored.read_bytes(), original)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(set(self.path.parent.iterdir()), {self.path, self.packed, restored})
