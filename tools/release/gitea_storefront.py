"""Promote verified private Gitea releases to the standalone public GitHub storefront.

Source code, commit history, and bench logs remain in the private Gitea repository
(evgeny/openradioinspector-migration-pilot), while only approved distribution
installers, public release.json, and SHA256SUMS are projected and published to
https://github.com/qlolp/openradioinspector-releases with an independent Git history,
active tag protection, and GitHub Release immutability.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import urllib.parse
import zipfile

from . import (
    check_public_tree,
    gitea_pilot_release as gitea,
    pilot_packages,
    publish_release as publish,
    release_acceptance as acceptance,
    storefront,
)
from .gitea_site import read_gitea_server
from .macos_rc_package import digest, read_json, write_json
from .release_artifacts import ARTIFACTS, require, sha, verify_sums, write_sums


DEFAULT_GITEA_REPO = "evgeny/openradioinspector-migration-pilot"

REQUIRED_PUBLIC_SIGNING = {
    "macos": ("developer-id", "developer-id-pilot"),
    "windows": ("authenticode", "authenticode-pilot"),
    "pi": ("debian-sha256", "distribution-pilot"),
    "linux-amd64": ("debian-sha256", "distribution-pilot"),
}


def _load_blocked_blobs() -> set[str]:
    here = Path(__file__).resolve().parent
    blocked: set[str] = set()
    for name in ("blocked-blobs.txt", "deferred-source-blobs.txt"):
        blocked.update(oid.strip() for oid in (here / name).read_text(encoding="utf-8").splitlines() if oid.strip())
    return blocked


def scan_public_binary(path: Path, *, blocked: set[str] | None = None) -> None:
    """Fail closed if a binary or archive matches any denylisted blob or forbidden path."""
    require(path.is_file() and not path.is_symlink(), f"expected regular public artifact: {path.name}")
    denylist = _load_blocked_blobs() if blocked is None else blocked
    raw = path.read_bytes()
    top_oid = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
    require(top_oid not in denylist, f"denylisted blob refused for public publication: {path.name}")
    if zipfile.is_zipfile(path) or tarfile.is_tarfile(path):
        bad = check_public_tree.artifact_violations(path, denylist)
        require(not bad, f"forbidden or denylisted member inside {path.name}")


def parse_gitea_sources(entries: list[str] | None, single_tag: str | None, single_sums: str | None, selected: tuple[str, ...]) -> dict[str, tuple[str, str]]:
    """Map each required platform to (gitea_release_tag, approved_sha256sums_sha256)."""
    sources: dict[str, tuple[str, str]] = {}
    if entries:
        require(single_tag is None and single_sums is None,
                "do not combine --gitea-source with --gitea-tag/--approved-sums")
        for item in entries:
            platform, sep, rest = item.partition("=")
            tag, colon, sums_sha = rest.partition(":")
            require(bool(sep and colon) and platform in ARTIFACTS, f"expected PLATFORM=GITEA_TAG:SHA256, got {item!r}")
            require(platform not in sources, f"duplicate Gitea source for platform {platform}")
            gitea.validate_tag(tag)
            require(sha(sums_sha), f"invalid approved SHA256SUMS digest for {platform}")
            sources[platform] = (tag, sums_sha)
    else:
        require(len(selected) == 1 and single_tag is not None and single_sums is not None,
                "specify --gitea-tag and --approved-sums (or --gitea-source PLATFORM=TAG:SHA256 for multi-platform tags)")
        gitea.validate_tag(single_tag)
        require(sha(single_sums), "invalid --approved-sums SHA-256 digest")
        sources[selected[0]] = (single_tag, single_sums)
    require(set(sources) == set(selected),
            "Gitea sources must match exact target platforms: " + ", ".join(selected))
    return sources


def verify_gitea_repository(client: gitea.GiteaClient, source_revision: str) -> None:
    gitea.validate_revision(source_revision)
    repo_info = client.request_json("GET", "")
    require(isinstance(repo_info, dict) and repo_info.get("private") is True,
            "private Gitea source repository must remain private")
    main_branch = client.request_json("GET", "/branches/main")
    commit_obj = (main_branch or {}).get("commit") if isinstance(main_branch, dict) else None
    main_sha = (commit_obj or {}).get("id") or (commit_obj or {}).get("sha")
    require(isinstance(main_branch, dict) and main_branch.get("protected") is True and sha(main_sha, 40),
            "private Gitea main branch must be protected")
    commit = client.request_json("GET", f"/git/commits/{source_revision}", allow_404=True)
    commit_sha = (commit or {}).get("sha") if isinstance(commit, dict) else None
    require(commit_sha == source_revision, f"source revision {source_revision} not found in {client.repo}")


def _verify_witness_receipt(
    receipt_path: Path,
    signature_path: Path,
    *,
    platform: str,
    source_revision: str,
    artifact_sha256: str,
    public_key: str,
) -> None:
    require(receipt_path.is_file() and not receipt_path.is_symlink(), "missing acceptance receipt file")
    require(signature_path.is_file() and not signature_path.is_symlink(), "missing acceptance signature file")
    acceptance.verify_signature(receipt_path, signature_path, platform, public_key)
    payload = read_json(receipt_path, 65536)
    require(
        isinstance(payload, dict)
        and payload.get("platform") == platform
        and payload.get("source_revision") == source_revision
        and payload.get("artifact_sha256") == artifact_sha256
        and payload.get("protocol_passed") is True,
        f"signed acceptance receipt does not match {platform} candidate bytes or source revision",
    )


def fetch_verified_gitea_package(
    client: gitea.GiteaClient,
    *,
    platform: str,
    gitea_tag: str,
    source_revision: str,
    approved_sums_sha256: str,
    work_dir: Path,
    witness: dict | None = None,
) -> tuple[Path, dict]:
    """Download and verify one platform's installer from a published private Gitea release."""
    require(platform in REQUIRED_PUBLIC_SIGNING, f"unsupported desktop storefront platform: {platform}")
    expected_signing, expected_channel = REQUIRED_PUBLIC_SIGNING[platform]
    canonical_name = ARTIFACTS[platform]

    release = client.request_json("GET", f"/releases/tags/{urllib.parse.quote(gitea_tag, safe='')}", allow_404=True)
    require(isinstance(release, dict), f"Gitea release {gitea_tag!r} not found in {client.repo}")
    require(release.get("draft") is False, f"Gitea release {gitea_tag!r} is still a draft")
    require(release.get("target_commitish") == source_revision,
            f"Gitea release {gitea_tag!r} target_commitish differs from {source_revision}")

    assets: dict[str, dict] = {}
    for row in release.get("assets") or []:
        name = row.get("name")
        require(isinstance(name, str) and name not in assets, f"invalid or duplicate Gitea asset in {gitea_tag!r}")
        assets[name] = row

    require("SHA256SUMS" in assets and "pilot.json" in assets and canonical_name in assets,
            f"Gitea release {gitea_tag!r} must contain {canonical_name}, pilot.json, and SHA256SUMS")

    sums_raw, sums_bytes, sums_sha = client.download_asset(assets["SHA256SUMS"]["browser_download_url"])
    require(sums_raw is not None and sums_bytes == assets["SHA256SUMS"].get("size") and sums_bytes <= 65536,
            "invalid Gitea SHA256SUMS download")
    require(sums_sha == approved_sums_sha256,
            f"Gitea SHA256SUMS digest {sums_sha} differs from approved {approved_sums_sha256}")
    digests = gitea.parse_sha256sums(sums_raw)
    require(set(assets) == set(digests) | {"SHA256SUMS"},
            f"Gitea release {gitea_tag!r} asset list differs from SHA256SUMS")

    pilot_raw, pilot_bytes, pilot_sha = client.download_asset(assets["pilot.json"]["browser_download_url"])
    require(pilot_raw is not None and pilot_bytes == assets["pilot.json"].get("size")
            and pilot_sha == digests.get("pilot.json"), "Gitea pilot.json digest mismatch")
    manifest = json.loads(pilot_raw.decode("utf-8"))
    require(
        isinstance(manifest, dict)
        and manifest.get("platform") == platform
        and manifest.get("source_sha") == source_revision
        and manifest.get("channel") == expected_channel
        and manifest.get("signing") == expected_signing,
        f"Gitea pilot.json for {platform} must declare channel={expected_channel!r} and signing={expected_signing!r}",
    )
    entries = manifest.get("files")
    require(isinstance(entries, list) and len(entries) == 1 and entries[0].get("name") == canonical_name,
            f"Gitea pilot.json for {platform} must list exact public installer {canonical_name}")
    expected_pkg_bytes = entries[0].get("bytes")
    expected_pkg_sha = entries[0].get("sha256")
    require(type(expected_pkg_bytes) is int and expected_pkg_bytes > 0
            and sha(expected_pkg_sha) and digests.get(canonical_name) == expected_pkg_sha,
            f"Gitea pilot.json and SHA256SUMS disagree on {canonical_name}")

    pkg_row = assets[canonical_name]
    require(pkg_row.get("size") == expected_pkg_bytes, f"Gitea asset size differs for {canonical_name}")
    pkg_url = pkg_row.get("browser_download_url")
    require(isinstance(pkg_url, str) and bool(pkg_url), f"missing download URL for {canonical_name}")

    # Stream directly through GiteaClient's same-origin no-redirect opener to disk.
    try:
        resolved_pkg_url = client.resolve_asset_url(pkg_url)
    except gitea.GiteaReleaseError as error:
        raise ValueError("refusing to download Gitea package from an unexpected origin") from error
    pkg_dest = work_dir / canonical_name
    req = gitea.urllib.request.Request(resolved_pkg_url, headers=client._headers(), method="GET")
    hasher = hashlib.sha256()
    written = 0
    try:
        with client._opener.open(req, timeout=client.timeout) as resp, pkg_dest.open("xb") as out_stream:
            while True:
                chunk = resp.read(gitea.CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                # Stop reading as soon as the server exceeds the manifest size;
                # the SHA-256 check below would refuse the package anyway.
                if written > expected_pkg_bytes:
                    raise ValueError(f"downloaded {canonical_name} bytes exceeded the Gitea manifest")
                hasher.update(chunk)
                out_stream.write(chunk)
    except (gitea.urllib.error.HTTPError, gitea.urllib.error.URLError) as error:
        raise ValueError(f"failed to download {canonical_name} from Gitea: {error}") from error

    actual_sha = hasher.hexdigest()
    require(written == expected_pkg_bytes and actual_sha == expected_pkg_sha,
            f"downloaded {canonical_name} bytes or SHA-256 differed from Gitea manifest")

    if witness is not None:
        _verify_witness_receipt(
            witness["receipt"],
            witness["signature"],
            platform=platform,
            source_revision=source_revision,
            artifact_sha256=actual_sha,
            public_key=witness["public_key"],
        )

    return pkg_dest, {"name": canonical_name, "bytes": written, "sha256": actual_sha}


def prepare_android_from_directory(
    bundle_dir: Path,
    *,
    tag: str,
    source_revision: str,
    approved_sums_sha256: str,
    destination: Path,
) -> str:
    """Project a verified Google Play Universal APK bundle directory for public publication."""
    require(tag == storefront.ANDROID_TAG, f"expected {storefront.ANDROID_TAG} for Android bundle projection")
    require(not destination.exists() and not destination.is_symlink(), "storefront output already exists")
    require(bundle_dir.is_dir() and not bundle_dir.is_symlink(), "expected Android bundle directory")
    require(sha(source_revision, 40) and sha(approved_sums_sha256), "invalid Android release identity")

    sums_path = bundle_dir / "SHA256SUMS"
    require(sums_path.is_file() and not sums_path.is_symlink() and sums_path.stat().st_size <= 65536,
            "missing or oversized Android SHA256SUMS")
    require(digest(sums_path) == approved_sums_sha256, "Android SHA256SUMS digest differs from --approved-sums")
    digests = gitea.parse_sha256sums(sums_path.read_bytes())

    apks = [name for name in digests if re.fullmatch(storefront.APK_PATTERN, name)]
    require(len(apks) == 1 and "android-field-release.json" in digests,
            "Android bundle requires one universal APK and android-field-release.json in SHA256SUMS")
    apk_name = apks[0]
    for name, expected_sha in digests.items():
        member = bundle_dir / name
        require(member.is_file() and not member.is_symlink() and digest(member) == expected_sha,
                f"Android bundle file differs from SHA256SUMS: {name}")

    record = read_json(bundle_dir / "android-field-release.json", 65536)
    apk_path = bundle_dir / apk_name
    apk_bytes = apk_path.stat().st_size
    apk_sha = digests[apk_name]
    code = int(re.fullmatch(storefront.APK_PATTERN, apk_name)[1])
    require(
        record.get("source_revision") == source_revision
        and record.get("version_name") == "0.1.0"
        and record.get("application_id") == "org.openradioinspector.field"
        and type(record.get("version_code")) is int
        and record["version_code"] == code
        and record.get("apk") == apk_name
        and record.get("apk_sha256") == apk_sha
        and record.get("apk_bytes") == apk_bytes
        and sha(record.get("play_cert_sha256")),
        "Play release manifest differs from the universal APK",
    )

    blocked = _load_blocked_blobs()
    scan_public_binary(apk_path, blocked=blocked)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        output = Path(tmp) / "public"
        output.mkdir()
        shutil.copyfile(apk_path, output / apk_name)
        index = {
            "schema_version": 1,
            "tag": tag,
            "source_revision": source_revision,
            "artifacts": {"android": {"name": apk_name, "bytes": apk_bytes, "sha256": apk_sha}},
            "play_cert_sha256": record["play_cert_sha256"],
        }
        write_json(output / "release.json", index)
        write_sums(output)
        verify_sums(output, {apk_name, "release.json"})
        public_sums = digest(output / "SHA256SUMS")
        storefront.check_public(output, tag, source_revision, public_sums)
        output.rename(destination)
    return public_sums


def prepare_from_gitea(
    client: gitea.GiteaClient,
    *,
    tag: str,
    source_revision: str,
    sources: dict[str, tuple[str, str]],
    destination: Path,
    witnesses: dict[str, dict] | None = None,
) -> str:
    """Project verified private Gitea release(s) into an atomic public storefront folder."""
    selected, _ = storefront.platforms(tag)
    require(tag != storefront.ANDROID_TAG, "use prepare_android_from_directory for android-field-v0.1.0")
    require(not destination.exists() and not destination.is_symlink(), "storefront output already exists")
    require(set(sources) == set(selected), "Gitea sources do not match target tag platforms")
    if witnesses:
        require(set(witnesses) <= set(selected), "unexpected witness platform")

    verify_gitea_repository(client, source_revision)
    blocked = _load_blocked_blobs()

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        work = Path(tmp)
        private_stage = work / "private"
        private_stage.mkdir()
        output = work / "public"
        output.mkdir()

        artifacts: dict[str, dict] = {}
        for platform in selected:
            gitea_tag, approved_sums = sources[platform]
            plat_dir = private_stage / platform
            plat_dir.mkdir()
            pkg_path, row = fetch_verified_gitea_package(
                client,
                platform=platform,
                gitea_tag=gitea_tag,
                source_revision=source_revision,
                approved_sums_sha256=approved_sums,
                work_dir=plat_dir,
                witness=(witnesses or {}).get(platform),
            )
            scan_public_binary(pkg_path, blocked=blocked)
            shutil.copyfile(pkg_path, output / row["name"])
            artifacts[platform] = row

        index = {
            "schema_version": 1,
            "tag": tag,
            "source_revision": source_revision,
            "artifacts": artifacts,
        }
        write_json(output / "release.json", index)
        write_sums(output)
        public_sums = digest(output / "SHA256SUMS")
        storefront.check_public(output, tag, source_revision, public_sums)
        output.rename(destination)
    return public_sums


def publish_to_storefront(
    directory: Path,
    *,
    tag: str,
    source_revision: str,
    public_sums_sha256: str,
    public_revision: str,
    skip_download_verify: bool = False,
) -> dict:
    """Publish a prepared public folder to immutable GitHub Releases on qlolp/openradioinspector-releases."""
    prerelease = storefront.check_public(directory, tag, source_revision, public_sums_sha256)
    require(sha(public_revision, 40) and public_revision != source_revision,
            "source history must remain private (public_revision must differ from source_revision)")
    target = storefront.PublicRepository(public_revision)
    pages = publish.github("--paginate", "--slurp", target.base + "releases?per_page=100")
    existing = [rel for page in pages for rel in page]
    index = read_json(directory / "release.json", 65536)
    storefront.require_prior(tag, source_revision, index["artifacts"], existing)
    release = target.publish_files(
        directory,
        tag,
        prerelease,
        storefront.release_body(tag, source_revision, public_sums_sha256),
    )
    if not skip_download_verify:
        storefront.verify_downloads(directory, tag)
    return release


def _parse_witness_args(entries: list[str] | None) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for item in entries or []:
        parts = item.split(":", 3)
        require(len(parts) == 4 and parts[0] in ARTIFACTS,
                "expected --witness PLATFORM:RECEIPT_PATH:SIG_PATH:PUBKEY_FILE")
        platform, rec, sig, key_file = parts
        require(platform not in result, f"duplicate witness entry for {platform}")
        key_path = Path(key_file)
        require(key_path.is_file() and not key_path.is_symlink(), f"missing witness public key file: {key_file}")
        result[platform] = {
            "receipt": Path(rec),
            "signature": Path(sig),
            "public_key": key_path.read_text(encoding="utf-8").strip(),
        }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)

    p_prep = sub.add_parser("prepare", help="Verify private Gitea release(s) and materialize public storefront assets")
    p_prep.add_argument("tag", help="Public storefront tag (for example v0.4.0-macos.rc.1, v0.4.0, android-field-v0.1.0)")
    p_prep.add_argument("source_revision", help="Full 40-char lowercase Git SHA in private Gitea")
    p_prep.add_argument("directory", type=Path, help="New local staging directory for public assets")
    p_prep.add_argument("--gitea-server", default=None,
                        help="Private Gitea HTTPS site; defaults to ORI_GITEA_SERVER or ORI_GITEA_SITE")
    p_prep.add_argument("--gitea-repo", default=DEFAULT_GITEA_REPO)
    p_prep.add_argument("--gitea-token-file", type=Path, default=None)
    p_prep.add_argument("--gitea-tag", default=None, help="Single-platform private Gitea release tag")
    p_prep.add_argument("--approved-sums", default=None, help="Approved SHA-256 of private SHA256SUMS")
    p_prep.add_argument("--gitea-source", action="append", default=None,
                        help="Platform mapping PLATFORM=GITEA_TAG:SHA256SUMS_SHA256 (repeatable, required for v0.4.0)")
    p_prep.add_argument("--android-bundle-dir", type=Path, default=None,
                        help="Local verified Play Universal APK directory for android-field-v0.1.0")
    p_prep.add_argument("--witness", action="append", default=None,
                        help="Optional Ed25519 witness verification PLATFORM:RECEIPT:SIG:PUBKEY_FILE")

    p_pub = sub.add_parser("publish", help="Publish a prepared public directory to qlolp/openradioinspector-releases")
    p_pub.add_argument("tag")
    p_pub.add_argument("source_revision")
    p_pub.add_argument("checksums", help="SHA-256 of the prepared public SHA256SUMS printed by prepare")
    p_pub.add_argument("directory", type=Path)
    p_pub.add_argument("--public-revision", required=True, help="40-char commit SHA on public storefront main")

    args = parser.parse_args(argv)
    selected, _ = storefront.platforms(args.tag)
    if args.operation == "prepare":
        if args.tag == storefront.ANDROID_TAG:
            require(args.android_bundle_dir is not None and args.approved_sums is not None,
                    "android-field-v0.1.0 requires --android-bundle-dir and --approved-sums")
            public_sums = prepare_android_from_directory(
                args.android_bundle_dir,
                tag=args.tag,
                source_revision=args.source_revision,
                approved_sums_sha256=args.approved_sums,
                destination=args.directory,
            )
        else:
            sources = parse_gitea_sources(args.gitea_source, args.gitea_tag, args.approved_sums, selected)
            witnesses = _parse_witness_args(args.witness)
            token = gitea.read_token(token_file=args.gitea_token_file)
            server = args.gitea_server or read_gitea_server()
            client = gitea.GiteaClient(server, args.gitea_repo, token)
            public_sums = prepare_from_gitea(
                client,
                tag=args.tag,
                source_revision=args.source_revision,
                sources=sources,
                destination=args.directory,
                witnesses=witnesses,
            )
        print(json.dumps({
            "operation": "prepare",
            "tag": args.tag,
            "source_revision": args.source_revision,
            "directory": str(args.directory),
            "public_sha256sums_sha256": public_sums,
        }, sort_keys=True))
        return 0

    release = publish_to_storefront(
        args.directory,
        tag=args.tag,
        source_revision=args.source_revision,
        public_sums_sha256=args.checksums,
        public_revision=args.public_revision,
    )
    print(json.dumps({
        "operation": "publish",
        "tag": args.tag,
        "source_revision": args.source_revision,
        "public_revision": args.public_revision,
        "html_url": release.get("html_url"),
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
