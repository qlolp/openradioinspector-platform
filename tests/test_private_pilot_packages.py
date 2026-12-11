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

    def test_engineering_debian_rc_names_with_tilde_are_staged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "2" * 40
            for target, name in (
                ("pi", "openradioinspector-pi-rc_0.4.0~rc.1-1_arm64.deb"),
                ("linux-amd64", "openradioinspector-linux_0.4.0~rc.1-1_amd64.deb"),
            ):
                deb = root / name
                deb.write_bytes(b"engineering-deb-" + target.encode())
                dest = root / f"engineering-{target}"
                manifest = pilot.stage([deb], dest, sha, target)
                self.assertEqual(manifest["files"][0]["name"], name)
                self.assertEqual(pilot.verify(dest, sha, target), manifest)
            traversal = root / "escape"
            traversal.mkdir()
            (traversal / "pilot.json").write_text(json.dumps({
                "channel": "engineering-pilot", "platform": "linux-amd64", "source_sha": sha,
                "files": [{"name": "../x~y.deb", "bytes": 1, "sha256": "0" * 64}],
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unexpected pilot (inventory|filename)"):
                pilot.verify(traversal, sha, "linux-amd64")

    def test_authenticode_and_distribution_signing_modes_and_fail_closed_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sha = "1" * 40
            win_exe = root / "OpenRadioInspector-0.4.0-windows-x64.exe"
            win_exe.write_bytes(b"signed-windows-nsis")
            wrong_win = root / "OpenRadioInspector-0.4.0-rc1-windows.exe"
            wrong_win.write_bytes(b"wrong-name")

            with self.assertRaisesRegex(ValueError, "only supported for windows"):
                pilot.stage([win_exe], root / "bad-target", sha, "macos", signing="authenticode")
            with self.assertRaisesRegex(ValueError, "must be named"):
                pilot.stage([wrong_win], root / "bad-name", sha, "windows", signing="authenticode")

            win_dest = root / "win-auth"
            win_manifest = pilot.stage([win_exe], win_dest, sha, "windows", signing="authenticode")
            self.assertEqual(win_manifest["channel"], "authenticode-pilot")
            self.assertEqual(win_manifest["signing"], "authenticode")
            self.assertEqual(pilot.verify(win_dest, sha, "windows", signing="authenticode"), win_manifest)

            for target, name in (
                ("pi", "OpenRadioInspector-0.4.0-pi-arm64.deb"),
                ("linux-amd64", "OpenRadioInspector-0.4.0-linux-amd64.deb"),
            ):
                deb = root / name
                deb.write_bytes(b"deb-bytes-" + target.encode())
                dest = root / f"dist-{target}"
                m = pilot.stage([deb], dest, sha, target, signing="distribution")
                self.assertEqual(m["channel"], "distribution-pilot")
                self.assertEqual(m["signing"], "debian-sha256")
                self.assertEqual(pilot.verify(dest, sha, target, signing="distribution"), m)

    def test_authenticode_build_requires_credentials_and_verifies_frozen_manifest(self):
        sha = "2" * 40
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "win-out"
            with patch.object(pilot.subprocess, "check_output", side_effect=[sha, ""]), \
                    patch.object(pilot.platform, "system", return_value="Windows"), \
                    patch.object(pilot.platform, "machine", return_value="AMD64"), \
                    patch.dict(os.environ, {}, clear=True), \
                    patch.object(pilot.subprocess, "run") as run_mock:
                with self.assertRaisesRegex(ValueError, "ORI_WINDOWS_TIMESTAMP_URL"):
                    pilot.build("windows", sha, dest, signing="authenticode")
                run_mock.assert_not_called()

            env = {
                "ORI_WINDOWS_SIGNING_PROVIDER": "azure",
                "ORI_WINDOWS_TIMESTAMP_URL": "http://timestamp.acs.microsoft.com",
                "ORI_WINDOWS_CERT_SUBJECT": "CN=OpenRadioInspector",
                "ORI_AZURE_SIGNING_ENDPOINT": "https://eus.codesigning.azure.net",
                "ORI_AZURE_SIGNING_ACCOUNT": "ori-acct",
                "ORI_AZURE_SIGNING_PROFILE": "ori-public",
                "PATH": "/fake/bin",
            }
            calls = []

            def fake_which(cmd, path=None):
                return f"/fake/bin/{cmd}" if cmd in ("npm.cmd", "pwsh") else None

            def fake_run(cmd, cwd=None, env=None, check=False):
                calls.append(list(cmd))
                if any("build_signed.ps1" in part for part in cmd):
                    out_dir = Path(cmd[cmd.index("-Output") + 1])
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / "OpenRadioInspector-0.4.0-windows-x64.exe").write_bytes(b"authenticode-exe")
                    (out_dir / "windows-manifest.json").write_text(
                        json.dumps({
                            "signing": {
                                "kind": "authenticode",
                                "certificate_sha1": "a" * 40,
                                "timestamp": "RFC3161-SHA256",
                                "verified": ["ori-core", "ori-supervisor", "ui", "nsis"],
                            }
                        }),
                        encoding="utf-8",
                    )

            with patch.object(pilot.subprocess, "check_output", side_effect=[sha, ""]), \
                    patch.object(pilot.platform, "system", return_value="Windows"), \
                    patch.object(pilot.platform, "machine", return_value="AMD64"), \
                    patch.object(pilot.shutil, "which", side_effect=fake_which), \
                    patch.dict(os.environ, env, clear=True), \
                    patch.object(pilot.subprocess, "run", side_effect=fake_run):
                result = pilot.build("windows", sha, dest, signing="authenticode")
                self.assertEqual(result["channel"], "authenticode-pilot")
                self.assertEqual(result["signing"], "authenticode")
                self.assertTrue(any("azure-signing.ps1" in " ".join(c) for c in calls))
                self.assertTrue(any("build_signed.ps1" in " ".join(c) for c in calls))
