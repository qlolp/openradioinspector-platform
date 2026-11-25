"""A maintenance call must preserve the host process's existing SQLite locks."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import shutil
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

    def probe(self, transaction="IMMEDIATE", *, path=None):
        return subprocess.run([sys.executable, "-I", "-S", "-c", PROBE, str(path or self.path), transaction],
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

    def test_idle_node_and_changed_packed_copy_are_excluded_from_verified_copies(self):
        from radioinspector.runtime_bridge import _writer_lease

        storage.pack_archive(self.path, self.packed)
        with _writer_lease(self.path.parent):
            audit = storage.disk_report([("tests", self.path.parent)], verify_copies=True)
        self.assertEqual(audit["verified_test_copies"], [])
        self.assertTrue(audit["errors"])
        decode = storage._decode

        def replace_packed(*args, **kwargs):
            result = decode(*args, **kwargs)
            self.packed.write_bytes(b"replaced after validation")
            return result

        with patch.object(storage, "_decode", side_effect=replace_packed):
            audit = storage.disk_report([("tests", self.path.parent)], verify_copies=True)
        self.assertEqual(audit["verified_test_copies"], [])
        self.assertTrue(audit["errors"])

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

    def test_wal_writer_cannot_silently_change_the_packed_snapshot(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        verify = storage._verify_sqlite

        def commit_during_restore(stage):
            verify(stage)
            with closing(sqlite3.connect(self.path, timeout=0)) as writer:
                if os.name == "nt":
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        writer.execute("CREATE TABLE concurrent(value)")
                else:
                    writer.execute("CREATE TABLE concurrent(value)")

        with patch.object(storage, "_verify_sqlite", side_effect=commit_during_restore):
            if os.name == "nt":
                storage.pack_archive(self.path, self.packed)
            else:
                with self.assertRaisesRegex(ValueError, "sidecar|changed"):
                    storage.pack_archive(self.path, self.packed)
        self.assertEqual(self.packed.exists(), os.name == "nt")
        with closing(sqlite3.connect(self.path)) as db:
            count = db.execute("SELECT count(*) FROM sqlite_schema WHERE name='concurrent'").fetchone()[0]
            self.assertEqual(count, int(os.name != "nt"))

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

    def test_restored_day_checks_the_trusted_file_before_returning_data_or_publishing_wav(self):
        from radioinspector import archive_history as history
        from tests.test_archive_history import DAY, SWEEP, fixture

        folder = self.path.parent
        bundle, manifest = fixture(folder)
        template = folder / "trusted.sqlite"
        history.build_segment(bundle, DAY, template, manifest=manifest)
        expected = hashlib.sha256(template.read_bytes()).hexdigest()
        segment_info = history.segment_info
        for kind, source_id in (("sweep", SWEEP), ("artifact", "audio")):
            with self.subTest(kind=kind):
                path = folder / (kind + ".sqlite")
                shutil.copyfile(template, path)
                output = folder / "heard.wav" if kind == "artifact" else None
                with closing(sqlite3.connect(path)) as owner:
                    owner.execute("BEGIN IMMEDIATE")
                    with self.assertRaisesRegex(ValueError, "writer|active"):
                        history.read_original(path, kind, source_id, expected_sha256=expected, output=output)
                    self.assertEqual(self.probe(path=path), "busy")
                    owner.rollback()

                def change_after_initial_proof(db):
                    info = segment_info(db)
                    self.assertEqual(self.probe(path=path), "busy")
                    with path.open("ab") as raw_writer:
                        raw_writer.write(b"concurrent mutation")
                    return info

                with patch.object(history, "segment_info", side_effect=change_after_initial_proof):
                    with self.assertRaisesRegex(ValueError, "checksum|changed"):
                        history.read_original(path, kind, source_id, expected_sha256=expected, output=output)
                self.assertFalse((folder / "heard.wav").exists())
                self.assertEqual(self.probe(path=path), "available")

    def test_restored_day_registration_keeps_sqlite_locks_through_read_only_publication(self):
        from radioinspector import archive_history as history
        from tests.test_archive_history import DAY, fixture

        folder = self.path.parent
        volume, catalog = folder / "volume", folder / "catalog.sqlite"
        volume.mkdir()
        history.init_volume(volume, "Test volume")
        bundle, _ = fixture(folder)
        digest = history.close_day(catalog, bundle, DAY, volume)["segment"]
        restored = folder / "cold-restored" / (digest + ".sqlite")
        restored.parent.mkdir(mode=0o700)
        history.restore(catalog, digest, volume, restored)
        with closing(sqlite3.connect(restored)) as owner:
            owner.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(ValueError, "writer|active"):
                history.register_restored(catalog, digest, volume)
            self.assertEqual(self.probe(path=restored), "busy")
            owner.rollback()
            owner.execute("BEGIN")
            owner.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            history.register_restored(catalog, digest, volume)
            self.assertFalse(restored.stat().st_mode & 0o200)
            restored.chmod(0o600)  # Let the independent probe open it for writes again.
            self.assertEqual(self.probe("EXCLUSIVE", path=restored), "busy")
        self.assertEqual(self.probe(path=restored), "available")

    def test_restored_day_sql_reads_the_hashed_bytes_during_directory_exchange(self):
        from radioinspector import archive_history as history
        from tests.test_archive_history import DAY, SWEEP, fixture

        folder = self.path.parent
        volume, catalog = folder / "volume", folder / "catalog.sqlite"
        volume.mkdir()
        history.init_volume(volume, "Test volume")
        bundle, _ = fixture(folder)
        sealed = history.close_day(catalog, bundle, DAY, volume)
        digest = sealed["segment"]
        current, substitute, held = (folder / name for name in ("cold-restored", "other-day", "held"))
        current.mkdir(mode=0o700)
        substitute.mkdir(mode=0o700)
        scratch = folder / "private-scratch"
        scratch.mkdir(mode=0o700)
        original = current / (digest + ".sqlite")
        other = substitute / original.name
        history.restore(catalog, digest, volume, original)
        shutil.copyfile(original, other)
        foreign_audio = b"substituted payload"
        with closing(sqlite3.connect(other)) as db, db:
            db.execute("UPDATE sweeps SET levels_json='[-12,-13]' WHERE id=?", (SWEEP,))
            db.execute("UPDATE segment_info SET node='substitute'")
            db.execute("UPDATE instrument_artifacts SET payload=?,sha256=? WHERE id='audio'",
                       (foreign_audio, hashlib.sha256(foreign_audio).hexdigest()))
        readonly = history._readonly
        opened = []

        def open_while_name_points_elsewhere(candidate):
            opened.append(candidate)
            try:
                current.rename(held)
            except PermissionError:
                if os.name != "nt":
                    raise
                # Windows can pin the open directory; still detect any SQL open
                # against the unsecured public filename.
                return readonly(other if candidate == original else candidate)
            substitute.rename(current)
            try:
                return readonly(candidate)
            finally:
                current.rename(substitute)
                held.rename(current)

        wav = folder / "heard.wav"
        with patch.object(history, "_readonly", side_effect=open_while_name_points_elsewhere):
            sweep = history.read_original(original, "sweep", SWEEP, expected_sha256=digest, scratch=scratch)
            history.read_original(original, "artifact", "audio", expected_sha256=digest, output=wav, scratch=scratch)
            registration = history.register_restored(catalog, digest, volume, scratch=scratch)
        self.assertEqual(sweep["levels"], [-0.0, -85.00000000000001])
        self.assertEqual(wav.read_bytes(), b"RIFF" + bytes(range(256)) * 125)
        self.assertEqual(registration["node"], sealed["node"])
        self.assertTrue(all(path.is_relative_to(scratch) for path in opened))
        self.assertEqual(list(scratch.iterdir()), [])

    def test_insufficient_scratch_never_publishes_a_wav_or_certifies_a_copy(self):
        from radioinspector import archive_history as history

        folder = self.path.parent
        scratch = folder / "scratch"
        scratch.mkdir()
        expected = storage.pack_archive(self.path, self.packed)["sha256"]
        output = folder / "no-space.wav"
        no_space = shutil.disk_usage(scratch)._replace(free=0)
        with patch.object(shutil, "disk_usage", return_value=no_space):
            with self.assertRaisesRegex(OSError, "scratch bytes"):
                history.read_original(self.path, "artifact", "audio", expected_sha256=expected,
                                      output=output, scratch=scratch)
            audit = storage.disk_report([("tests", folder)], verify_copies=True, scratch=scratch)
        self.assertEqual(audit["verified_test_copies"], [])
        self.assertTrue(audit["errors"])
        self.assertFalse(output.exists())
        self.assertEqual(list(scratch.iterdir()), [])

    def test_copy_audit_checks_sqlite_in_the_decompressed_bytes(self):
        folder = self.path.parent
        good = folder / "valid.sqlite"
        self.path.rename(good)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE unrelated(x)")
        # Make a checksum-correct package for bytes that are not an ORI archive.
        with patch.object(storage, "_verify_sqlite", return_value=None):
            storage.pack_archive(self.path, self.packed)
        readonly = storage._readonly

        def substitute_public_path(path):
            return readonly(good if path == self.path else path)

        with patch.object(storage, "_readonly", side_effect=substitute_public_path):
            audit = storage.disk_report([("tests", self.path)], verify_copies=True)
        self.assertEqual(audit["verified_test_copies"], [])
        self.assertTrue(audit["errors"])
