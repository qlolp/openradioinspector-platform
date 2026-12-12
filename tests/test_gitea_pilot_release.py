"""Synthetic local-HTTP tests for private Gitea pilot release publication."""
from __future__ import annotations

import http.server
import io
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, quote, unquote, urlsplit

from tools.release import gitea_pilot_release as publisher, pilot_packages


REV = "a" * 40
REPO = "evgeny/openradioinspector-migration-pilot"
TOKEN = "synthetic-gitea-pilot-token"


def _make_staged_macos(root: Path, *, filename: str = "OpenRadioInspector-0.4.0-arm64.dmg", signing: str | None = None) -> Path:
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    pkg = src / filename
    pkg.write_bytes(b"synthetic-dmg-bytes-0123456789")
    staged = root / "staged"
    if signing == "developer-id":
        pilot_packages.stage([pkg], staged, REV, "macos", signing="developer-id")
        return staged
    pilot_packages.stage([pkg], staged, REV, "macos")
    if signing is not None:
        manifest_path = staged / "pilot.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["signing"] = signing
        manifest_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return staged


class _FakeGiteaState:
    def __init__(self, *, private: bool = True, has_commit: bool = True, corrupt_download: str | None = None, redirect_once: bool = False):
        self.private = private
        self.has_commit = has_commit
        self.corrupt_download = corrupt_download
        self.redirect_once = redirect_once
        self.releases: dict[int, dict] = {}
        self.assets: dict[tuple[int, str], bytes] = {}
        self.next_id = 100
        self.seen_tokens: list[str] = []


def _start_fake_gitea(state: _FakeGiteaState):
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

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            state.seen_tokens.append(auth)
            if auth != f"token {TOKEN}":
                self._send_json(401, {"message": "unauthorized"})
                return False
            return True

        def do_GET(self):
            if not self._check_auth():
                return
            if state.redirect_once:
                self.send_response(302)
                self.send_header("Location", "https://evil.invalid/steal")
                self.end_headers()
                return
            parsed = urlsplit(self.path)
            base = f"/git/api/v1/repos/{REPO}"
            if parsed.path == base:
                return self._send_json(200, {"full_name": REPO, "private": state.private})
            if parsed.path == f"{base}/git/commits/{REV}":
                if state.has_commit:
                    return self._send_json(200, {"sha": REV})
                return self._send_json(404, {"message": "not found"})
            if parsed.path.startswith(f"{base}/releases/tags/"):
                tag = parsed.path.removeprefix(f"{base}/releases/tags/")
                for rel in state.releases.values():
                    if rel["tag_name"] == tag:
                        return self._send_json(200, rel)
                return self._send_json(404, {"message": "not found"})
            if parsed.path.startswith("/git/downloads/"):
                parts = parsed.path.removeprefix("/git/downloads/").split("/", 1)
                key = (int(parts[0]), unquote(parts[1]))
                if key not in state.assets:
                    return self._send_json(404, {"message": "missing asset"})
                data = state.assets[key]
                if state.corrupt_download == key[1]:
                    data = b"X" + data[1:]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self._send_json(404, {"message": f"unknown route {parsed.path}"})

        def do_POST(self):
            if not self._check_auth():
                return
            parsed = urlsplit(self.path)
            base = f"/git/api/v1/repos/{REPO}"
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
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
                ctype = self.headers.get("Content-Type", "")
                boundary = ctype.split("boundary=", 1)[1].encode("ascii")
                marker = b"--" + boundary
                parts = body.split(marker)
                part = parts[1]
                _, _, payload = part.partition(b"\r\n\r\n")
                data = payload[:-2]  # strip trailing CRLF before closing boundary
                state.assets[(rid, name)] = data
                asset = {
                    "id": len(state.releases[rid]["assets"]) + 1,
                    "name": name,
                    "size": len(data),
                    "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/git/downloads/{rid}/{quote(name)}",
                }
                state.releases[rid]["assets"].append(asset)
                return self._send_json(201, asset)
            self._send_json(404, {"message": f"unknown POST {parsed.path}"})

        def do_PATCH(self):
            if not self._check_auth():
                return
            parsed = urlsplit(self.path)
            base = f"/git/api/v1/repos/{REPO}"
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if parsed.path.startswith(f"{base}/releases/"):
                rid = int(parsed.path.rsplit("/", 1)[1])
                rel = state.releases[rid]
                rel.update(payload)
                return self._send_json(200, rel)
            self._send_json(404, {"message": f"unknown PATCH {parsed.path}"})

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}/git"


