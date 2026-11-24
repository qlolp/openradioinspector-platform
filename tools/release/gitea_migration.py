"""Capture the distribution repository privately and verify a clean Git restoration."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


SOURCE = "qlolp/openradioinspector-app"
SOURCE_URL = f"https://github.com/{SOURCE}.git"
FILES = ("source.bundle", "reviews.json")


def git(*args, cwd=None):
    return subprocess.check_output(["git", *map(str, args)], cwd=cwd, text=True)


def ref_map(lines):
    result = {}
    for line in lines.splitlines():
        oid, ref = line.split()
        if ref in result:
            raise ValueError(f"duplicate ref {ref}")
        result[ref] = oid
    return result


def local_refs(repo):
    return ref_map(git("for-each-ref", "--format=%(objectname) %(refname)",
                       "refs/heads", "refs/tags", cwd=repo))


def fetch_args():
    return ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]


def source_refs():
    return ref_map(git(*fetch_args(), "ls-remote", "--refs", SOURCE_URL, "refs/heads/*", "refs/tags/*"))


def target_refs(remote, default_branch):
    url = urlsplit(remote)
    if (url.scheme not in ("https", "ssh") or not url.hostname or url.password is not None
            or (url.scheme == "https" and url.username is not None) or url.query or url.fragment):
        raise ValueError("target must be an HTTPS or SSH Git URL without embedded credentials")
    try:
        lines = subprocess.check_output(["git", "ls-remote", "--symref", "--", remote,
                                         "HEAD", "refs/heads/*", "refs/tags/*"],
                                        text=True, stderr=subprocess.DEVNULL).splitlines()
    except subprocess.CalledProcessError:
        raise ValueError("could not read Gitea refs with the configured Git credentials") from None
    if f"ref: refs/heads/{default_branch}\tHEAD" not in lines:
        raise ValueError("target default branch differs from source")
    return ref_map("\n".join(line for line in lines if not line.endswith(("\tHEAD", "^{}"))))


def api(path, many=False):
    endpoint = f"repos/{SOURCE}" + ("/" + path if path else "")
    if not many:
        return json.loads(subprocess.check_output(["gh", "api", endpoint]))
    endpoint += ("&" if "?" in endpoint else "?") + "per_page=100"
    rows = []
    page = 1
    while True:
        batch = json.loads(subprocess.check_output(["gh", "api", f"{endpoint}&page={page}"]))
        if not isinstance(batch, list):
            raise ValueError("GitHub did not return a list")
        rows.extend(batch)
        if len(batch) < 100:
            return rows
        page += 1


def review_export():
    pulls = api("pulls?state=all", True)
    for pull in pulls:
        number = int(pull["number"])
        pull["discussion"] = api(f"issues/{number}/comments", True)
        pull["reviews"] = api(f"pulls/{number}/reviews", True)
        pull["inline_comments"] = api(f"pulls/{number}/comments", True)
        pull["timeline"] = api(f"issues/{number}/timeline", True)
    issues = [row for row in api("issues?state=all", True) if "pull_request" not in row]
    for row in issues:
        row["discussion"] = api(f"issues/{int(row['number'])}/comments", True)
    releases = api("releases", True)
    if releases:
        raise ValueError("source has releases; preserve and verify their assets before cutover")
    return {"pull_requests": pulls, "issues": issues, "releases": releases}


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as data:
        for block in iter(lambda: data.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def make_manifest(folder, default_branch, refs):
    return {"format": 1, "source": SOURCE, "default_branch": default_branch, "refs": refs,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "sha256": {name: file_hash(folder / name) for name in FILES}}


def verify(folder, expected_refs=None):
    folder = folder.resolve()
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest["format"] != 1 or manifest["source"] != SOURCE or set(manifest["sha256"]) != set(FILES):
        raise ValueError("unrecognized source or snapshot format")
    for name in FILES:
        if file_hash(folder / name) != manifest["sha256"][name]:
            raise ValueError(f"checksum mismatch for {name}")
    refs = manifest["refs"]
    if "refs/heads/" + manifest["default_branch"] not in refs or (expected_refs is not None and refs != expected_refs):
        raise ValueError("source and snapshot refs differ")
    reviews = json.loads((folder / "reviews.json").read_text(encoding="utf-8"))
    bundle = folder / "source.bundle"
    with TemporaryDirectory(prefix="ori-git-restore-") as tmp:
        git("init", "--quiet", "--bare", "-b", manifest["default_branch"], tmp)
        git("bundle", "verify", bundle, cwd=tmp)
        git("fetch", "--quiet", "--no-tags", bundle,
            "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*", cwd=tmp)
        if local_refs(tmp) != refs:
            raise ValueError("restored refs differ from manifest")
        git("fsck", "--full", "--strict", cwd=tmp)
        active = [p for p in reviews["pull_requests"] if p["state"] == "open"]
        for pull in active:
            for side in ("head", "base"):
                branch = pull[side]
                oid = branch["sha"]
                if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid):
                    raise ValueError(f"invalid {side} commit for PR #{pull['number']}")
                same_repository = side == "base" or (branch.get("repo") or {}).get("full_name") == SOURCE
                if same_repository and refs.get("refs/heads/" + branch["ref"]) != oid:
                    raise ValueError(f"PR #{pull['number']} {side} differs from its captured branch")
                try:
                    git("cat-file", "-e", oid + "^{commit}", cwd=tmp)
                except subprocess.CalledProcessError as error:
                    raise ValueError(f"PR #{pull['number']} {side} missing from restored Git history") from error
    return {"branches": sum(k.startswith("refs/heads/") for k in refs),
            "tags": sum(k.startswith("refs/tags/") for k in refs), "open_prs": len(active),
            "draft_prs": sum(bool(p.get("draft")) for p in active), "issues": len(reviews["issues"]),
            "releases": len(reviews["releases"]), "git_fsck": "passed"}


def capture(folder):
    info = api("")
    if info["full_name"] != SOURCE or info["private"] is not True:
        raise ValueError("expected the private distribution repository")
    refs = source_refs()
    folder = folder.resolve()
    folder.mkdir(mode=0o700)
    bundle = folder / FILES[0]
    with TemporaryDirectory(prefix="ori-git-capture-") as tmp:
        git("init", "--quiet", "--bare", "-b", info["default_branch"], tmp)
        git(*fetch_args(), "fetch", "--quiet", "--no-recurse-submodules", "--no-tags", SOURCE_URL,
            "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*", cwd=tmp)
        if local_refs(tmp) != refs:
            raise ValueError("source refs changed during Git fetch")
        git("bundle", "create", bundle, "--branches", "--tags", cwd=tmp)
    reviews = review_export()
    write_json(folder / FILES[1], reviews)
    if reviews != review_export():
        raise ValueError("review metadata changed during export; capture again in a new folder")
    if source_refs() != refs:
        raise ValueError("source refs changed during review export")
    write_json(folder / "manifest.json", make_manifest(folder, info["default_branch"], refs))
    return verify(folder, refs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("capture", "verify"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("--target-remote", help="also compare every branch and tag advertised by this Gitea Git URL")
    args = parser.parse_args()
    if args.target_remote and args.command != "verify":
        parser.error("--target-remote requires verify")
    os.umask(0o077)
    try:
        if args.command == "capture":
            result = capture(args.folder)
        else:
            result = verify(args.folder)
            if args.target_remote:
                manifest = json.loads((args.folder / "manifest.json").read_text(encoding="utf-8"))
                if target_refs(args.target_remote, manifest["default_branch"]) != manifest["refs"]:
                    raise ValueError("target branch or tag refs differ from source")
                result["target_refs_match"] = True
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
