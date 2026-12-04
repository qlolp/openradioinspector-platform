import tempfile
from pathlib import Path
import unittest

from tools.release import pilot_packages as pilot


class PilotPackageTests(unittest.TestCase):
    def test_staged_bytes_retry_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "pilot.dmg"
            source.write_bytes(b"first candidate")
            dest = root / "private" / "macos"
            sha = "a" * 40
            first = pilot.stage([source], dest, sha, "macos")
            self.assertEqual(pilot.stage([source], dest, sha, "macos"), first)
            source.write_bytes(b"second candidate")
            with self.assertRaisesRegex(ValueError, "different bytes"):
                pilot.stage([source], dest, sha, "macos")
            self.assertEqual((dest / source.name).read_bytes(), b"first candidate")
            with self.assertRaisesRegex(ValueError, "identity"):
                pilot.verify(dest, "b" * 40, "macos")
            (dest / source.name).write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "bytes differ"):
                pilot.verify(dest, sha, "macos")

    def test_android_requires_both_packages_and_rejects_extra_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk, aab = root / "field.apk", root / "field.aab"
            for file in (apk, aab):
                file.write_bytes(file.name.encode())
            dest = root / "private"
            with self.assertRaisesRegex(ValueError, "inventory"):
                pilot.stage([apk], dest, "c" * 40, "android")
            self.assertFalse(dest.exists())
            pilot.stage([apk, aab], dest, "c" * 40, "android")
            (dest / "unexpected").touch()
            with self.assertRaisesRegex(ValueError, "inventory"):
                pilot.verify(dest, "c" * 40, "android")
