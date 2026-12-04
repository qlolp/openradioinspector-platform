import io
import os
import tarfile
import tempfile
from pathlib import Path
import unittest
import zipfile
from unittest.mock import patch

from tools.release import pilot_packages as pilot
from tools.release import pilot_toolchain as toolchain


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

    def test_bootstrap_checksum_rejected_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                toolchain.urllib.request, "urlopen", return_value=io.BytesIO(b"invalid manager")):
            path = Path(tmp) / "rustup"
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                toolchain.fetch_rustup(path, "aarch64-apple-darwin", "0" * 64)

    def test_android_bootstrap_uses_only_private_toolchain_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            env = {"PATH": "", "RUSTUP_HOME": str(scratch / "existing")}
            with patch.object(toolchain.shutil, "which", return_value=None), \
                    patch.object(toolchain, "fetch_rustup") as download, \
                    patch.object(toolchain.subprocess, "run") as install:
                toolchain.prepare("android", scratch, env)
            download.assert_called_once()
            command = install.call_args.args[0]
            self.assertEqual(command[-2:], ["--target", "aarch64-linux-android"])
            self.assertIn("1.99.1-x86_64-unknown-linux-gnu", command)
            self.assertEqual(install.call_args.kwargs["cwd"], scratch)
            self.assertEqual(Path(env["CARGO_HOME"]).parent, scratch)
            self.assertEqual(Path(env["RUSTUP_HOME"]).parent, scratch)
            self.assertFalse((scratch / "existing").exists())

    def test_linux_packages_use_the_matching_private_node_distribution(self):
        for target, (arch, checksum) in toolchain.LINUX_NODE.items():
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                scratch = Path(tmp)
                env = {"PATH": ""}

                def download(url, path, expected):
                    self.assertEqual(expected, checksum)
                    self.assertTrue(url.endswith(f"linux-{arch}.tar.xz"))
                    member = tarfile.TarInfo(f"node-v{toolchain.NODE_VERSION}-linux-{arch}/bin/node")
                    member.mode = 0o755
                    with tarfile.open(path, "w:xz") as archive:
                        archive.addfile(member)

                with patch.object(toolchain, "fetch_verified", side_effect=download):
                    toolchain.prepare_package_node(target, scratch, env)
                self.assertTrue((Path(env["PATH"].split(os.pathsep)[0]) / "node").is_file())

    def test_windows_node_uses_verified_binaries_from_the_temporary_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)

            def make_zip(url, path, checksum):
                self.assertTrue(url.endswith("/node-v26.13.0-win-x64.zip"))
                self.assertEqual(len(checksum), 64)
                with zipfile.ZipFile(path, "w") as output:
                    for name in ("node.exe", "npm.cmd"):
                        output.writestr(f"node-v26.13.0-win-x64/{name}", name)

            with patch.object(toolchain, "fetch_verified", side_effect=make_zip):
                binary = toolchain.private_windows_node(scratch)
            self.assertEqual(binary.parent, scratch)
            self.assertEqual((binary / "node.exe").read_text(), "node.exe")

    def test_ios_uses_xcode_without_fetching_rust(self):
        with patch.object(toolchain, "fetch_rustup") as fetch:
            toolchain.prepare("ios", Path("."), {})
        fetch.assert_not_called()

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
