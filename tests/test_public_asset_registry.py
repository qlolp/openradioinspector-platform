"""Exercise release screening with synthetic assets, including renamed content."""

import hashlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from tools.release import check_public_tree


class CandidateSourceTests(unittest.TestCase):
    def test_deferred_directory_inside_a_packaged_source_root(self):
        with tempfile.TemporaryDirectory() as root:
            package = Path(root) / "public.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("source/docs/images/rinspectorrt-light/changed.png", b"synthetic")
            self.assertEqual(len(check_public_tree.artifact_violations(package, set())), 1)

    def test_cli_scans_both_registries_by_default(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            checker = directory / "check_public_tree.py"
            checker.write_bytes(Path(check_public_tree.__file__).read_bytes())
            (directory / "blocked-blobs.txt").write_text("")
            fixture = b"synthetic deferred screenshot"
            oid = hashlib.sha1(b"blob " + str(len(fixture)).encode() + b"\0" + fixture).hexdigest()
            (directory / "deferred-source-blobs.txt").write_text(oid + "\n")
            staged = directory / "staged"
            staged.mkdir()
            (staged / "different-name.bin").write_bytes(fixture)
            result = subprocess.run([sys.executable, str(checker), "--directory", str(staged),
                                     "--summary-only"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Matched entries: 1", result.stdout)
            self.assertNotIn("different-name", result.stdout)