class GiteaPilotReleaseTests(unittest.TestCase):
    def test_validation_rejects_github_http_credentials_and_bad_tags(self):
        for bad_url in (
            "https://github.com",
            "https://api.github.com",
            "http://gitea.local/git",
            "https://user:secret@gitea.local/git",
            "https://gitea.local/git?foo=1",
        ):
            with self.subTest(url=bad_url), self.assertRaises(publisher.GiteaReleaseError):
                publisher.validate_server_url(bad_url)
        self.assertEqual(publisher.validate_server_url("https://gitea.local/git/"), "https://gitea.local/git")
        for bad_tag in ("../v1", "a/b", "", "-bad"):
            with self.subTest(tag=bad_tag), self.assertRaises(publisher.GiteaReleaseError):
                publisher.validate_tag(bad_tag)

    def test_plan_and_signing_policy_reject_adhoc_when_developer_id_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adhoc = _make_staged_macos(root / "adhoc", filename="OpenRadioInspector-0.4.0-arm64-adhoc.dmg", signing="adhoc")
            with self.assertRaisesRegex(publisher.GiteaReleaseError, "developer-id"):
                publisher.plan_release(
                    adhoc, REV, "macos",
                    server="https://gitea.example.net/git", repo=REPO, tag="v0.4.0-pilot.1",
                    require_signing="developer-id",
                )
            signed = _make_staged_macos(root / "signed", filename="OpenRadioInspector-0.4.0-arm64.dmg", signing="developer-id")
            receipt = root / "hardware-receipt.json"
            receipt.write_text(json.dumps({"hardware_tested": False, "source_sha": REV}), encoding="utf-8")
            plan = publisher.plan_release(
                signed, REV, "macos",
                server="https://gitea.example.net/git", repo=REPO, tag="v0.4.0-pilot.1",
                require_signing="developer-id", acceptance_receipt=receipt,
            )
            names = [row["name"] for row in plan["files"]]
            self.assertEqual(names, ["OpenRadioInspector-0.4.0-arm64.dmg", "pilot.json", "hardware-receipt.json", "SHA256SUMS"])
            self.assertTrue(plan["prerelease"])
            self.assertFalse(plan["draft"])

            # Real engineering builds omit `signing` (or set `signing="engineering"`) on `-adhoc.dmg`.
            real_eng = _make_staged_macos(
                root / "real-eng",
                filename="OpenRadioInspector-0.4.0-arm64-adhoc.dmg",
                signing=None,
            )
            for required in ("adhoc", "engineering"):
                eng_plan = publisher.plan_release(
                    real_eng, REV, "macos",
                    server="https://gitea.example.net/git", repo=REPO, tag="v0.4.0-pilot.eng",
                    require_signing=required,
                )
                self.assertIsNone(eng_plan["signing"])

            explicit_eng = _make_staged_macos(
                root / "explicit-eng",
                filename="OpenRadioInspector-0.4.0-arm64-adhoc.dmg",
                signing="engineering",
            )
            self.assertEqual(
                publisher.plan_release(
                    explicit_eng, REV, "macos",
                    server="https://gitea.example.net/git", repo=REPO, tag="v0.4.0-pilot.eng2",
                    require_signing="adhoc",
                )["signing"],
                "engineering",
            )

            unlabeled = _make_staged_macos(
                root / "unlabeled",
                filename="OpenRadioInspector-0.4.0-arm64.dmg",
                signing=None,
            )
            with self.assertRaisesRegex(publisher.GiteaReleaseError, "adhoc"):
                publisher.plan_release(
                    unlabeled, REV, "macos",
                    server="https://gitea.example.net/git", repo=REPO, tag="v0.4.0-pilot.unlabeled",
                    require_signing="adhoc",
                )

    def test_publish_and_verify_remote_roundtrip_and_duplicate_tag_refusal(self):
        state = _FakeGiteaState()
        server, base_url = _start_fake_gitea(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        with tempfile.TemporaryDirectory() as tmp:
            staged = _make_staged_macos(Path(tmp), signing="developer-id")
            published = publisher.publish_release(
                staged, REV, "macos",
                server=base_url, repo=REPO, tag="v0.4.0-pilot.1", token=TOKEN,
                require_signing="developer-id", allow_loopback_http=True,
            )
            self.assertFalse(published["draft"])
            self.assertTrue(published["prerelease"])
            self.assertEqual(len(published["assets"]), 3)

            verified = publisher.verify_remote_release(
                REV, "macos",
                server=base_url, repo=REPO, tag="v0.4.0-pilot.1", token=TOKEN,
                require_signing="developer-id", allow_loopback_http=True,
            )
            self.assertEqual(verified["sha256sums_sha256"], published["sha256sums_sha256"])
            self.assertEqual(len(verified["verified_assets"]), 2)

            with self.assertRaisesRegex(publisher.GiteaReleaseError, "already exists"):
                publisher.publish_release(
                    staged, REV, "macos",
                    server=base_url, repo=REPO, tag="v0.4.0-pilot.1", token=TOKEN,
                    require_signing="developer-id", allow_loopback_http=True,
                )

    def test_corrupted_roundtrip_leaves_release_in_draft_and_fails_closed(self):
        state = _FakeGiteaState(corrupt_download="OpenRadioInspector-0.4.0-arm64.dmg")
        server, base_url = _start_fake_gitea(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        with tempfile.TemporaryDirectory() as tmp:
            staged = _make_staged_macos(Path(tmp), signing="developer-id")
            with self.assertRaisesRegex(publisher.GiteaReleaseError, "left as draft"):
                publisher.publish_release(
                    staged, REV, "macos",
                    server=base_url, repo=REPO, tag="v0.4.0-pilot.2", token=TOKEN,
                    require_signing="developer-id", allow_loopback_http=True,
                )
            self.assertEqual(len(state.releases), 1)
            rel = next(iter(state.releases.values()))
            self.assertTrue(rel["draft"])

    def test_refuses_public_repository_missing_commit_and_redirects(self):
        with tempfile.TemporaryDirectory() as tmp:
            staged = _make_staged_macos(Path(tmp))
            for label, kwargs, pattern in (
                ("public", {"private": False}, "non-private"),
                ("missing-commit", {"has_commit": False}, "was not found"),
                ("redirect", {"redirect_once": True}, "redirect"),
            ):
                with self.subTest(case=label):
                    state = _FakeGiteaState(**kwargs)
                    server, base_url = _start_fake_gitea(state)
                    try:
                        with self.assertRaisesRegex(publisher.GiteaReleaseError, pattern):
                            publisher.publish_release(
                                staged, REV, "macos",
                                server=base_url, repo=REPO, tag="v0.4.0-pilot.3", token=TOKEN,
                                allow_loopback_http=True,
                            )
                    finally:
                        server.shutdown()
                        server.server_close()

    def test_draft_mode_keeps_draft_and_token_file_checks_permissions(self):
        state = _FakeGiteaState()
        server, base_url = _start_fake_gitea(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staged = _make_staged_macos(root)
            published = publisher.publish_release(
                staged, REV, "macos",
                server=base_url, repo=REPO, tag="v0.4.0-pilot.draft", token=TOKEN,
                draft=True, allow_loopback_http=True,
            )
            self.assertTrue(published["draft"])

            token_file = root / "token"
            token_file.write_text(TOKEN + "\n", encoding="utf-8")
            if os.name == "posix":
                token_file.chmod(0o644)
                with self.assertRaisesRegex(publisher.GiteaReleaseError, "chmod 600"):
                    publisher.read_token(token_file=token_file)
                token_file.chmod(0o600)
            self.assertEqual(publisher.read_token(token_file=token_file), TOKEN)

    def test_cli_plan_outputs_json_and_errors_return_nonzero(self):
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            staged = _make_staged_macos(Path(tmp), signing="developer-id")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = publisher.main([
                    "plan",
                    "--server", "https://gitea.example.net/git",
                    "--repo", REPO,
                    "--tag", "v0.4.0-pilot.cli",
                    "--platform", "macos",
                    "--revision", REV,
                    "--require-signing", "developer-id",
                    str(staged),
                ])
            self.assertEqual(code, 0, err.getvalue())
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["tag"], "v0.4.0-pilot.cli")
            self.assertEqual(parsed["signing"], "developer-id")

            out2, err2 = io.StringIO(), io.StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                bad_code = publisher.main([
                    "plan",
                    "--server", "https://github.com",
                    "--repo", REPO,
                    "--tag", "v0.4.0-pilot.cli",
                    "--platform", "macos",
                    "--revision", REV,
                    str(staged),
                ])
            self.assertEqual(bad_code, 1)
            self.assertIn("never GitHub", err2.getvalue())

    def test_resolve_asset_url_upgrades_same_host_reverse_proxy_http_to_https_only(self):
        client = publisher.GiteaClient("https://pi5.example.ts.net/git", REPO, TOKEN)
        self.assertEqual(
            client.resolve_asset_url("http://pi5.example.ts.net/git/evgeny/repo/releases/download/v1/pkg.dmg"),
            "https://pi5.example.ts.net/git/evgeny/repo/releases/download/v1/pkg.dmg",
        )
        self.assertEqual(
            client.resolve_asset_url("https://pi5.example.ts.net/git/evgeny/repo/releases/download/v1/pkg.dmg"),
            "https://pi5.example.ts.net/git/evgeny/repo/releases/download/v1/pkg.dmg",
        )
        for bad in (
            "http://evil.example.ts.net/git/evgeny/repo/releases/download/v1/pkg.dmg",
            "http://pi5.example.ts.net/other/pkg.dmg",
            "http://pi5.example.ts.net:3000/git/evgeny/repo/pkg.dmg",
            "https://user:pass@pi5.example.ts.net/git/evgeny/repo/pkg.dmg",
        ):
            with self.assertRaisesRegex(publisher.GiteaReleaseError, "unexpected origin|embedded credentials"):
                client.resolve_asset_url(bad)


if __name__ == "__main__":
    unittest.main()
