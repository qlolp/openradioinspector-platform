"""Exercise release screening with synthetic assets, including renamed content."""

import hashlib
import subprocess
import sys
import tarfile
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

    def test_forbidden_archive_names_are_checked_for_links_and_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            forbidden = 'source/docs/commercial-help-texts.md'
            for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.DIRTYPE):
                with self.subTest(kind=kind):
                    package = root / 'sample.tar'
                    with tarfile.open(package, 'w') as archive:
                        item = tarfile.TarInfo(forbidden)
                        item.type = kind
                        item.linkname = 'source/allowed'
                        archive.addfile(item)
                    self.assertEqual([name for _, name in check_public_tree.artifact_violations(package, set())],
                                     [forbidden])

    def test_history_checks_every_forbidden_path_even_when_contents_also_have_an_allowed_name(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root)
            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
            git("init", "-q", "-b", "main")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            allowed = repo / "allowed"
            allowed.write_bytes(b"synthetic")
            git("add", ".")
            git("commit", "-qm", "Allowed")
            forbidden = repo / "docs/commercial-help-texts.md"
            forbidden.parent.mkdir()
            forbidden.write_bytes(allowed.read_bytes())
            git("add", ".")
            git("commit", "-qm", "Alias")
            git("rm", "-q", "docs/commercial-help-texts.md")
            git("commit", "-qm", "Remove alias")
            self.assertEqual(check_public_tree.violations(repo, set()), [])
            self.assertIn((git("rev-parse", "HEAD:allowed"), "docs/commercial-help-texts.md"),
                          check_public_tree.violations(repo, set(), history_from="main"))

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
