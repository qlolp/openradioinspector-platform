"""Regression tests for private, lossless disk maintenance."""
from __future__ import annotations

import hashlib
import copy
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from radioinspector import archive_storage as storage
from radioinspector.panorama_events import initialize


class ArchiveStorageTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.root = Path(self.sandbox.name)
        self.db = self.root / "run.sqlite"
        initialize(self.db)
        self.packed = self.root / "closed.sqlite.zst"
        self.restored = self.root / "restored.sqlite"

    def test_verified_roundtrip_including_whole_file_bytes(self):
        before = self.db.read_bytes()
        result = storage.pack_archive(self.db, self.packed)
        self.assertEqual(result["source_bytes"], len(before))
        self.assertEqual(result["compressed_bytes"], self.packed.stat().st_size)
        digest = hashlib.sha256(before).hexdigest()
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(storage.unpack_archive(self.packed, self.restored,
                                                expected_sha256=digest)["sha256"], digest)
        self.assertEqual(self.restored.read_bytes(), before)
        if zstd := shutil.which("zstd"):
            self.assertEqual(subprocess.check_output([zstd, "-dc", str(self.packed)]), before)
        if os.name != "nt":
            self.assertEqual(self.restored.stat().st_mode & 0o777, 0o600)

    def test_existing_destinations_and_sqlite_sidecars_are_preserved(self):
        self.packed.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            storage.pack_archive(self.db, self.packed)
        self.assertEqual(self.packed.read_bytes(), b"keep")
        self.packed.unlink()
        with sqlite3.connect(self.db) as active:
            active.execute("PRAGMA journal_mode=WAL")
            active.execute("CREATE TABLE pending_source(x)")
            with self.assertRaisesRegex(ValueError, "WAL|sidecar|журнал"):
                storage.pack_archive(self.db, self.packed)
            self.assertFalse(self.packed.exists())
        active.close()

    def test_content_and_external_digest_verified_before_publication(self):
        storage.pack_archive(self.db, self.packed)
        with self.assertRaises(ValueError):
            storage.unpack_archive(self.packed, self.restored, expected_sha256="f" * 64)
        self.assertFalse(self.restored.exists())
        self.packed.write_bytes(self.packed.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            storage.unpack_archive(self.packed, self.restored)
        self.assertFalse(self.restored.exists())

    def test_pack_detects_a_changed_snapshot_before_publication(self):
        verify = storage._verify_sqlite

        def modify_original(restored):
            verify(restored)
            with self.db.open("ab") as target:
                target.write(b"changed during read")

        with mock.patch.object(storage, "_verify_sqlite", side_effect=modify_original):
            with self.assertRaisesRegex(ValueError, "changed"):
                storage.pack_archive(self.db, self.packed)
        self.assertFalse(self.packed.exists())

    def test_idle_core_lease_also_prevents_raw_packing(self):
        from radioinspector.runtime_bridge import _writer_lease

        original = self.root / "sessions.sqlite3"
        self.db.rename(original)
        with _writer_lease(self.root):
            with self.assertRaisesRegex(ValueError, "owner|core"):
                storage.pack_archive(original, self.packed)
        self.assertFalse(self.packed.exists())

    def test_unknown_database_is_rejected_without_publishing_file(self):
        other = self.root / "foreign.sqlite"
        with sqlite3.connect(other) as db:
            db.execute("CREATE TABLE foreign_data(x)")
        db.close()
        with self.assertRaises((ValueError, sqlite3.DatabaseError)):
            storage.pack_archive(other, self.packed)
        self.assertFalse(self.packed.exists())

    def test_audit_names_only_verified_redundant_test_copies(self):
        storage.pack_archive(self.db, Path(str(self.db) + ".zst"))
        audited = storage.disk_report([("tests", self.root)], verify_copies=True)
        self.assertEqual([row["path"] for row in audited["verified_test_copies"]], [str(self.db)])
        self.assertEqual(audited["verified_test_copies"][0]["sha256"], hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertEqual(storage.disk_report([("working", self.root)], verify_copies=True)["verified_test_copies"], [])
        packed = Path(str(self.db) + ".zst")
        packed.write_bytes(packed.read_bytes()[:-9])
        failed = storage.disk_report([("tests", self.root)], verify_copies=True)
        self.assertEqual(failed["verified_test_copies"], [])
        self.assertTrue(failed["errors"])
        self.assertTrue(self.db.exists())

    def test_read_only_inventory_reports_a_broken_relocation(self):
        pointer = self.root / "sessions.sqlite3"
        pointer.write_bytes(b'ORI relocated archive v1\n{"version":1}')
        report = storage.disk_report([("working", self.root)])
        record = next(a for a in report["archives"] if a["path"] == str(pointer))
        self.assertEqual(record["detail_status"], "relocation_unavailable")
        self.assertTrue(report["errors"])

    def test_relocated_volume_inventory_survives_wal_lifecycle_and_reports_offline_volume(self):
        from radioinspector.archive_disk_usage import mac_roots, compare_reports

        node = self.root / "Library/Application Support/OpenRadioInspector/macOS-Development/Rust-nightly"
        volume = self.root / "Volume"
        # mkdir(parents=True) applies mode only to the leaf. The reader also
        # rejects group-writable ancestors when the runner uses umask 002.
        for directory in (node, volume):
            parent = self.root
            for part in directory.relative_to(self.root).parts:
                parent /= part
                parent.mkdir(mode=0o700)
            (directory / ".ori-runtime").mkdir(mode=0o700)
        identity = {"version": 1, "id": "2" * 64}
        selection = json.dumps({**identity, "directory": str(volume)})
        pointer = node / "sessions.sqlite3"
        target = volume / "sessions.sqlite3"
        self.db.rename(target)
        # The pointer is a binary prefix plus JSON. write_text() would turn the
        # LF into CRLF on Windows and the reader would treat it as a stale
        # marker instead of a relocated archive.
        # Match the private pointer created by the Supervisor regardless of the runner umask.
        pointer.touch(mode=0o600, exist_ok=False)
        pointer.write_bytes(b"ORI relocated archive v1\n" + selection.encode("ascii"))
        for path, contents in ((node / ".ori-runtime/archive-location.json", selection),
                               (volume / ".ori-runtime/archive-owner.json", json.dumps(identity))):
            path.touch(mode=0o600)
            path.write_text(contents)
        first = storage.disk_report(mac_roots(self.root))
        self.assertFalse(first["errors"], first)
        self.assertIn(str(target), [a["path"] for a in first["archives"]])
        wal = Path(str(target) + "-wal")
        wal.write_bytes(b"observed sidecar")
        second = storage.disk_report(mac_roots(self.root))
        self.assertEqual(second["roots"], first["roots"])
        self.assertEqual(second["by_kind"]["wal"]["apparent_bytes"], wal.stat().st_size)
        self.assertEqual(second["by_scope_kind"]["working"]["wal"], second["by_kind"]["wal"])
        self.assertEqual(second["largest_wals"][0]["path"], str(wal))
        self.assertEqual(second["largest_wals"][0]["apparent_bytes"], wal.stat().st_size)
        self.assertGreater(compare_reports(first, second)["elapsed_seconds"], 0)
        volume.rename(self.root / "detached")
        self.assertTrue(storage.disk_report(mac_roots(self.root))["errors"])

    def test_missing_archive_pointer_makes_nested_node_inventory_incomplete(self):
        node = self.root / "Development/Rust-candidate"
        marker = node / ".ori-runtime/archive-location.json"
        marker.parent.mkdir(parents=True)
        marker.write_text("{}", encoding="utf-8")
        report = storage.disk_report([("working", self.root)])
        self.assertTrue(any(row["path"] == str(node / "sessions.sqlite3") for row in report["errors"]))

    def test_wal_ranking_includes_orphans_and_keeps_ten_largest_allocations(self):
        for i in range(12):
            (self.root / f"{i:02}.sqlite-wal").write_bytes(b"w" * (8192 * (i + 1)))
        report = storage.disk_report([("tests", self.root)])
        ranking = report["largest_wals"]
        self.assertEqual(len(ranking), 10)
        self.assertEqual(ranking[0]["path"], str(self.root / "11.sqlite-wal"))
        self.assertEqual(report["by_scope_kind"]["tests"]["wal"]["files"], 12)
        self.assertEqual([r["allocated_bytes"] for r in ranking],
                         sorted((r["allocated_bytes"] for r in ranking), reverse=True))

    def test_report_accounts_for_sidecars_separately_and_skips_symlinks(self):
        if os.name == "nt":
            # Windows developer mode may forbid creating symlinks; the other assertions still run.
            link = None
        else:
            link = self.root / "alias.sqlite"
            link.symlink_to(self.db)
        report = storage.disk_report([("working", self.root)], tables=True)
        self.assertEqual(len(report["archives"]), 1)
        archive = report["archives"][0]
        self.assertEqual(archive["schema"], 7)
        self.assertIn("freelist_bytes", archive)
        self.assertGreater(archive["logical_bytes"], 0)
        self.assertGreater(report["volumes"][0]["available_bytes"], 0)
        if link is not None:
            self.assertTrue(link.is_symlink())
        wal = self.root / "run.sqlite-wal"
        wal.write_bytes(b"test journal")
        before = self.db.read_bytes()
        report = storage.disk_report([("working", self.root), ("working", self.root)], tables=True)
        self.assertEqual(report["by_kind"]["wal"]["apparent_bytes"], wal.stat().st_size)
        self.assertEqual(len(report["archives"]), 1)
        self.assertEqual(report["archives"][0]["detail_status"], "active_or_unsealed")
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse((self.root / "run.sqlite-shm").exists())

    def test_daily_growth_compares_same_roots_and_reports_a_negative_change(self):
        from radioinspector.archive_disk_usage import compare_reports

        previous = storage.disk_report([("tests", self.root)])
        current = copy.deepcopy(previous)
        previous["observed_at"] = "2026-11-21T12:00:00+00:00"
        current["observed_at"] = "2026-11-23T12:00:00+00:00"
        current["by_scope"]["tests"]["allocated_bytes"] -= 8192
        change = compare_reports(previous, current)
        self.assertEqual(change["by_scope"]["tests"]["net_bytes_per_day"], -4096)
        previous["roots"] = [["tests", "/different"]]
        with self.assertRaisesRegex(ValueError, "roots"):
            compare_reports(previous, current)

    def test_previous_inventory_must_have_versioned_totals_and_aware_time(self):
        from radioinspector.archive_disk_usage import compare_reports
        current = storage.disk_report([("tests", self.root)])
        for previous in ([], {"version": 1}, {**current, "observed_at": "2026-11-01T12:00:00"},
                         {**current, "by_scope": {"tests": {"allocated_bytes": "unknown"}}}):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                compare_reports(previous, current)
