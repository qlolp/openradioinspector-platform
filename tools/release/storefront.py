"""Project an accepted immutable private release into the standalone public downloads repository."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile
from zipfile import ZipFile

from . import publish_release as publish, repository_settings as policy
from .publication_receipt import receipt_bytes
from .macos_rc_package import digest, read_json, write_json
from .release_artifacts import (ARTIFACTS, LINUX_AMD64, LINUX_RELEASE_TAG, STABLE_PLATFORMS,
                                checksum_list, keys, platform_tag, require, sha, verify_sums, write_sums)


ANDROID_TAG = "android-field-v0.1.0"
APK_PATTERN = r"OpenRadioInspector-Field-0[.]1[.]0-([1-9][0-9]{0,9})-universal[.]apk"


def platforms(tag):
    if tag == ANDROID_TAG:
        return ("android",), False
    if tag == "v0.4.0":
        return STABLE_PLATFORMS, False
    if tag == LINUX_RELEASE_TAG:
        return (LINUX_AMD64,), False
    match = re.search(r"[.]([1-9][0-9]{0,3})$", tag)
    if match:
        for platform in ARTIFACTS:
            if tag == platform_tag(platform, int(match[1])):
                return (platform,), True
    raise ValueError("unsupported storefront release tag")


def trusted_publication(run, jobs, tag, revision, run_id, attempt):
    android = tag == ANDROID_TAG
    workflow = "android-field-release.yml" if android else "promote-release.yml"
    branches = ("main",) if android else publish.BRANCHES
    require(run.get("id") == run_id and run.get("run_attempt") == attempt
            and run.get("path") == ".github/workflows/" + workflow and run.get("event") == "workflow_dispatch"
            and run.get("head_branch") in branches and run.get("head_repository", {}).get("full_name") == policy.REPOSITORY
            and sha(run.get("head_sha"), 40) and (android or run["head_sha"] == revision)
            and run.get("status") == "completed" and run.get("conclusion") == "success",
            "untrusted private publication workflow or attempt")
    rows = jobs["jobs"]
    publishers = [job for job in rows if job["name"] == "publish"]
    require(jobs.get("total_count") == len(rows) and len(publishers) == 1, "missing or ambiguous publisher")
    job = publishers[0]
    require(job.get("conclusion") == "success" and type(job.get("runner_id")) is int and job["runner_id"] > 0
            and job.get("labels") == ["ubuntu-24.04"] and
            any(step.get("name") == "Seal the publication receipt" and step.get("conclusion") == "success"
                for step in job.get("steps", [])), "trusted hosted publisher did not seal this publication")


def verify_receipt_archive(path, artifact, expected):
    require(path.stat().st_size == artifact["size_in_bytes"] and "sha256:" + digest(path) == artifact.get("digest"),
            "publication receipt archive digest differs from Actions")
    with ZipFile(path) as archive:
        entries = archive.infolist()
        require(len(entries) == 1 and entries[0].filename == "receipt.json" and entries[0].file_size == len(expected),
                "unexpected receipt archive entries or size")
        require(archive.read(entries[0]) == expected, "publisher receipt differs from the requested inventory")


def verify_publisher(source, release, tag, revision, sums, run_id, attempt):
    require(type(run_id) is int and run_id > 0 and type(attempt) is int and attempt > 0,
            "private publisher run ID and attempt required")
    path = f"actions/runs/{run_id}"
    run = source.api(f"{path}/attempts/{attempt}")
    trusted_publication(run, source.api(f"{path}/attempts/{attempt}/jobs?per_page=100"), tag, revision, run_id, attempt)
    main = source.api("branches/main")
    require(main.get("protected") is True and sha(main["commit"]["sha"], 40), "private main must be protected")
    for ancestor, descendant in ((revision, run["head_sha"]), (run["head_sha"], main["commit"]["sha"])):
        subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], check=True)
    name = f"storefront-publication-{run_id}-{attempt}"
    listing = source.api(f"{path}/artifacts?name={name}&per_page=100")
    rows = listing["artifacts"]
    require(listing.get("total_count") == len(rows) == 1, "publication receipt is missing or ambiguous")
    artifact = rows[0]
    require(artifact.get("name") == name and artifact.get("expired") is False
            and type(artifact.get("id")) is int and artifact["id"] > 0
            and 0 < artifact["size_in_bytes"] <= 65536 and re.fullmatch(r"sha256:[0-9a-f]{64}", artifact.get("digest") or "")
            and artifact.get("workflow_run", {}).get("id") == run_id,
            "invalid or expired private publication receipt")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "receipt.zip"
        with path.open("xb") as stream:
            publish.github(source.base + f"actions/artifacts/{artifact['id']}/zip", output=stream)
        verify_receipt_archive(path, artifact, receipt_bytes(release["id"], tag, revision, sums))


def asset_row(asset):
    return {"name": asset["name"], "bytes": asset["size"], "sha256": asset["digest"].removeprefix("sha256:")}


def source_inventory(release, tag, revision):
    selected, prerelease = platforms(tag)
    require(sha(revision, 40) and release.get("target_commitish") == revision and release.get("tag_name") == tag
            and release.get("immutable") is True and release.get("draft") is False
            and release.get("prerelease") is prerelease, "wrong private source release or tag")
    rows = release["assets"]
    assets = {row["name"]: row for row in rows}
    require(len(rows) == len(assets), "duplicate private asset")
    if tag == ANDROID_TAG:
        names = [name for name in assets if re.fullmatch(APK_PATTERN, name)]
        require(len(names) == 1, "expected one Play universal APK")
        packages = {"android": names[0]}
        record = "android-field-release.json"
        expected = {record, names[0], "android-field-acceptance.json", "android-field-acceptance.sigstore.json"}
    else:
        packages = {platform: ARTIFACTS[platform] for platform in selected}
        record = "release.json"
        expected = set().union(*(publish.platform_assets(platform) for platform in selected))
    require(assets.keys() == expected | {"SHA256SUMS"}, "unexpected or missing private release assets")
    for row in rows:
        require(row.get("state") == "uploaded" and type(row.get("id")) is int and row["id"] > 0
                and type(row.get("size")) is int and row["size"] > 0
                and re.fullmatch(r"sha256:[0-9a-f]{64}", row.get("digest") or ""), "invalid private asset metadata")
    require(len({row["id"] for row in rows}) == len(rows), "duplicate private asset ID")
    return assets, packages, record


def project(release, tag, revision, approved_sums, download, destination):
    """Validate the entire private inventory; materialize only the public allowlist atomically."""
    require(not destination.exists() and not destination.is_symlink(), "storefront output already exists")
    assets, packages, record_name = source_inventory(release, tag, revision)
    sums = assets["SHA256SUMS"]
    require(sha(approved_sums) and sums["digest"] == "sha256:" + approved_sums and sums["size"] <= 65536
            and assets[record_name]["size"] <= 65536, "private checksum approval or metadata size differs")
    with tempfile.TemporaryDirectory(dir=destination.parent) as work:
        private = Path(work)
        output = private / "public"
        output.mkdir()
        for name in ("SHA256SUMS", record_name):
            download(assets[name], private / name)
            publish.compare_remote(assets[name], private / name)
        expected = checksum_list({name: row["digest"][7:] for name, row in assets.items() if name != "SHA256SUMS"})
        require((private / "SHA256SUMS").read_bytes() == expected.encode("ascii"), "private checksum list differs")
        record = read_json(private / record_name, 65536)
        artifacts = {platform: asset_row(assets[name]) for platform, name in packages.items()}
        index = dict(schema_version=1, tag=tag, source_revision=revision, artifacts=artifacts)
        if tag == ANDROID_TAG:
            apk = artifacts["android"]
            code = int(re.fullmatch(APK_PATTERN, apk["name"])[1])
            require(record.get("source_revision") == revision and record.get("version_name") == "0.1.0"
                    and record.get("application_id") == "org.openradioinspector.field"
                    and type(record.get("version_code")) is int and record["version_code"] == code
                    and record.get("apk") == apk["name"] and record.get("apk_sha256") == apk["sha256"]
                    and record.get("apk_bytes") == apk["bytes"] and sha(record.get("play_cert_sha256")),
                    "Play release manifest differs from the immutable APK")
            index["play_cert_sha256"] = record["play_cert_sha256"]
        else:
            require(record == index, "private release manifest differs from the approved packages")
        for name in packages.values():
            download(assets[name], output / name)
            publish.compare_remote(assets[name], output / name)
        write_json(output / "release.json", index)
        write_sums(output)
        verify_sums(output, set(packages.values()) | {"release.json"})
        output.rename(destination)


class PublicRepository(publish.Repository):
    """Use a fresh, target-only installation token and an unrelated public Git history."""
    def __init__(self, public_revision):
        policy.verify_storefront()
        self.repo = policy.STOREFRONT
        self.base = f"repos/{policy.STOREFRONT}/"
        self.revision = public_revision
        require(sha(public_revision, 40), "invalid public storefront commit")
        main = self.api("branches/main")
        require(main.get("protected") is True and sha(main["commit"]["sha"], 40), "public main must be protected")
        comparison = self.api(f"compare/{public_revision}...{main['commit']['sha']}")
        require(comparison.get("merge_base_commit", {}).get("sha") == public_revision,
                "storefront tag must name a commit in public main")

    def immutable(self, tag):
        platforms(tag)
        require(self.api("immutable-releases").get("enabled") is True, "enable immutable releases on the storefront")
        issues = policy.check_ruleset(lambda method, path: self.api(path), policy.tag_ruleset(), administrative=False)
        require(not issues, ", ".join(issues))


def check_public(folder, tag, revision, approved):
    selected, prerelease = platforms(tag)
    require(sha(revision, 40) and sha(approved) and digest(folder / "SHA256SUMS") == approved, "public checksums differ")
    index = read_json(folder / "release.json", 65536)
    keys(index, {"schema_version", "source_revision", "artifacts", "tag"} | ({"play_cert_sha256"} if tag == ANDROID_TAG else set()),
         "public manifest")
    require(index["schema_version"] == 1 and index["tag"] == tag and index["source_revision"] == revision,
            "public manifest identity differs")
    keys(index["artifacts"], selected, "public platforms")
    names = set()
    for platform, row in index["artifacts"].items():
        keys(row, ("name", "bytes", "sha256"), "public asset")
        name = row["name"]
        if platform == "android":
            require(isinstance(name, str) and re.fullmatch(APK_PATTERN, name) and sha(index["play_cert_sha256"]),
                    "invalid public Android artifact")
        else:
            require(name == ARTIFACTS[platform], "wrong public package name")
        names.add(name)
        path = folder / name
        require(path.is_file() and not path.is_symlink() and type(row["bytes"]) is int and row["bytes"] == path.stat().st_size > 0
                and sha(row["sha256"]) and row["sha256"] == digest(path), "public package differs")
    verify_sums(folder, names | {"release.json"})
    return prerelease


def release_body(tag, revision, sums):
    return f"OpenRadioInspector {tag}\n\nSource commit `{revision}`\n\nSHA256SUMS `{sums}`"


def require_prior(tag, revision, artifacts, releases):
    selected, rc = platforms(tag)
    if tag == ANDROID_TAG or (rc and selected[0] in ("macos", LINUX_AMD64)):
        return
    needed = {"macos"} if rc else set(selected)
    for release in releases:
        if not (release.get("immutable") is True and release.get("draft") is False and release.get("prerelease") is True):
            continue
        prior_tag = release["tag_name"]
        try:
            previous, is_rc = platforms(prior_tag)
        except ValueError:
            continue
        platform = previous[0]
        if not is_rc or platform not in needed:
            continue
        rows = release["assets"]
        assets = {row["name"]: row for row in rows}
        name = ARTIFACTS[platform]
        if len(rows) != 3 or set(assets) != {name, "release.json", "SHA256SUMS"}:
            continue
        sums = (assets["SHA256SUMS"].get("digest") or "").removeprefix("sha256:")
        package = assets[name]
        if (sha(sums) and release.get("body") == release_body(prior_tag, revision, sums)
                and package.get("state") == "uploaded" and re.fullmatch(r"sha256:[0-9a-f]{64}", package.get("digest") or "")
                and (rc or asset_row(package) == artifacts[platform])):
            needed.remove(platform)
    require(not needed, "missing immutable public RC on these source bytes: " + ", ".join(sorted(needed)))


def verify_downloads(folder, tag):
    with tempfile.TemporaryDirectory() as temp:
        for path in sorted(folder.iterdir()):
            downloaded = Path(temp) / path.name
            url = f"https://github.com/{policy.STOREFRONT}/releases/download/{tag}/{path.name}"
            subprocess.run(["curl", "-qfsSL", "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
                            "--max-time", "900", "--output", str(downloaded), url], check=True)
            require(digest(downloaded) == digest(path), "anonymous download differs: " + path.name)
            downloaded.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "publish"))
    parser.add_argument("tag")
    parser.add_argument("source_revision")
    parser.add_argument("checksums", help="approved private SHA256SUMS for prepare, prepared public SHA256SUMS for publish")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--public-revision")
    parser.add_argument("--publication-run", type=int)
    parser.add_argument("--publication-attempt", type=int)
    args = parser.parse_args()
    platforms(args.tag)
    require(sha(args.source_revision, 40) and sha(args.checksums), "invalid release identity")
    if args.operation == "prepare":
        source = publish.Repository()
        require(publish.github(f"repos/{source.repo}").get("visibility") == "private", "expected the private source repository")
        publish.authorize_environment(source, "release-publication")
        source.require_tag(args.tag, args.source_revision)
        release = source.api("releases/tags/" + args.tag)
        verify_publisher(source, release, args.tag, args.source_revision, args.checksums,
                         args.publication_run, args.publication_attempt)
        def download(asset, path):
            with path.open("xb") as stream:
                publish.github("-H", "Accept: application/octet-stream", source.base + f"releases/assets/{asset['id']}", output=stream)
        project(release, args.tag, args.source_revision, args.checksums, download, args.directory)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write("checksums=" + digest(args.directory / "SHA256SUMS") + "\n")
    else:
        prerelease = check_public(args.directory, args.tag, args.source_revision, args.checksums)
        require(args.public_revision != args.source_revision, "source history must remain private")
        target = PublicRepository(args.public_revision)
        pages = publish.github("--paginate", "--slurp", target.base + "releases?per_page=100")
        require_prior(args.tag, args.source_revision, read_json(args.directory / "release.json")["artifacts"],
                      (release for page in pages for release in page))
        target.publish_files(args.directory, args.tag, prerelease, release_body(args.tag, args.source_revision, args.checksums))
        verify_downloads(args.directory, args.tag)


if __name__ == "__main__":
    main()
