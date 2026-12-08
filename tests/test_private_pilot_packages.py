import io
import json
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
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rustup"
            with patch.object(
                    toolchain.urllib.request, "urlopen", return_value=io.BytesIO(b"invalid manager")):
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    toolchain.fetch_rustup(path, "aarch64-apple-darwin", "0" * 64)
            self.assertFalse(path.exists())

            import hashlib
            payload = b"verified-rustup-binary"
            digest = hashlib.sha256(payload).hexdigest()
            path.write_bytes(b"stale-partial-download")
            with patch.object(
                    toolchain.urllib.request, "urlopen", return_value=io.BytesIO(payload)) as fetch:
                toolchain.fetch_rustup(path, "aarch64-apple-darwin", digest)
                self.assertEqual(fetch.call_count, 1)
                # Second run in a cached directory reuses the verified binary without FileExistsError.
                toolchain.fetch_rustup(path, "aarch64-apple-darwin", digest)
                self.assertEqual(fetch.call_count, 1)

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

    def test_developer_id_signing_is_macos_only_and_rejects_adhoc_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adhoc = root / "OpenRadioInspector-0.4.0-macos.rc.1-macos-arm64-adhoc.dmg"
            signed = root / "OpenRadioInspector-0.4.0-macos.rc.1-macos-arm64.dmg"
            adhoc.write_bytes(b"adhoc dmg")
            signed.write_bytes(b"signed dmg")
            sha = "d" * 40

            with self.assertRaisesRegex(ValueError, "only supported for macos"):
                pilot.stage([signed], root / "win", sha, "windows", signing="developer-id")

            with self.assertRaisesRegex(ValueError, "ad-hoc DMG"):
                pilot.stage([adhoc], root / "bad", sha, "macos", signing="developer-id")

            dest = root / "signed-macos"
            manifest = pilot.stage([signed], dest, sha, "macos", signing="developer-id")
            self.assertEqual(manifest["channel"], "developer-id-pilot")
            self.assertEqual(manifest["signing"], "developer-id")
            self.assertEqual(
                pilot.verify(dest, sha, "macos", signing="developer-id"), manifest
            )
            with self.assertRaisesRegex(ValueError, "identity"):
                pilot.verify(dest, sha, "macos", signing="engineering")

    def test_developer_id_build_fails_closed_without_credentials(self):
        sha = "e" * 40
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            with patch.object(pilot.subprocess, "check_output", side_effect=[sha, ""]), \
                    patch.object(pilot.platform, "system", return_value="Darwin"), \
                    patch.object(pilot.platform, "machine", return_value="arm64"), \
                    patch.dict(os.environ, {}, clear=True), \
                    patch.object(pilot.subprocess, "run") as run_mock:
                with self.assertRaisesRegex(ValueError, "ORI_MAC_CERT_SHA1"):
                    pilot.build("macos", sha, dest, signing="developer-id")
                run_mock.assert_not_called()

    def test_developer_id_build_provisions_and_cleans_ephemeral_keychain_and_verifies_frozen_manifest(self):
        sha = "f" * 40
        env = {
            "ORI_MAC_CERT_SHA1": "1" * 40,
            "ORI_MAC_TEAM_ID": "TEAM123456",
            "ORI_MAC_P12": "ZmFrZQ==",
            "ORI_MAC_P12_PASSWORD": "secret",
            "ORI_NOTARY_P8": "ZmFrZQ==",
            "ORI_NOTARY_KEY_ID": "KEY123",
            "ORI_NOTARY_ISSUER": "issuer-uuid",
        }
        for fail_build in (False, True):
            with self.subTest(fail_build=fail_build), tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "dest"
                calls = []

                def fake_run(cmd, cwd=None, env=None, check=False):
                    calls.append((list(cmd), dict(env or {})))
                    if "signing_keychain.py" in cmd[1] and cmd[2] == "prepare":
                        Path(env["GITHUB_ENV"]).write_text(
                            "ORI_NOTARY_KEYCHAIN=/tmp/kc\nORI_HOSTED_NOTARY_PROFILE=ori-release\n",
                            encoding="utf-8",
                        )
                    elif "build_personal_rc.py" in cmd[1]:
                        self.assertIn("--developer-id", cmd)
                        self.assertEqual(env.get("ORI_HOSTED_NOTARY_PROFILE"), "ori-release")
                        if fail_build:
                            raise RuntimeError("simulated notarization failure")
                        out_dir = Path(cmd[cmd.index("--output-dir") + 1])
                        (out_dir / "packages").mkdir(parents=True)
                        (out_dir / "packages" / "OpenRadioInspector-0.4.0-macos-arm64.dmg").write_bytes(b"signed-notarized")
                        (out_dir / "frozen").mkdir(parents=True)
                        (out_dir / "frozen" / "macos-manifest.json").write_text(
                            json.dumps({
                                "signing": {
                                    "kind": "developer-id",
                                    "hardened_runtime": True,
                                    "timestamp": True,
                                    "stapled": True,
                                }
                            }),
                            encoding="utf-8",
                        )

                with patch.object(pilot.subprocess, "check_output", side_effect=[sha, ""]), \
                        patch.object(pilot.platform, "system", return_value="Darwin"), \
                        patch.object(pilot.platform, "machine", return_value="arm64"), \
                        patch.dict(os.environ, env, clear=True), \
                        patch.object(pilot.subprocess, "run", side_effect=fake_run):
                    if fail_build:
                        with self.assertRaisesRegex(RuntimeError, "notarization"):
                            pilot.build("macos", sha, dest, signing="developer-id")
                        self.assertFalse(dest.exists())
                    else:
                        result = pilot.build("macos", sha, dest, signing="developer-id")
                        self.assertEqual(result["channel"], "developer-id-pilot")
                        self.assertEqual(result["signing"], "developer-id")
                actions = [c[0][2] for c in calls if "signing_keychain.py" in c[0][1]]
                self.assertEqual(actions, ["prepare", "cleanup"])
