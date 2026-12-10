"""End-to-end synthetic tests for Gitea -> qlolp/openradioinspector-releases promotion."""
from __future__ import annotations

import hashlib
import http.server
import json
from pathlib import Path
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import zipfile

from tools.release import (
    gitea_pilot_release as gitea_pub,
    gitea_storefront as bridge,
    pilot_packages,
    storefront,
)


REV = "a" * 40
PUB_REV = "b" * 40
REPO = "evgeny/openradioinspector-migration-pilot"
TOKEN = "synthetic-gitea-bridge-token"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _BridgeGiteaState:
    def __init__(self, *, private: bool = True, main_protected: bool = True):
        self.private = private
        self.main_protected = main_protected
        self.commits = {REV}
        self.releases: dict[int, dict] = {}
        self.assets: dict[tuple[int, str], bytes] = {}
        self.next_id = 200


def _start_bridge_gitea(state: _BridgeGiteaState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _send_json(self, code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth(self) -> bool:
            if self.headers.get("Authorization") != f"token {TOKEN}":
                self._send_json(401, {"message": "unauthorized"})
                return False
            return True

        def do_GET(self):
            if not self._auth():
                return
            parsed = urlsplit(self.path)
            base = f"/git/api/v1/repos/{REPO}"
            if parsed.path == base:
                return self._send_json(200, {"full_name": REPO, "private": state.private})
            if parsed.path == f"{base}/branches/main":
                return self._send_json(200, {
                    "name": "main",
                    "protected": state.main_protected,
                    "commit": {"id": REV},
                })
            if parsed.path.startswith(f"{base}/git/commits/"):
                csha = parsed.path.removeprefix(f"{base}/git/commits/")
                if csha in state.commits:
                    return self._send_json(200, {"sha": csha})
                return self._send_json(404, {"message": "not found"})
            if parsed.path.startswith(f"{base}/releases/tags/"):
                tag = parsed.path.removeprefix(f"{base}/releases/tags/")
                for rel in state.releases.values():
                    if rel["tag_name"] == tag:
                        return self._send_json(200, rel)
                return self._send_json(404, {"message": "not found"})
            if parsed.path.startswith("/git/downloads/"):
                rid_s, name = parsed.path.removeprefix("/git/downloads/").split("/", 1)
                key = (int(rid_s), name)
                if key not in state.assets:
                    return self._send_json(404, {"message": "missing"})
                data = state.assets[key]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self._send_json(404, {"message": parsed.path})

        def do_POST(self):
            if not self._auth():
                return
            parsed = urlsplit(self.path)
            base = f"/git/api/v1/repos/{REPO}"
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if parsed.path == f"{base}/releases":
                payload = json.loads(body.decode("utf-8"))
                state.next_id += 1
                rid = state.next_id
                rel = {
                    "id": rid,
                    "tag_name": payload["tag_name"],
                    "target_commitish": payload["target_commitish"],
                    "name": payload["name"],
                    "body": payload["body"],
                    "draft": bool(payload.get("draft", False)),
                    "prerelease": bool(payload.get("prerelease", False)),
                    "html_url": f"http://127.0.0.1:{self.server.server_port}/git/{REPO}/releases/tag/{payload['tag_name']}",
                    "assets": [],
                }
                state.releases[rid] = rel
                return self._send_json(201, rel)
            if parsed.path.startswith(f"{base}/releases/") and parsed.path.endswith("/assets"):
                rid = int(parsed.path.split("/")[-2])
                name = parse_qs(parsed.query)["name"][0]
                boundary = self.headers["Content-Type"].split("boundary=", 1)[1].encode("ascii")
                marker = b"\r\n\r\n"
                start = body.index(marker) + len(marker)
                end = body.rindex(b"\r\n--" + boundary + b"--")
                raw = body[start:end]
                state.assets[(rid, name)] = raw
                asset = {
                    "id": len(state.assets),
                    "name": name,
                    "size": len(raw),
                    "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/git/downloads/{rid}/{name}",
                }
                state.releases[rid]["assets"].append(asset)
                return self._send_json(201, asset)
            self._send_json(404, {"message": parsed.path})

        def do_PATCH(self):
            if not self._auth():
                return
            parsed = urlsplit(self.path)
            rid = int(parsed.path.rsplit("/", 1)[-1])
            patch_data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8"))
            state.releases[rid].update(patch_data)
            return self._send_json(200, state.releases[rid])

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_port}/git"


class GiteaStorefrontBridgeTests(unittest.TestCase):
    def _seed_gitea_release(self, root: Path, server_url: str, platform: str, signing: str, gitea_tag: str, *, draft: bool = False, override_filename: str | None = None) -> tuple[str, bytes]:
        src = root / f"src-{gitea_tag}"
        src.mkdir(parents=True)
        filename = override_filename or (
            pilot_packages.DISTRIBUTION_ARTIFACTS[platform]
            if signing != "engineering"
            else f"OpenRadioInspector-0.4.0-{platform}-adhoc.dmg"
        )
        raw = f"verified-binary-{platform}-{signing}".encode("ascii")
        pkg = src / filename
        pkg.write_bytes(raw)
        staged = root / f"staged-{gitea_tag}"
        pilot_packages.stage([pkg], staged, REV, platform, signing=signing)
        published = gitea_pub.publish_release(
            staged,
            REV,
            platform,
            server=server_url,
            repo=REPO,
            tag=gitea_tag,
            token=TOKEN,
            require_signing=signing if signing != "engineering" else None,
            draft=draft,
            allow_loopback_http=True,
        )
        return published["sha256sums_sha256"], raw

    def test_single_platform_rc_and_multi_platform_stable_projection_strip_private_files(self):
        state = _BridgeGiteaState()
        srv, url = _start_bridge_gitea(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                mac_sums, mac_bytes = self._seed_gitea_release(root, url, "macos", "developer-id", "pilot-mac-1")
                win_sums, win_bytes = self._seed_gitea_release(root, url, "windows", "authenticode", "pilot-win-1")
                pi_sums, pi_bytes = self._seed_gitea_release(root, url, "pi", "distribution", "pilot-pi-1")

                client = gitea_pub.GiteaClient(url, REPO, TOKEN, allow_loopback_http=True)

                mac_out = root / "public-mac-rc"
                pub_mac_sums = bridge.prepare_from_gitea(
                    client,
                    tag="v0.4.0-macos.rc.1",
                    source_revision=REV,
                    sources={"macos": ("pilot-mac-1", mac_sums)},
                    destination=mac_out,
                )
                self.assertEqual(
                    sorted(p.name for p in mac_out.iterdir()),
                    sorted(["OpenRadioInspector-0.4.0-macos-arm64.dmg", "release.json", "SHA256SUMS"]),
                )
                self.assertFalse((mac_out / "pilot.json").exists())
                self.assertEqual((mac_out / "OpenRadioInspector-0.4.0-macos-arm64.dmg").read_bytes(), mac_bytes)
                self.assertTrue(storefront.check_public(mac_out, "v0.4.0-macos.rc.1", REV, pub_mac_sums))

                stable_out = root / "public-v040"
                pub_stable_sums = bridge.prepare_from_gitea(
                    client,
                    tag="v0.4.0",
                    source_revision=REV,
                    sources={
                        "macos": ("pilot-mac-1", mac_sums),
                        "windows": ("pilot-win-1", win_sums),
                        "pi": ("pilot-pi-1", pi_sums),
                    },
                    destination=stable_out,
                )
                self.assertFalse(storefront.check_public(stable_out, "v0.4.0", REV, pub_stable_sums))
                self.assertEqual((stable_out / "OpenRadioInspector-0.4.0-windows-x64.exe").read_bytes(), win_bytes)
                self.assertEqual((stable_out / "OpenRadioInspector-0.4.0-pi-arm64.deb").read_bytes(), pi_bytes)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_engineering_draft_unprotected_or_public_gitea_sources_are_refused(self):
        state = _BridgeGiteaState()
        srv, url = _start_bridge_gitea(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                eng_sums, _ = self._seed_gitea_release(root, url, "macos", "engineering", "pilot-mac-adhoc")
                eng_canon_sums, _ = self._seed_gitea_release(
                    root, url, "macos", "engineering", "pilot-mac-eng-canonical",
                    override_filename="OpenRadioInspector-0.4.0-macos-arm64.dmg",
                )
                draft_sums, _ = self._seed_gitea_release(root, url, "macos", "developer-id", "pilot-mac-draft", draft=True)
                good_sums, _ = self._seed_gitea_release(root, url, "macos", "developer-id", "pilot-mac-good")
                client = gitea_pub.GiteaClient(url, REPO, TOKEN, allow_loopback_http=True)

                with self.assertRaisesRegex(ValueError, "OpenRadioInspector-0.4.0-macos-arm64.dmg"):
                    bridge.prepare_from_gitea(
                        client,
                        tag="v0.4.0-macos.rc.1",
                        source_revision=REV,
                        sources={"macos": ("pilot-mac-adhoc", eng_sums)},
                        destination=root / "out-adhoc",
                    )
                self.assertFalse((root / "out-adhoc").exists())

                with self.assertRaisesRegex(ValueError, "developer-id"):
                    bridge.prepare_from_gitea(
                        client,
                        tag="v0.4.0-macos.rc.1",
                        source_revision=REV,
                        sources={"macos": ("pilot-mac-eng-canonical", eng_canon_sums)},
                        destination=root / "out-eng-canon",
                    )
                self.assertFalse((root / "out-eng-canon").exists())

                with self.assertRaisesRegex(ValueError, "draft"):
                    bridge.prepare_from_gitea(
                        client,
                        tag="v0.4.0-macos.rc.1",
                        source_revision=REV,
                        sources={"macos": ("pilot-mac-draft", draft_sums)},
                        destination=root / "out-draft",
                    )

                with self.assertRaisesRegex(ValueError, "differs from approved"):
                    bridge.prepare_from_gitea(
                        client,
                        tag="v0.4.0-macos.rc.1",
                        source_revision=REV,
                        sources={"macos": ("pilot-mac-good", "f" * 64)},
                        destination=root / "out-bad-sums",
                    )

                state.main_protected = False
                with self.assertRaisesRegex(ValueError, "protected"):
                    bridge.prepare_from_gitea(
                        client,
                        tag="v0.4.0-macos.rc.1",
                        source_revision=REV,
                        sources={"macos": ("pilot-mac-good", good_sums)},
                        destination=root / "out-unprot",
                    )
                state.main_protected = True

                state.private = False
                with self.assertRaisesRegex(ValueError, "private"):
                    bridge.prepare_from_gitea(
                        client,
                        tag="v0.4.0-macos.rc.1",
                        source_revision=REV,
                        sources={"macos": ("pilot-mac-good", good_sums)},
                        destination=root / "out-pub",
                    )
        finally:
            srv.shutdown()
            srv.server_close()

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen required for Ed25519 witness verification")
    def test_ed25519_operator_witness_signature_is_verified_and_tampering_fails_closed(self):
        state = _BridgeGiteaState()
        srv, url = _start_bridge_gitea(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                mac_sums, mac_bytes = self._seed_gitea_release(root, url, "macos", "developer-id", "pilot-mac-signed")
                key_path = root / "operator_ed25519"
                other_key = root / "other_ed25519"
                for kp in (key_path, other_key):
                    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(kp)], check=True)

                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps({
                    "platform": "macos",
                    "source_revision": REV,
                    "artifact_sha256": sha256_bytes(mac_bytes),
                    "protocol_passed": True,
                }), encoding="utf-8")
                subprocess.run([
                    "ssh-keygen", "-Y", "sign", "-f", str(key_path),
                    "-n", "github.com/qlolp/openradioinspector-app/0.4.0-acceptance/macos",
                    str(receipt_path),
                ], check=True)
                sig_path = root / "receipt.json.sig"
                pub_key = (root / "operator_ed25519.pub").read_text(encoding="utf-8").strip()
                wrong_pub = (root / "other_ed25519.pub").read_text(encoding="utf-8").strip()

                client = gitea_pub.GiteaClient(url, REPO, TOKEN, allow_loopback_http=True)
                out_ok = root / "out-witness-ok"
                bridge.prepare_from_gitea(
                    client,
                    tag="v0.4.0-macos.rc.1",
                    source_revision=REV,
                    sources={"macos": ("pilot-mac-signed", mac_sums)},
                    destination=out_ok,
                    witnesses={"macos": {"receipt": receipt_path, "signature": sig_path, "public_key": pub_key}},
                )
                self.assertFalse((out_ok / "receipt.json").exists())

                with self.assertRaisesRegex(ValueError, "signature did not verify"):
                    bridge.prepare_from_gitea(
                        client,
                        tag="v0.4.0-macos.rc.1",
                        source_revision=REV,
                        sources={"macos": ("pilot-mac-signed", mac_sums)},
                        destination=root / "out-wrong-key",
                        witnesses={"macos": {"receipt": receipt_path, "signature": sig_path, "public_key": wrong_pub}},
                    )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_download_larger_than_the_gitea_manifest_stops_reading(self):
        state = _BridgeGiteaState()
        srv, url = _start_bridge_gitea(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                mac_sums, mac_bytes = self._seed_gitea_release(root, url, "macos", "developer-id", "pilot-mac-big")
                canonical = pilot_packages.DISTRIBUTION_ARTIFACTS["macos"]
                release = next(rel for rel in state.releases.values() if rel["tag_name"] == "pilot-mac-big")
                pkg_asset = next(row for row in release["assets"] if row["name"] == canonical)
                pkg_asset["size"] = len(mac_bytes)
                state.assets[(release["id"], canonical)] = mac_bytes + b"EXTRA!"

                client = gitea_pub.GiteaClient(url, REPO, TOKEN, allow_loopback_http=True)
                with self.assertRaisesRegex(ValueError, "exceeded the Gitea manifest"):
                    bridge.fetch_verified_gitea_package(
                        client,
                        platform="macos",
                        gitea_tag="pilot-mac-big",
                        source_revision=REV,
                        approved_sums_sha256=mac_sums,
                        work_dir=root,
                    )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_android_bundle_projection_and_denylist_scan_and_history_separation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "android-bundle"
            bundle.mkdir()
            apk_name = "OpenRadioInspector-Field-0.1.0-17-universal.apk"
            apk_path = bundle / apk_name
            with zipfile.ZipFile(apk_path, "w") as zf:
                zf.writestr("classes.dex", b"clean-dex-bytes")
            apk_bytes = apk_path.read_bytes()
            apk_sha = sha256_bytes(apk_bytes)
            (bundle / "android-field-acceptance.json").write_text('{"private":true}', encoding="utf-8")
            rel_record = {
                "source_revision": REV,
                "version_name": "0.1.0",
                "version_code": 17,
                "application_id": "org.openradioinspector.field",
                "apk": apk_name,
                "apk_bytes": len(apk_bytes),
                "apk_sha256": apk_sha,
                "play_cert_sha256": "9" * 64,
            }
            (bundle / "android-field-release.json").write_text(json.dumps(rel_record), encoding="utf-8")
            digests = {
                name: sha256_bytes((bundle / name).read_bytes())
                for name in (apk_name, "android-field-acceptance.json", "android-field-release.json")
            }
            sums_raw = gitea_pub.format_sha256sums(digests)
            (bundle / "SHA256SUMS").write_bytes(sums_raw)
            approved = sha256_bytes(sums_raw)

            pub_android = root / "public-android"
            pub_sums = bridge.prepare_android_from_directory(
                bundle,
                tag="android-field-v0.1.0",
                source_revision=REV,
                approved_sums_sha256=approved,
                destination=pub_android,
            )
            self.assertEqual(
                sorted(p.name for p in pub_android.iterdir()),
                sorted([apk_name, "release.json", "SHA256SUMS"]),
            )
            self.assertFalse((pub_android / "android-field-acceptance.json").exists())

            # Public revision equal to private source revision must always fail closed.
            with self.assertRaisesRegex(ValueError, "source history must remain private"):
                bridge.publish_to_storefront(
                    pub_android,
                    tag="android-field-v0.1.0",
                    source_revision=REV,
                    public_sums_sha256=pub_sums,
                    public_revision=REV,
                    skip_download_verify=True,
                )

            # Denylisted blob inside an archive must fail closed before publication.
            bad_zip = root / "bad.apk"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("docs/commercial-help-texts.md", b"forbidden")
            with self.assertRaisesRegex(ValueError, "forbidden or denylisted"):
                bridge.scan_public_binary(bad_zip)

            # Valid publish_to_storefront delegates through PublicRepository and require_prior.
            fake_target = unittest.mock.MagicMock()
            fake_target.base = "repos/qlolp/openradioinspector-releases/"
            fake_target.publish_files.return_value = {
                "html_url": "https://github.com/qlolp/openradioinspector-releases/releases/tag/android-field-v0.1.0"
            }
            with patch.object(storefront, "PublicRepository", return_value=fake_target), \
                    patch.object(bridge.publish, "github", return_value=[[]]):
                published = bridge.publish_to_storefront(
                    pub_android,
                    tag="android-field-v0.1.0",
                    source_revision=REV,
                    public_sums_sha256=pub_sums,
                    public_revision=PUB_REV,
                    skip_download_verify=True,
                )
            self.assertIn("android-field-v0.1.0", published["html_url"])
            fake_target.publish_files.assert_called_once()


if __name__ == "__main__":
    unittest.main()
