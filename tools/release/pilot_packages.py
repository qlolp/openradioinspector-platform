"""Build and verify private pilot packages from a clean, pinned checkout."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
PLATFORMS = {
    "macos": ("Darwin", {"arm64"}, (".dmg",)),
    "windows": ("Windows", {"amd64", "x86_64"}, (".exe",)),
    "pi": ("Linux", {"aarch64", "arm64"}, (".deb",)),
    "linux-amd64": ("Linux", {"x86_64", "amd64"}, (".deb",)),
    "android": ("Linux", {"x86_64", "amd64"}, (".apk", ".aab")),
    "ios": ("Darwin", {"arm64"}, (".xcarchive.zip",)),
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(directory, revision, target):
    manifest = directory / "pilot.json"
    if directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError("missing private pilot manifest")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if (not re.fullmatch(r"[0-9a-f]{40}", revision) or data["source_sha"] != revision
            or data["platform"] != target or data["channel"] != "engineering-pilot"):
        raise ValueError("pilot identity mismatch")
    entries = data["files"]
    expected = PLATFORMS[target][2]
    names = {entry["name"] for entry in entries}
    if (len(entries) != len(expected) or len(names) != len(entries)
            or {p.name for p in directory.iterdir()} != names | {"pilot.json"}):
        raise ValueError("unexpected pilot inventory")
    for entry, suffix in zip(entries, expected):
        name = entry["name"]
        if (not re.fullmatch(r"[A-Za-z0-9_.+ -]+", name) or not name.endswith(suffix)):
            raise ValueError("unexpected pilot filename")
        path = directory / name
        if (path.is_symlink() or not path.is_file() or path.stat().st_size == 0
                or path.stat().st_size != entry["bytes"] or digest(path) != entry["sha256"]):
            raise ValueError("pilot package bytes differ")
    return data


def stage(files, destination, revision, target):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "packages"
        staged.mkdir()
        entries = []
        for src in files:
            if src.is_symlink() or not src.is_file():
                raise ValueError("missing native package")
            dest = staged / src.name
            shutil.copyfile(src, dest)
            entries.append({"name": dest.name, "bytes": dest.stat().st_size, "sha256": digest(dest)})
        manifest = {"channel": "engineering-pilot", "platform": target, "source_sha": revision,
                    "files": entries}
        (staged / "pilot.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        verify(staged, revision, target)
        try:
            staged.rename(destination)
        except OSError:
            if not destination.exists():
                raise
            if verify(destination, revision, target) != manifest:
                raise ValueError("different bytes already staged for this candidate")
        return verify(destination, revision, target)


def one(directory, pattern):
    matches = list(directory.glob(pattern))
    if len(matches) != 1:
        raise ValueError(f"expected one {pattern} in {directory}, found {len(matches)}")
    return matches[0]


def build(target, revision, destination):
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if (not re.fullmatch(r"[0-9a-f]{40}", revision) or actual != revision
            or subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)):
        raise ValueError("a clean checkout at the requested full SHA is required")
    system, architectures, _ = PLATFORMS[target]
    if platform.system() != system or platform.machine().lower() not in architectures:
        raise ValueError(f"{target} requires a matching native builder")
    if destination.resolve().is_relative_to(ROOT):
        raise ValueError("use a private output directory outside the source tree")
    if destination.exists():
        return verify(destination, revision, target)
    env = dict(os.environ, ORI_BUILD_SOURCE_SHA=revision)

    def run(*args, cwd=ROOT):
        subprocess.run([str(arg) for arg in args], cwd=cwd, env=env, check=True)

    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch)
        if os.environ.get("ORI_PILOT_TEMPORARY_RUST") == "1":
            from tools.release import pilot_toolchain
            pilot_toolchain.prepare(target, out, env)
        if target in ("pi", "linux-amd64", "windows") and env.get("ORI_PILOT_TEMPORARY_NODE") == "1":
            from tools.release import pilot_toolchain
            pilot_toolchain.prepare_package_node(target, out, env)
        if target == "macos":
            run(sys.executable, "packaging/macos/build_personal_rc.py", "--output-dir", out / "mac")
            files = [one(out / "mac/packages", "*.dmg")]
        elif target in ("pi", "linux-amd64"):
            run("npm", "ci", "--prefix", "clients/web", "--no-audit", "--no-fund")
            profile = "pi-arm64" if target == "pi" else "linux-amd64"
            run(sys.executable, "packaging/pi/build_rc.py", "--platform", profile, "--output-dir", out / "deb")
            files = [one(out / "deb", "*.deb")]
        elif target == "windows":
            npm = shutil.which("npm.cmd", path=env.get("PATH"))
            if not npm:
                raise ValueError("Node and npm.cmd are required on Windows")
            env.pop("ORI_WINDOWS_DISTRIBUTION", None)
            # The Tauri wrapper and its prebuild read Cargo's target directory.
            env["CARGO_TARGET_DIR"] = str(ROOT / "clients/windows/target")
            for client in ("web", "windows"):
                run(npm, "ci", "--prefix", "clients/" + client)
            run(npm, "run", "build", "--", "--ci", "--", "--locked", cwd=ROOT / "clients/windows")
            files = [one(ROOT / "clients/windows/target/release/bundle/nsis", "*.exe")]
        elif target == "android":
            android = ROOT / "clients/android"
            run("cargo", "test", "--locked", "-p", "ori-android-field")
            run("bash", "gradlew", "--no-daemon", ":app:testDebugUnitTest",
                ":app:assembleDebug", ":app:bundleRelease", cwd=android)
            files = [android / "app/build/outputs/apk/debug/app-debug.apk",
                     android / "app/build/outputs/bundle/release/app-release.aab"]
        else:
            archive = out / "Field.xcarchive"
            run("xcodebuild", "-project", "clients/ios/Field.xcodeproj", "-scheme", "Field",
                "-configuration", "Release", "-destination", "generic/platform=iOS",
                "-derivedDataPath", out / "DerivedData", "-archivePath", archive,
                "CODE_SIGNING_ALLOWED=NO", "archive")
            if not (archive / "Products/Applications/Field.app/Info.plist").is_file():
                raise ValueError("missing iPhone application in archive")
            bundle = out / "Field.xcarchive.zip"
            run("ditto", "-c", "-k", "--keepParent", archive, bundle)
            files = [bundle]
        return stage(files, destination, revision, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "verify"])
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument("revision")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.action == "build":
        result = build(args.platform, args.revision, args.directory.absolute())
    else:
        result = verify(args.directory, args.revision, args.platform)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
