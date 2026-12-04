"""Rehearsal preserves allowed revisions and never resurrects a superseded blob."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.release.rehearse_cleanup import filter_repo_executable


class HistoryRehearsalTests(unittest.TestCase):
    def test_finds_console_script_without_activating_venv(self):
        with tempfile.TemporaryDirectory() as scripts:
            path = Path(scripts) / ("git-filter-repo.exe" if os.name == "nt" else "git-filter-repo")
            path.touch(mode=0o700)
            with patch("sysconfig.get_path", return_value=scripts), patch.dict(os.environ, PATH=""):
                self.assertEqual(Path(filter_repo_executable()), path)

    @unittest.skipUnless(filter_repo_executable(), "requires git-filter-repo")
    def test_excluding_new_contents_does_not_resurrect_an_older_file(self):
        script = Path(__file__).resolve().parents[1] / "tools/release/rehearse_cleanup.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "source"
            repo.mkdir()
            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
            git("init", "-q", "-b", "main")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            (repo / "retained").write_text("own content")
            (repo / "empty").touch()
            path = repo / "changed"
            path.write_text("earlier allowed version")
            git("add", ".")
            git("commit", "-qm", "Original")
            git("tag", "original")
            path.write_text("synthetic excluded version")
            git("add", ".")
            git("commit", "-qm", "Superseding version")
            original = git("rev-parse", "HEAD")
            blocked = root / "registry"
            blocked.write_text(git("rev-parse", "HEAD:changed") + "\n")
            output = root / "rehearsal"
            result = subprocess.run([sys.executable, str(script), str(repo), str(output),
                                     "--blocked-blobs", str(blocked)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(git("rev-parse", "HEAD"), original)
            repo = output / "clean.git"
            self.assertEqual(git("ls-tree", "--name-only", "main").splitlines(), ["empty", "retained"])
            self.assertEqual(git("show", "original:changed"), "earlier allowed version")
