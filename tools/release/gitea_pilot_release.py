"""Verify a staged private pilot package directory and publish it to a private Gitea Release.

Never targets GitHub, never publishes to a public repository, never follows HTTP
redirects with credentials, and never finalizes a draft release until every
uploaded asset matches its expected SHA-256 digest on download-back.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import pilot_packages


TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9_.+~ -]+$")
SIGNING_MODES = ("adhoc", "engineering", "developer-id", "authenticode", "distribution")
MAX_METADATA_BYTES = 1024 * 1024
CHUNK_SIZE = 1024 * 1024
DEFAULT_TIMEOUT = 60


class GiteaReleaseError(ValueError):
    """Fail-closed validation or remote Gitea publication error."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GiteaReleaseError(f"HTTP redirect ({code}) refused while communicating with Gitea")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_server_url(server: str, *, allow_loopback_http: bool = False) -> str:
    parsed = urllib.parse.urlsplit(server)
    hostname = (parsed.hostname or "").lower()
    if parsed.username is not None or parsed.password is not None:
        raise GiteaReleaseError("Gitea server URL must not embed credentials")
    if parsed.query or parsed.fragment:
        raise GiteaReleaseError("Gitea server URL must not contain query or fragment")
    if not hostname:
        raise GiteaReleaseError("Gitea server URL requires a hostname")
    if hostname == "github.com" or hostname.endswith(".github.com"):
        raise GiteaReleaseError("private pilot releases must target Gitea, never GitHub")
    if parsed.scheme == "https":
        pass
    elif allow_loopback_http and parsed.scheme == "http" and hostname in ("127.0.0.1", "localhost"):
        pass
    else:
        raise GiteaReleaseError("Gitea server URL must use https://")
    return server.rstrip("/")


def validate_repo(repo: str) -> str:
    if not REPO_RE.fullmatch(repo) or ".." in repo.split("/"):
        raise GiteaReleaseError("repository must be in owner/name format")
    return repo


def validate_tag(tag: str) -> str:
    if not TAG_RE.fullmatch(tag) or ".." in tag:
        raise GiteaReleaseError("invalid release tag")
    return tag


def validate_revision(revision: str) -> str:
    if not SHA_RE.fullmatch(revision):
        raise GiteaReleaseError("revision must be a full 40-character lowercase SHA")
    return revision


def read_token(*, token_env: str = "ORI_GITEA_TOKEN", token_file: Path | None = None) -> str:
    if token_file is not None:
        if token_file.is_symlink() or not token_file.is_file():
            raise GiteaReleaseError("token file must be a regular non-symlink file")
        if os.name == "posix":
            mode = stat.S_IMODE(token_file.stat().st_mode)
            if mode & 0o077:
                raise GiteaReleaseError("token file must not be group- or world-accessible (chmod 600)")
        raw = token_file.read_text(encoding="utf-8").strip()
    else:
        raw = os.environ.get(token_env, "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n")):
        raise GiteaReleaseError(f"configure a single-line Gitea token via {token_env} or --token-file")
    return raw


def format_sha256sums(digests: dict[str, str]) -> bytes:
    lines = []
    for name in sorted(digests):
        if not FILENAME_RE.fullmatch(name):
            raise GiteaReleaseError(f"unexpected filename in checksum list: {name!r}")
        digest = digests[name]
        if not SHA256_RE.fullmatch(digest):
            raise GiteaReleaseError(f"invalid SHA-256 digest for {name!r}")
        lines.append(f"{digest}  {name}\n")
    return "".join(lines).encode("ascii")


def parse_sha256sums(raw: bytes) -> dict[str, str]:
    text = raw.decode("ascii")
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line:
            raise GiteaReleaseError("empty line in SHA256SUMS")
        digest, sep, name = line.partition("  ")
        if not sep or not SHA256_RE.fullmatch(digest) or not FILENAME_RE.fullmatch(name) or name in result:
            raise GiteaReleaseError("malformed or duplicate entry in SHA256SUMS")
        result[name] = digest
    if not result:
        raise GiteaReleaseError("SHA256SUMS is empty")
    return result


