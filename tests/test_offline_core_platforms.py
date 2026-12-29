"""Other clients must reject the Linux-only assembler before any file/effect."""
import io
from contextlib import redirect_stderr
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.release import offline_core


class OfflineCoreDefaultBackend(unittest.TestCase):
    def test_default_backend_is_rust_and_python_remains_an_explicit_fallback(self):
        # Anchor at the filesystem root so the paths are absolute on Windows
        # and short enough for the supervisor socket limit.
        root = Path(Path.cwd().anchor) / "owned"
        release = root / "releases" / "0.4.0"
        data = root / "data"
        default = offline_core.backend_spec(release, data, 8770)
        fallback = offline_core.legacy_backend_spec(release, data, 8770)
        self.assertEqual(default["name"], "rust-core")
        self.assertEqual(default["program"], str(release / "bin/ori-core"))
        self.assertEqual(default["args"][:8], ["--mode", "live", "--data-dir", str(data), "--task-book", str(data / "tasks.json"), "--host", "127.0.0.1"])
        self.assertIn("--analysis-python", default["args"])
        self.assertIn(str(release / "runtimes/research/bin/python3"), default["args"])
        self.assertIn("--research-best-effort", default["args"])
        self.assertNotIn("--allow-serial", default["args"])
        self.assertEqual(fallback["name"], "legacy-python")
        self.assertEqual(fallback["program"], str(release / "runtimes/legacy/bin/python3"))
        self.assertNotEqual(default["program"], fallback["program"])


class OfflineCorePlatforms(unittest.TestCase):
    def test_unsupported_hosts_reject_before_reading_spec_or_publishing_payloads(self):
        for system in ("Windows", "Darwin"):
            with self.subTest(system=system), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                error = io.StringIO()
                with patch.object(offline_core.platform, "system", return_value=system), \
                     patch.object(offline_core, "build") as build, redirect_stderr(error):
                    status = offline_core.main(["build", "--spec", str(root / "absent.json"),
                        "--releases", str(root / "releases"), "--report-dir", str(root / "reports")])
                self.assertEqual(status, 1)
                self.assertIn("linux_only", error.getvalue())
                build.assert_not_called()
                self.assertEqual(list(root.iterdir()), [])
