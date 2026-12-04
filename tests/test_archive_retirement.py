"""Exercise exact-object release across real directory exchanges and interrupted captures."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import _archive_retirement as retirement, archive_history as history
from tests.test_archive_history import DAY, fixture
from tests.test_archive_storage_locking import PROBE


class ArchiveRetirementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_retry_retires_the_captured_inode_and_preserves_the_new_public_file(self):
        data, foreign = b"authorized source object", b"operator's replacement"
        digest = hashlib.sha256(data).hexdigest()
        stage = self.root / (".retiring-" + digest)
        stage.mkdir(mode=0o700)
        (stage / "captured").write_bytes(data)
        path = self.root / "day.zst"
        path.write_bytes(foreign)
        self.assertEqual(retirement.retire_checked_file(path, digest, lambda: None), len(data))
        self.assertEqual(path.read_bytes(), foreign)
        self.assertFalse(stage.exists())

    def test_failed_retirement_preserves_a_conflicting_public_file_and_retries(self):
        data = b"original verified contents"
        digest = hashlib.sha256(data).hexdigest()
        path = self.root / "day.zst"
        path.write_bytes(data)
        stage = self.root / (".retiring-" + digest)
        def lose_destination():
            path.write_bytes(b"new public contents")
            raise OSError("verified destination detached")

        with self.assertRaisesRegex(ValueError, "retained.*detached"):
            retirement.retire_checked_file(path, digest, lose_destination)
        self.assertEqual(path.read_bytes(), b"new public contents")
        self.assertEqual((stage / "captured").read_bytes(), data)
        self.assertEqual(retirement.retire_checked_file(path, digest, lambda: None), len(data))
        self.assertEqual(path.read_bytes(), b"new public contents")
        self.assertFalse(stage.exists())

    def test_active_sqlite_owner_keeps_its_name_and_its_external_lock(self):
        path = self.root / "held.sqlite"
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("CREATE TABLE data(x)")
            expected = hashlib.sha256(path.read_bytes()).hexdigest()
            writer.execute("BEGIN IMMEDIATE")
            with self.assertRaises((PermissionError, ValueError)):
                retirement.retire_checked_file(path, expected, lambda: None, sqlite_file=True)
            self.assertTrue(path.is_file())
            probe = subprocess.run([sys.executable, "-I", "-S", "-c", PROBE, str(path), "IMMEDIATE"],
                                   check=True, capture_output=True, text=True, timeout=10)
            self.assertEqual(probe.stdout.strip(), "busy")

    def test_move_preserves_an_equivalent_file_in_a_substituted_source_directory(self):
        volume, offsite, catalog = (self.root / name for name in ("source", "target", "catalog.sqlite"))
        for mount in (volume, offsite):
            mount.mkdir()
            history.init_volume(mount, mount.name)
        bundle, _ = fixture(self.root)
        digest = history.close_day(catalog, bundle, DAY, volume)["segment"]
        path = volume / history.STORE / digest / history.OBJECT
        data = path.read_bytes()
        other, held = self.root / "other", self.root / "held"
        other.mkdir(mode=0o700)
        (other / path.name).write_bytes(data)
        verify = history._verify_and_register

        def exchange_after_target_verification(*args):
            result = verify(*args)
            path.parent.rename(held)
            other.rename(path.parent)
            return result

        with patch.object(history, "_verify_and_register", side_effect=exchange_after_target_verification):
            with self.assertRaisesRegex(ValueError, "directory changed"):
                history.transfer(catalog, digest, volume, offsite, move=True)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual((held / path.name).read_bytes(), data)

    def test_retry_reconciles_an_interrupted_restore_link(self):
        data = b"captured verified bytes"
        expected = hashlib.sha256(data).hexdigest()
        path = self.root / "day.zst"
        stage = self.root / (".retiring-" + expected)
        stage.mkdir(mode=0o700)
        captured = stage / "captured"
        captured.write_bytes(data)
        os.link(captured, path)
        self.assertEqual(retirement.retire_checked_file(path, expected, lambda: None), len(data))
        self.assertFalse(path.exists())
        self.assertFalse(stage.exists())

    if os.name == "nt":
        def test_windows_ordinary_parent_pin_denies_rename_before_staging(self):
            from radioinspector import _archive_retirement_windows as win

            parent = self.root / "archive"
            moved = self.root / "moved"
            parent.mkdir()
            (parent / "source").write_bytes(b"original")
            with win._pin_directory(parent):
                with self.assertRaises(OSError):
                    parent.rename(moved)
                self.assertEqual((parent / "source").read_bytes(), b"original")
            parent.rename(moved)
            self.assertEqual((moved / "source").read_bytes(), b"original")

        def test_windows_denies_parent_exchange_and_restores_on_unsupported_disposition(self):
            from radioinspector import _archive_retirement_windows as win

            parent = self.root / "archive"
            parent.mkdir()
            path = parent / "original"
            data = b"read-only captured contents"
            path.write_bytes(data)
            path.chmod(0o400)
            self.addCleanup(path.chmod, 0o600)
            digest = hashlib.sha256(data).hexdigest()
            dispose = win._dispose

            def unavailable(handle, readonly=False):
                if readonly:
                    raise OSError("unsupported read-only disposition")
                return dispose(handle, readonly)

            def exchange():
                with self.assertRaises(OSError):
                    parent.rename(self.root / "moved-archive")

            with patch.object(win, "_dispose", side_effect=unavailable), self.assertRaisesRegex(OSError, "unsupported"):
                retirement.retire_checked_file(path, digest, exchange)
            self.assertEqual(path.read_bytes(), data)
            self.assertFalse(path.stat().st_mode & 0o200)
    else:
        def test_release_and_move_leave_a_second_quarantine_untouched_at_unlink(self):
            for operation in ("release", "move"):
                with self.subTest(operation=operation):
                    workspace = self.root / operation
                    workspace.mkdir()
                    catalog, volume, offsite = (workspace / name for name in ("catalog", "local", "offsite"))
                    for mount in (volume, offsite):
                        mount.mkdir()
                        history.init_volume(mount, mount.name)
                    bundle, _ = fixture(workspace)
                    digest = history.close_day(catalog, bundle, DAY, volume)["segment"]
                    packed = volume / history.STORE / digest / history.OBJECT
                    if operation == "release":
                        path = Path(history.register_restored(catalog, digest, volume)["path"])
                        expected = digest
                    else:
                        path = packed
                        expected = hashlib.sha256(packed.read_bytes()).hexdigest()
                    second = workspace / "other-parent"
                    held = workspace / "original-parent"
                    stage = ".retiring-" + expected
                    foreign = b"sole copy in another interrupted quarantine"
                    (second / stage).mkdir(parents=True, mode=0o700)
                    (second / stage / "captured").write_bytes(foreign)
                    unlink = os.unlink

                    def exchange_before_unlink(name, *args, **kwargs):
                        if Path(name).name == "captured" and not held.exists():
                            path.parent.rename(held)
                            second.rename(path.parent)
                        return unlink(name, *args, **kwargs)

                    with patch.object(os, "unlink", side_effect=exchange_before_unlink):
                        if operation == "release":
                            history.release_restored(catalog, digest, volume)
                        else:
                            history.transfer(catalog, digest, volume, offsite, move=True)
                    self.assertEqual((path.parent / stage / "captured").read_bytes(), foreign)
                    self.assertFalse((held / stage / "captured").exists())
                    self.assertTrue((packed if operation == "release" else offsite / history.STORE / digest / history.OBJECT).is_file())

        def test_failed_recheck_restores_only_inside_the_original_directory(self):
            original, substitute, held = (self.root / name for name in ("archive", "substitute", "previous"))
            original.mkdir(mode=0o700)
            path = original / "day.zst"
            data, foreign = b"right captured bytes", b"unrelated quarantine"
            path.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            stage = ".retiring-" + digest
            (substitute / stage).mkdir(mode=0o700, parents=True)
            (substitute / stage / "captured").write_bytes(foreign)

            def exchange_and_fail():
                original.rename(held)
                substitute.rename(original)
                raise OSError("retained volume disconnected")

            with self.assertRaisesRegex(OSError, "disconnected"):
                retirement.retire_checked_file(path, digest, exchange_and_fail)
            self.assertEqual((held / path.name).read_bytes(), data)
            self.assertFalse(path.exists())
            self.assertEqual((original / stage / "captured").read_bytes(), foreign)

        def test_capture_does_not_overwrite_an_arriving_quarantine(self):
            data = b"captured verified bytes"
            expected = hashlib.sha256(data).hexdigest()
            path = self.root / "day.zst"
            captured = self.root / (".retiring-" + expected) / "captured"
            path.write_bytes(data)
            capture = retirement._capture

            def arriving_quarantine(parent, name, slot):
                captured.write_bytes(b"separately owned file")
                capture(parent, name, slot)

            with patch.object(retirement, "_capture", side_effect=arriving_quarantine), self.assertRaises(FileExistsError):
                retirement.retire_checked_file(path, expected, lambda: None)
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(captured.read_bytes(), b"separately owned file")