def _validate_require_signing_option(target: str, require_signing: str | None) -> None:
    if require_signing is None:
        return
    if require_signing not in SIGNING_MODES:
        raise GiteaReleaseError(f"unsupported signing mode: {require_signing}")
    if require_signing in ("developer-id", "adhoc") and target != "macos":
        raise GiteaReleaseError(f"--require-signing {require_signing!r} is only defined for macos targets")
    if require_signing == "authenticode" and target != "windows":
        raise GiteaReleaseError("--require-signing 'authenticode' is only defined for windows targets")
    if require_signing == "distribution" and target not in ("pi", "linux-amd64"):
        raise GiteaReleaseError("--require-signing 'distribution' is only defined for pi and linux-amd64 targets")


def _pilot_mode_from_manifest(manifest: dict, target: str) -> str:
    signing = manifest.get("signing")
    if signing == "developer-id" and target == "macos":
        return "developer-id"
    if signing == "authenticode" and target == "windows":
        return "authenticode"
    if signing == "debian-sha256" and target in ("pi", "linux-amd64"):
        return "distribution"
    return "engineering"


def _check_signing_policy(
    manifest: dict, target: str, require_signing: str | None
) -> str | None:
    signing = manifest.get("signing")
    allowed_manifest_signing = (None, "adhoc", "engineering", "developer-id", "authenticode", "debian-sha256")
    if signing not in allowed_manifest_signing:
        raise GiteaReleaseError(f"unexpected signing metadata in pilot.json: {signing!r}")
    if require_signing is None:
        return signing
    _validate_require_signing_option(target, require_signing)
    if require_signing == "developer-id":
        if signing != "developer-id" or manifest.get("channel") != "developer-id-pilot":
            raise GiteaReleaseError(
                f"pilot.json signing mode {signing!r} does not satisfy --require-signing 'developer-id'"
            )
        if any(entry["name"].endswith("-adhoc.dmg") for entry in manifest["files"]):
            raise GiteaReleaseError(
                "refusing to publish an ad-hoc DMG under --require-signing developer-id"
            )
        return signing
    if require_signing == "authenticode":
        if signing != "authenticode" or manifest.get("channel") != "authenticode-pilot":
            raise GiteaReleaseError(
                f"pilot.json signing mode {signing!r} does not satisfy --require-signing 'authenticode'"
            )
        expected_name = pilot_packages.DISTRIBUTION_ARTIFACTS["windows"]
        if [entry["name"] for entry in manifest["files"]] != [expected_name]:
            raise GiteaReleaseError(f"Authenticode Windows release must stage {expected_name}")
        return signing
    if require_signing == "distribution":
        if signing != "debian-sha256" or manifest.get("channel") != "distribution-pilot":
            raise GiteaReleaseError(
                f"pilot.json signing mode {signing!r} does not satisfy --require-signing 'distribution'"
            )
        expected_name = pilot_packages.DISTRIBUTION_ARTIFACTS[target]
        if [entry["name"] for entry in manifest["files"]] != [expected_name]:
            raise GiteaReleaseError(f"distribution {target} release must stage {expected_name}")
        return signing
    if manifest.get("channel") != "engineering-pilot" or signing not in (
        None,
        "engineering",
        "adhoc",
    ):
        raise GiteaReleaseError(
            f"pilot.json signing mode {signing!r} does not satisfy --require-signing {require_signing!r}"
        )
    if require_signing == "adhoc":
        dmgs = [
            entry["name"]
            for entry in manifest["files"]
            if entry["name"].endswith(".dmg")
        ]
        if signing != "adhoc" and (
            not dmgs or not all(name.endswith("-adhoc.dmg") for name in dmgs)
        ):
            raise GiteaReleaseError(
                f"pilot.json signing mode {signing!r} without -adhoc.dmg does not satisfy --require-signing 'adhoc'"
            )
    return signing


