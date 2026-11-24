import platform
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.ci import gitea_native


class GiteaNativeTests(unittest.TestCase):
    def test_native_platform_must_match_the_queue_label(self):
        with patch.object(platform, "system", return_value="Linux"), patch.object(platform, "machine", return_value="aarch64"):
            gitea_native.require_host("linux-arm64")
            for lane in ("linux-x64", "windows-x64", "macos-arm64"):
                with self.assertRaisesRegex(ValueError, "runner"):
                    gitea_native.require_host(lane)

    def test_linux_windows_and_xcode_keep_their_normal_checks(self):
        dest = Path("reports")
        suites = {lane: gitea_native.commands(lane, dest) for lane in gitea_native.HOSTS}
        self.assertEqual(suites["linux-arm64"][0][0:2], ["xvfb-run", "-a"])
        self.assertIn("tests.test_windows_audio_stream.AudioCancellationTests", suites["windows-x64"][0])
        self.assertEqual(suites["macos-arm64"][0], ["bash", "macos/ci/select-xcode.sh"])
        self.assertTrue(any("--swift" in cmd and "macos/ci/native_ci.py" in cmd for cmd in suites["macos-arm64"]))
        for lane, commands in suites.items():
            with self.subTest(lane=lane):
                self.assertTrue(any("tests.run_release_checks" in cmd for cmd in commands))
                self.assertIn("tests.modernization_baseline", commands[-1])

    def test_mismatched_source_or_reused_output_cannot_generate_passing_receipt(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(gitea_native, "require_host"), patch.object(gitea_native, "checkout_revision", return_value="a" * 40):
                with self.assertRaisesRegex(ValueError, "revision"):
                    gitea_native.run("linux-x64", root, "b"*40, root/"out")
                (root/"out").mkdir()
                with self.assertRaises(FileExistsError):
                    gitea_native.run("linux-x64", root, "a"*40, root/"out")