def verify_local_inventory(
    directory: Path,
    revision: str,
    target: str,
    *,
    require_signing: str | None = None,
    acceptance_receipt: Path | None = None,
) -> dict:
    validate_revision(revision)
    if target not in pilot_packages.PLATFORMS:
        raise GiteaReleaseError(f"unsupported pilot platform: {target}")
    _validate_require_signing_option(target, require_signing)
    parsed_manifest: dict = {}
    manifest_path = directory / "pilot.json"
    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            parsed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            parsed_manifest = {}
    try:
        mode = _pilot_mode_from_manifest(parsed_manifest, target) if isinstance(parsed_manifest, dict) else "engineering"
        manifest = pilot_packages.verify(directory, revision, target, signing=mode)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        raise GiteaReleaseError(f"local pilot package verification failed: {error}") from error

    signing = _check_signing_policy(manifest, target, require_signing)

    assets: list[dict] = []
    digests: dict[str, str] = {}
    for entry in manifest["files"]:
        path = directory / entry["name"]
        assets.append({"name": entry["name"], "path": path, "bytes": entry["bytes"], "sha256": entry["sha256"]})
        digests[entry["name"]] = entry["sha256"]

    manifest_path = directory / "pilot.json"
    manifest_bytes = manifest_path.stat().st_size
    manifest_sha = sha256_file(manifest_path)
    assets.append({"name": "pilot.json", "path": manifest_path, "bytes": manifest_bytes, "sha256": manifest_sha})
    digests["pilot.json"] = manifest_sha

    if acceptance_receipt is not None:
        if acceptance_receipt.is_symlink() or not acceptance_receipt.is_file():
            raise GiteaReleaseError("acceptance receipt must be a regular non-symlink file")
        if acceptance_receipt.stat().st_size == 0 or acceptance_receipt.stat().st_size > MAX_METADATA_BYTES:
            raise GiteaReleaseError("acceptance receipt exceeds allowed size bounds")
        raw_receipt = acceptance_receipt.read_bytes()
        try:
            parsed_receipt = json.loads(raw_receipt.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise GiteaReleaseError("acceptance receipt must be valid UTF-8 JSON") from error
        if not isinstance(parsed_receipt, dict):
            raise GiteaReleaseError("acceptance receipt must be a JSON object")
        receipt_name = acceptance_receipt.name
        if not FILENAME_RE.fullmatch(receipt_name) or receipt_name in digests or receipt_name == "SHA256SUMS":
            raise GiteaReleaseError("invalid or colliding acceptance receipt filename")
        receipt_sha = sha256_bytes(raw_receipt)
        assets.append({
            "name": receipt_name,
            "path": acceptance_receipt,
            "bytes": len(raw_receipt),
            "sha256": receipt_sha,
        })
        digests[receipt_name] = receipt_sha

    sums_bytes = format_sha256sums(digests)
    sums_sha = sha256_bytes(sums_bytes)
    return {
        "platform": target,
        "source_sha": revision,
        "signing": signing,
        "manifest": manifest,
        "assets": assets,
        "sha256sums_bytes": sums_bytes,
        "sha256sums_sha256": sums_sha,
        "digests": digests,
    }


def render_release_body(inventory: dict, *, title: str | None = None, hardware_note: str | None = None) -> str:
    signing = inventory["signing"] or "unspecified"
    heading = title or f"OpenRadioInspector private pilot ({inventory['platform']})"
    note = hardware_note or (
        "Private engineering pilot release in Gitea. Hardware acceptance is recorded "
        "separately from synthetic CI checks."
    )
    lines = [
        f"## {heading}",
        "",
        f"- **Platform:** `{inventory['platform']}`",
        f"- **Source revision:** `{inventory['source_sha']}`",
        f"- **Signing:** `{signing}`",
        f"- **Note:** {note}",
        "",
        "### SHA256SUMS",
        "```text",
        inventory["sha256sums_bytes"].decode("ascii").rstrip("\n"),
        "```",
    ]
    return "\n".join(lines) + "\n"


class GiteaClient:
    def __init__(self, server: str, repo: str, token: str, *, allow_loopback_http: bool = False, timeout: int = DEFAULT_TIMEOUT):
        self.server = validate_server_url(server, allow_loopback_http=allow_loopback_http)
        self.repo = validate_repo(repo)
        self._token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirectHandler())
        self.api_base = f"{self.server}/api/v1/repos/{self.repo}"

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"token {self._token}",
            "Accept": "application/json",
            "User-Agent": "openradioinspector-gitea-pilot-release/1",
        }
        if extra:
            headers.update(extra)
        return headers

    def request_json(self, method: str, path: str, payload: dict | None = None, *, allow_404: bool = False):
        url = self.api_base + path
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = self._headers({"Content-Type": "application/json"} if data is not None else None)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(MAX_METADATA_BYTES + 1)
                if len(raw) > MAX_METADATA_BYTES:
                    raise GiteaReleaseError("Gitea API JSON response exceeded size limit")
                return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as error:
            if allow_404 and error.code == 404:
                return None
            detail = error.read(512).decode("utf-8", errors="replace").strip()
            raise GiteaReleaseError(f"Gitea API {method} {path} failed with HTTP {error.code}: {detail}") from None
        except urllib.error.URLError as error:
            raise GiteaReleaseError(f"Gitea API connection error for {method} {path}: {error.reason}") from None

    def upload_asset(self, release_id: int, name: str, data: bytes) -> dict:
        boundary = f"ori-{uuid.uuid4().hex}"
        body = b"".join([
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="attachment"; filename="{name}"\r\n'.encode("utf-8"),
            b"Content-Type: application/octet-stream\r\n\r\n",
            data,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        ])
        query = urllib.parse.urlencode({"name": name})
        url = f"{self.api_base}/releases/{release_id}/assets?{query}"
        headers = self._headers({"Content-Type": f"multipart/form-data; boundary={boundary}"})
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(MAX_METADATA_BYTES + 1)
                if len(raw) > MAX_METADATA_BYTES:
                    raise GiteaReleaseError("Gitea asset upload response exceeded size limit")
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read(512).decode("utf-8", errors="replace").strip()
            raise GiteaReleaseError(f"Gitea asset upload {name!r} failed with HTTP {error.code}: {detail}") from None
        except urllib.error.URLError as error:
            raise GiteaReleaseError(f"Gitea asset upload error for {name!r}: {error.reason}") from None

    def resolve_asset_url(self, download_url: str) -> str:
        parsed = urllib.parse.urlsplit(download_url)
        base = urllib.parse.urlsplit(self.server)
        if parsed.username is not None or parsed.password is not None:
            raise GiteaReleaseError("refusing asset URL with embedded credentials")
        base_prefix = base.path.rstrip("/") + "/"
        if (parsed.hostname or "").lower() != (base.hostname or "").lower() or not (parsed.path + "/").startswith(base_prefix):
            raise GiteaReleaseError("refusing to download asset from an unexpected origin")
        if parsed.scheme == base.scheme and parsed.netloc == base.netloc:
            return download_url
        if (
            base.scheme == "https"
            and parsed.scheme == "http"
            and parsed.port in (None, 80)
            and base.port in (None, 443)
        ):
            return parsed._replace(scheme="https", netloc=base.netloc).geturl()
        raise GiteaReleaseError("refusing to download asset from an unexpected origin")

    def download_asset(self, download_url: str, *, expected_bytes: int | None = None) -> tuple[bytes | None, int, str]:
        resolved_url = self.resolve_asset_url(download_url)
        req = urllib.request.Request(resolved_url, headers=self._headers(), method="GET")
        digest = hashlib.sha256()
        total = 0
        captured = bytearray() if (expected_bytes is None or expected_bytes <= MAX_METADATA_BYTES) else None
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                while True:
                    block = resp.read(CHUNK_SIZE)
                    if not block:
                        break
                    total += len(block)
                    digest.update(block)
                    if captured is not None:
                        if len(captured) + len(block) > MAX_METADATA_BYTES:
                            captured = None
                        else:
                            captured.extend(block)
        except urllib.error.HTTPError as error:
            raise GiteaReleaseError(f"Gitea asset download failed with HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise GiteaReleaseError(f"Gitea asset download error: {error.reason}") from None
        return (None if captured is None else bytes(captured)), total, digest.hexdigest()


def _verify_private_repo_and_commit(client: GiteaClient, revision: str) -> None:
    repo_info = client.request_json("GET", "")
    if not isinstance(repo_info, dict) or repo_info.get("private") is not True:
        raise GiteaReleaseError("refusing to publish private pilot to a non-private Gitea repository")
    commit = client.request_json("GET", f"/git/commits/{revision}", allow_404=True)
    if not isinstance(commit, dict) or commit.get("sha") != revision:
        raise GiteaReleaseError(f"commit {revision} was not found in {client.repo}")


def plan_release(
    directory: Path,
    revision: str,
    target: str,
    *,
    server: str,
    repo: str,
    tag: str,
    require_signing: str | None = None,
    acceptance_receipt: Path | None = None,
    draft: bool = False,
    final: bool = False,
    allow_loopback_http: bool = False,
) -> dict:
    clean_server = validate_server_url(server, allow_loopback_http=allow_loopback_http)
    clean_repo = validate_repo(repo)
    clean_tag = validate_tag(tag)
    inventory = verify_local_inventory(
        directory,
        revision,
        target,
        require_signing=require_signing,
        acceptance_receipt=acceptance_receipt,
    )
    return {
        "action": "plan",
        "server": clean_server,
        "repo": clean_repo,
        "tag": clean_tag,
        "platform": target,
        "source_sha": revision,
        "signing": inventory["signing"],
        "draft": draft,
        "prerelease": not final,
        "files": [
            {"name": item["name"], "bytes": item["bytes"], "sha256": item["sha256"]}
            for item in inventory["assets"]
        ] + [{
            "name": "SHA256SUMS",
            "bytes": len(inventory["sha256sums_bytes"]),
            "sha256": inventory["sha256sums_sha256"],
        }],
        "sha256sums_sha256": inventory["sha256sums_sha256"],
    }


def publish_release(
    directory: Path,
    revision: str,
    target: str,
    *,
    server: str,
    repo: str,
    tag: str,
    token: str,
    title: str | None = None,
    hardware_note: str | None = None,
    require_signing: str | None = None,
    acceptance_receipt: Path | None = None,
    draft: bool = False,
    final: bool = False,
    allow_loopback_http: bool = False,
) -> dict:
    validate_tag(tag)
    inventory = verify_local_inventory(
        directory,
        revision,
        target,
        require_signing=require_signing,
        acceptance_receipt=acceptance_receipt,
    )
    client = GiteaClient(server, repo, token, allow_loopback_http=allow_loopback_http)
    _verify_private_repo_and_commit(client, revision)

    existing = client.request_json("GET", f"/releases/tags/{urllib.parse.quote(tag, safe='')}", allow_404=True)
    if existing is not None:
        raise GiteaReleaseError(f"release tag {tag!r} already exists in {client.repo}; refusing to overwrite")

    body = render_release_body(inventory, title=title, hardware_note=hardware_note)
    created = client.request_json(
        "POST",
        "/releases",
        {
            "tag_name": tag,
            "target_commitish": revision,
            "name": title or f"OpenRadioInspector {tag} ({target})",
            "body": body,
            "draft": True,
            "prerelease": not final,
        },
    )
    release_id = created.get("id") if isinstance(created, dict) else None
    if type(release_id) is not int or release_id <= 0:
        raise GiteaReleaseError("Gitea did not return a valid release ID")

    uploads: list[tuple[str, bytes, int, str]] = [
        (item["name"], item["path"].read_bytes(), item["bytes"], item["sha256"])
        for item in inventory["assets"]
    ]
    uploads.append((
        "SHA256SUMS",
        inventory["sha256sums_bytes"],
        len(inventory["sha256sums_bytes"]),
        inventory["sha256sums_sha256"],
    ))

    uploaded_assets = []
    for name, raw, expected_bytes, expected_sha in uploads:
        record = client.upload_asset(release_id, name, raw)
        if not isinstance(record, dict) or record.get("name") != name or record.get("size") != expected_bytes:
            raise GiteaReleaseError(f"uploaded asset metadata mismatch for {name!r} (draft release {release_id} retained)")
        download_url = record.get("browser_download_url")
        if not isinstance(download_url, str) or not download_url:
            raise GiteaReleaseError(f"missing download URL for {name!r} (draft release {release_id} retained)")
        _, actual_bytes, actual_sha = client.download_asset(download_url, expected_bytes=expected_bytes)
        if actual_bytes != expected_bytes or actual_sha != expected_sha:
            raise GiteaReleaseError(
                f"round-trip SHA-256 verification failed for {name!r}; release {release_id} left as draft"
            )
        uploaded_assets.append({"name": name, "bytes": actual_bytes, "sha256": actual_sha})

    final_state = created
    if not draft:
        final_state = client.request_json("PATCH", f"/releases/{release_id}", {"draft": False})
        if not isinstance(final_state, dict) or final_state.get("draft") is not False:
            raise GiteaReleaseError(f"failed to publish verified draft release {release_id}")

    return {
        "action": "publish",
        "release_id": release_id,
        "html_url": final_state.get("html_url"),
        "repo": client.repo,
        "tag": tag,
        "platform": target,
        "source_sha": revision,
        "signing": inventory["signing"],
        "draft": bool(final_state.get("draft")),
        "prerelease": bool(final_state.get("prerelease")),
        "assets": uploaded_assets,
        "sha256sums_sha256": inventory["sha256sums_sha256"],
    }


def verify_remote_release(
    revision: str,
    target: str,
    *,
    server: str,
    repo: str,
    tag: str,
    token: str,
    require_signing: str | None = None,
    allow_loopback_http: bool = False,
) -> dict:
    validate_revision(revision)
    validate_tag(tag)
    if target not in pilot_packages.PLATFORMS:
        raise GiteaReleaseError(f"unsupported pilot platform: {target}")
    _validate_require_signing_option(target, require_signing)

    client = GiteaClient(server, repo, token, allow_loopback_http=allow_loopback_http)
    release = client.request_json("GET", f"/releases/tags/{urllib.parse.quote(tag, safe='')}", allow_404=True)
    if not isinstance(release, dict):
        raise GiteaReleaseError(f"release tag {tag!r} not found in {client.repo}")
    if release.get("target_commitish") != revision:
        raise GiteaReleaseError("remote release target_commitish differs from expected source revision")

    assets_by_name = {}
    for row in release.get("assets") or []:
        name = row.get("name")
        if not isinstance(name, str) or name in assets_by_name:
            raise GiteaReleaseError("missing or duplicate remote asset name")
        assets_by_name[name] = row

    if "SHA256SUMS" not in assets_by_name or "pilot.json" not in assets_by_name:
        raise GiteaReleaseError("remote release is missing SHA256SUMS or pilot.json")

    sums_raw, sums_size, sums_sha = client.download_asset(assets_by_name["SHA256SUMS"]["browser_download_url"])
    if sums_raw is None or sums_size != assets_by_name["SHA256SUMS"].get("size"):
        raise GiteaReleaseError("failed to download bounded SHA256SUMS")
    expected_digests = parse_sha256sums(sums_raw)

    if set(assets_by_name) != set(expected_digests) | {"SHA256SUMS"}:
        raise GiteaReleaseError("remote release asset list differs from SHA256SUMS")

    manifest_raw, manifest_size, manifest_sha = client.download_asset(assets_by_name["pilot.json"]["browser_download_url"])
    if manifest_raw is None or manifest_sha != expected_digests["pilot.json"] or manifest_size != assets_by_name["pilot.json"].get("size"):
        raise GiteaReleaseError("remote pilot.json digest differs from SHA256SUMS")
    manifest = json.loads(manifest_raw.decode("utf-8"))
    mode = _pilot_mode_from_manifest(manifest, target)
    expected_channel = pilot_packages._expected_channel(mode)
    if (manifest.get("source_sha") != revision or manifest.get("platform") != target
            or manifest.get("channel") != expected_channel):
        raise GiteaReleaseError("remote pilot.json identity mismatch")

    signing = _check_signing_policy(manifest, target, require_signing)

    expected_sizes = {entry["name"]: entry["bytes"] for entry in manifest["files"]}
    expected_manifest_shas = {entry["name"]: entry["sha256"] for entry in manifest["files"]}
    for name, expected_sha in expected_manifest_shas.items():
        if expected_digests.get(name) != expected_sha:
            raise GiteaReleaseError(f"remote SHA256SUMS disagrees with pilot.json for {name!r}")

    verified = []
    for name in sorted(expected_digests):
        row = assets_by_name[name]
        if name == "pilot.json":
            actual_bytes, actual_sha = manifest_size, manifest_sha
        else:
            _, actual_bytes, actual_sha = client.download_asset(row["browser_download_url"], expected_bytes=row.get("size"))
        if actual_bytes != row.get("size") or actual_sha != expected_digests[name]:
            raise GiteaReleaseError(f"remote asset verification failed for {name!r}")
        if name in expected_sizes and actual_bytes != expected_sizes[name]:
            raise GiteaReleaseError(f"remote asset byte size disagrees with pilot.json for {name!r}")
        verified.append({"name": name, "bytes": actual_bytes, "sha256": actual_sha})

    return {
        "action": "verify-remote",
        "release_id": release.get("id"),
        "repo": client.repo,
        "tag": tag,
        "platform": target,
        "source_sha": revision,
        "signing": signing,
        "draft": bool(release.get("draft")),
        "prerelease": bool(release.get("prerelease")),
        "verified_assets": verified,
        "sha256sums_sha256": sums_sha,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("--server", required=True, help="Gitea base HTTPS URL (for example https://gitea.example.net/git)")
        p.add_argument("--repo", required=True, help="Private Gitea repository in owner/name format")
        p.add_argument("--tag", required=True, help="Release tag name (for example v0.4.0-pilot.1)")
        p.add_argument("--platform", required=True, choices=sorted(pilot_packages.PLATFORMS))
        p.add_argument("--revision", required=True, help="Full 40-character lowercase Git SHA")
        p.add_argument("--require-signing", choices=SIGNING_MODES, default=None)

    p_plan = sub.add_parser("plan", help="Verify local pilot directory and print publication plan without network")
    add_common(p_plan)
    p_plan.add_argument("directory", type=Path)
    p_plan.add_argument("--acceptance-receipt", type=Path, default=None)
    p_plan.add_argument("--draft", action="store_true")
    p_plan.add_argument("--final", action="store_true")

    p_pub = sub.add_parser("publish", help="Verify, upload as draft, round-trip verify SHA-256, then publish")
    add_common(p_pub)
    p_pub.add_argument("directory", type=Path)
    p_pub.add_argument("--title", default=None)
    p_pub.add_argument("--hardware-note", default=None)
    p_pub.add_argument("--acceptance-receipt", type=Path, default=None)
    p_pub.add_argument("--draft", action="store_true", help="Keep release in draft state after upload and verification")
    p_pub.add_argument("--final", action="store_true", help="Mark prerelease=false (default is prerelease=true)")
    p_pub.add_argument("--token-file", type=Path, default=None, help="Private 0600 file containing Gitea token (default: ORI_GITEA_TOKEN)")

    p_ver = sub.add_parser("verify-remote", help="Download and verify every asset of an existing Gitea pilot release")
    add_common(p_ver)
    p_ver.add_argument("--token-file", type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            result = plan_release(
                args.directory,
                args.revision,
                args.platform,
                server=args.server,
                repo=args.repo,
                tag=args.tag,
                require_signing=args.require_signing,
                acceptance_receipt=args.acceptance_receipt,
                draft=args.draft,
                final=args.final,
            )
        elif args.command == "publish":
            token = read_token(token_file=args.token_file)
            result = publish_release(
                args.directory,
                args.revision,
                args.platform,
                server=args.server,
                repo=args.repo,
                tag=args.tag,
                token=token,
                title=args.title,
                hardware_note=args.hardware_note,
                require_signing=args.require_signing,
                acceptance_receipt=args.acceptance_receipt,
                draft=args.draft,
                final=args.final,
            )
        else:
            token = read_token(token_file=args.token_file)
            result = verify_remote_release(
                args.revision,
                args.platform,
                server=args.server,
                repo=args.repo,
                tag=args.tag,
                token=token,
                require_signing=args.require_signing,
            )
    except GiteaReleaseError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
