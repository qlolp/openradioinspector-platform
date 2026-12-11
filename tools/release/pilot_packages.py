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


SIGNING_MODES = ("engineering", "developer-id", "authenticode", "distribution")
DISTRIBUTION_ARTIFACTS = {
    "macos": "OpenRadioInspector-0.4.0-macos-arm64.dmg",
    "windows": "OpenRadioInspector-0.4.0-windows-x64.exe",
    "pi": "OpenRadioInspector-0.4.0-pi-arm64.deb",
    "linux-amd64": "OpenRadioInspector-0.4.0-linux-amd64.deb",
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _validate_signing_target(target, signing):
    if signing not in SIGNING_MODES:
        raise ValueError("unsupported pilot signing mode")
    if signing == "developer-id" and target != "macos":
        raise ValueError("developer-id pilot signing is only supported for macos")
    if signing == "authenticode" and target != "windows":
        raise ValueError("authenticode pilot signing is only supported for windows")
    if signing == "distribution" and target not in ("pi", "linux-amd64"):
        raise ValueError("distribution pilot signing is only supported for pi and linux-amd64")


def _expected_channel(signing):
    if signing == "developer-id":
        return "developer-id-pilot"
    if signing == "authenticode":
        return "authenticode-pilot"
    if signing == "distribution":
        return "distribution-pilot"
    return "engineering-pilot"


def _expected_signing_tag(signing):
    if signing == "developer-id":
        return "developer-id"
    if signing == "authenticode":
        return "authenticode"
    if signing == "distribution":
        return "debian-sha256"
    return None


def _require_authenticode_env(env):
    if not env.get("ORI_WINDOWS_TIMESTAMP_URL"):
        raise ValueError("Authenticode signing requires ORI_WINDOWS_TIMESTAMP_URL")
    if env.get("ORI_WINDOWS_SIGNING_PROVIDER") == "azure":
        missing = [
            key
            for key in (
                "ORI_AZURE_SIGNING_ENDPOINT",
                "ORI_AZURE_SIGNING_ACCOUNT",
                "ORI_AZURE_SIGNING_PROFILE",
                "ORI_WINDOWS_CERT_SUBJECT",
            )
            if not env.get(key)
        ]
        if missing:
            raise ValueError("Azure Authenticode signing requires: " + ", ".join(missing))
        return "azure"
    if not (env.get("ORI_WINDOWS_CERT_SHA1") or env.get("ORI_WINDOWS_CERT_SUBJECT")):
        raise ValueError(
            "Authenticode signing requires ORI_WINDOWS_CERT_SHA1 or ORI_WINDOWS_CERT_SUBJECT"
        )
    return "certificate"


def _verify_frozen_authenticode(win_frozen, exe_path):
    if exe_path.name != DISTRIBUTION_ARTIFACTS["windows"]:
        raise ValueError("unexpected frozen Windows installer filename")
    frozen = win_frozen / "windows-manifest.json"
    if frozen.is_symlink() or not frozen.is_file():
        raise ValueError("missing frozen Authenticode manifest")
    evidence = json.loads(frozen.read_text(encoding="utf-8"))
    signing = evidence.get("signing")
    if (
        not isinstance(signing, dict)
        or signing.get("kind") != "authenticode"
        or not re.fullmatch(r"[0-9a-f]{40}", str(signing.get("certificate_sha1", "")))
        or signing.get("timestamp") != "RFC3161-SHA256"
        or signing.get("verified") != ["ori-core", "ori-supervisor", "ui", "nsis"]
    ):
        raise ValueError("frozen Windows evidence does not confirm timestamped Authenticode signing")


def _require_developer_id_env(env):
    if not env.get("ORI_MAC_CERT_SHA1") or not env.get("ORI_MAC_TEAM_ID"):
        raise ValueError(
            "Developer ID signing requires ORI_MAC_CERT_SHA1 and ORI_MAC_TEAM_ID"
        )
    if env.get("ORI_MAC_P12"):
        missing = [
            key
            for key in (
                "ORI_MAC_P12_PASSWORD",
                "ORI_NOTARY_P8",
                "ORI_NOTARY_KEY_ID",
                "ORI_NOTARY_ISSUER",
            )
            if not env.get(key)
        ]
        if missing:
            raise ValueError(
                "Ephemeral Developer ID keychain requires: " + ", ".join(missing)
            )
        return "ephemeral"
    if not (env.get("ORI_HOSTED_NOTARY_PROFILE") or env.get("ORI_NOTARY_PROFILE")):
        raise ValueError(
            "Developer ID signing requires ORI_NOTARY_PROFILE or ephemeral ORI_MAC_P12 credentials"
        )
    return "preprovisioned"


def _verify_frozen_developer_id(mac_out, dmg_path):
    if dmg_path.name.endswith("-adhoc.dmg"):
        raise ValueError("ad-hoc DMG cannot be staged as developer-id")
    frozen = mac_out / "frozen" / "macos-manifest.json"
    if frozen.is_symlink() or not frozen.is_file():
        raise ValueError("missing frozen Developer ID manifest")
    evidence = json.loads(frozen.read_text(encoding="utf-8"))
    signing = evidence.get("signing")
    if (
        not isinstance(signing, dict)
        or signing.get("kind") != "developer-id"
        or signing.get("hardened_runtime") is not True
        or signing.get("timestamp") is not True
        or signing.get("stapled") is not True
    ):
        raise ValueError("frozen macOS evidence does not confirm stapled Developer ID signing")


def verify(directory, revision, target, *, signing="engineering"):
    _validate_signing_target(target, signing)
    manifest = directory / "pilot.json"
    if directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError("missing private pilot manifest")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    expected_channel = _expected_channel(signing)
    if (not re.fullmatch(r"[0-9a-f]{40}", revision) or data["source_sha"] != revision
            or data["platform"] != target or data["channel"] != expected_channel):
        raise ValueError("pilot identity mismatch")
    expected_tag = _expected_signing_tag(signing)
    if expected_tag is not None:
        if data.get("signing") != expected_tag:
            raise ValueError("pilot signing mismatch")
    elif data.get("signing") == "adhoc" and target == "macos":
        # Legacy ad-hoc macOS pilot convention: a self-signed DMG published as
        # an engineering package. Reading is allowed, but the publisher applies
        # its own require-signing policy on top of this manifest.
        pass
    elif data.get("signing") not in (None, "engineering"):
        raise ValueError("pilot signing mismatch")
    entries = data["files"]
    expected = PLATFORMS[target][2]
    names = {entry["name"] for entry in entries}
    if (len(entries) != len(expected) or len(names) != len(entries)
            or {p.name for p in directory.iterdir()} != names | {"pilot.json"}):
        raise ValueError("unexpected pilot inventory")
    for entry, suffix in zip(entries, expected):
        name = entry["name"]
        if (not re.fullmatch(r"[A-Za-z0-9_.+~ -]+", name) or not name.endswith(suffix)):
            raise ValueError("unexpected pilot filename")
        if signing == "developer-id" and name.endswith("-adhoc.dmg"):
            raise ValueError("ad-hoc DMG cannot pass developer-id verification")
        if signing in ("authenticode", "distribution") and name != DISTRIBUTION_ARTIFACTS[target]:
            raise ValueError(f"distribution {target} package must be named {DISTRIBUTION_ARTIFACTS[target]}")
        path = directory / name
        if (path.is_symlink() or not path.is_file() or path.stat().st_size == 0
                or path.stat().st_size != entry["bytes"] or digest(path) != entry["sha256"]):
            raise ValueError("pilot package bytes differ")
    return data


def stage(files, destination, revision, target, *, signing="engineering"):
    _validate_signing_target(target, signing)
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
        manifest = {
            "channel": _expected_channel(signing),
            "platform": target,
            "source_sha": revision,
            "files": entries,
        }
        expected_tag = _expected_signing_tag(signing)
        if expected_tag is not None:
            manifest["signing"] = expected_tag
        (staged / "pilot.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        verify(staged, revision, target, signing=signing)
        try:
            staged.rename(destination)
        except OSError:
            if not destination.exists():
                raise
            if verify(destination, revision, target, signing=signing) != manifest:
                raise ValueError("different bytes already staged for this candidate")
        return verify(destination, revision, target, signing=signing)


def one(directory, pattern):
    matches = list(directory.glob(pattern))
    if len(matches) != 1:
        raise ValueError(f"expected one {pattern} in {directory}, found {len(matches)}")
    return matches[0]


def build(target, revision, destination, *, signing="engineering"):
    _validate_signing_target(target, signing)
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
        return verify(destination, revision, target, signing=signing)
    env = dict(os.environ, ORI_BUILD_SOURCE_SHA=revision)
    keychain_mode = _require_developer_id_env(env) if signing == "developer-id" else None
    authenticode_mode = _require_authenticode_env(env) if signing == "authenticode" else None

    def run(*args, cwd=ROOT, extra_env=None):
        subprocess.run([str(arg) for arg in args], cwd=cwd, env=extra_env or env, check=True)

    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch)
        if os.environ.get("ORI_PILOT_TEMPORARY_RUST") == "1":
            from tools.release import pilot_toolchain
            pilot_toolchain.prepare(target, out, env)
        if target in ("pi", "linux-amd64", "windows") and env.get("ORI_PILOT_TEMPORARY_NODE") == "1":
            from tools.release import pilot_toolchain
            pilot_toolchain.prepare_package_node(target, out, env)
        if target == "macos":
            mac_out = out / "mac"
            if signing == "developer-id":
                build_env = dict(env)
                keychain_root = None
                try:
                    if keychain_mode == "ephemeral":
                        keychain_root = out / "signing-keychain"
                        keychain_root.mkdir(mode=0o700)
                        env_file = keychain_root / "keychain.env"
                        env_file.touch(mode=0o600)
                        kc_env = dict(
                            build_env,
                            RUNNER_TEMP=str(keychain_root),
                            GITHUB_ENV=str(env_file),
                        )
                        run(
                            sys.executable,
                            "packaging/macos/signing_keychain.py",
                            "prepare",
                            extra_env=kc_env,
                        )
                        for line in env_file.read_text(encoding="utf-8").splitlines():
                            if "=" in line:
                                key, value = line.split("=", 1)
                                build_env[key] = value
                    run(
                        sys.executable,
                        "packaging/macos/build_personal_rc.py",
                        "--profile",
                        "rc1",
                        "--developer-id",
                        "--output-dir",
                        mac_out,
                        extra_env=build_env,
                    )
                finally:
                    if keychain_root is not None:
                        cleanup_env = dict(env, RUNNER_TEMP=str(keychain_root))
                        run(
                            sys.executable,
                            "packaging/macos/signing_keychain.py",
                            "cleanup",
                            extra_env=cleanup_env,
                        )
                frozen_dmg = mac_out / "frozen" / DISTRIBUTION_ARTIFACTS["macos"]
                dmg = frozen_dmg if frozen_dmg.is_file() else one(mac_out / "packages", "*.dmg")
                _verify_frozen_developer_id(mac_out, dmg)
                files = [dmg]
            else:
                run(sys.executable, "packaging/macos/build_personal_rc.py", "--output-dir", mac_out)
                files = [one(mac_out / "packages", "*.dmg")]
        elif target in ("pi", "linux-amd64"):
            run("npm", "ci", "--prefix", "clients/web", "--no-audit", "--no-fund")
            profile = "pi-arm64" if target == "pi" else "linux-amd64"
            deb_dir = out / "deb"
            if signing == "distribution":
                run(sys.executable, "packaging/pi/build_rc.py", "--platform", profile, "--distribution", "--output-dir", deb_dir)
                built_deb = one(deb_dir, "*.deb")
                meta = json.loads((deb_dir / "release.json").read_text(encoding="utf-8"))
                if meta.get("release_version") != "0.4.0" or meta.get("source_revision") != revision:
                    raise ValueError("distribution Debian build did not record release_version 0.4.0 and source SHA")
                frozen_dir = out / "frozen"
                if target == "pi":
                    from tools.release import release_artifacts
                    release_artifacts.freeze(
                        "pi",
                        meta,
                        {
                            "source_revision": revision,
                            "ui_sha256": meta["web_assets"]["/modern/index.html"],
                            "signing": {"kind": "debian-sha256"},
                        },
                        built_deb,
                        frozen_dir,
                    )
                    files = [frozen_dir / DISTRIBUTION_ARTIFACTS["pi"]]
                else:
                    frozen_dir.mkdir(parents=True, exist_ok=True)
                    canonical = frozen_dir / DISTRIBUTION_ARTIFACTS["linux-amd64"]
                    shutil.copyfile(built_deb, canonical)
                    files = [canonical]
            else:
                run(sys.executable, "packaging/pi/build_rc.py", "--platform", profile, "--output-dir", deb_dir)
                files = [one(deb_dir, "*.deb")]
        elif target == "windows":
            npm = shutil.which("npm.cmd", path=env.get("PATH"))
            if not npm:
                raise ValueError("Node and npm.cmd are required on Windows")
            env.pop("ORI_WINDOWS_DISTRIBUTION", None)
            # The Tauri wrapper and its prebuild read Cargo's target directory.
            env["CARGO_TARGET_DIR"] = str(ROOT / "clients/windows/target")
            for client in ("web", "windows"):
                run(npm, "ci", "--prefix", "clients/" + client)
            if signing == "authenticode":
                pwsh = shutil.which("pwsh", path=env.get("PATH")) or shutil.which("pwsh.exe", path=env.get("PATH"))
                if not pwsh:
                    raise ValueError("PowerShell 7 (pwsh) is required for Authenticode Windows builds")
                if authenticode_mode == "azure":
                    run(pwsh, "-NoProfile", "-NonInteractive", "-File", "packaging/windows/azure-signing.ps1")
                win_frozen = out / "windows-frozen"
                run(pwsh, "-NoProfile", "-NonInteractive", "-File", "packaging/windows/build_signed.ps1", "-Output", win_frozen)
                exe = one(win_frozen, "*.exe")
                _verify_frozen_authenticode(win_frozen, exe)
                files = [exe]
            else:
                run(npm, "run", "build", "--", "--ci", "--", "--locked", cwd=ROOT / "clients/windows")
                files = [one(ROOT / "clients/windows/target/release/bundle/nsis", "*.exe")]
        elif target == "android":
            from tools.release import pilot_toolchain
            pilot_toolchain.prepare_android(out, env)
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
        return stage(files, destination, revision, target, signing=signing)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "verify"])
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument("revision")
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--signing",
        choices=SIGNING_MODES,
        default="engineering",
        help="engineering (default), developer-id (macos), authenticode (windows), or distribution (pi/linux-amd64)",
    )
    args = parser.parse_args()
    if args.action == "build":
        result = build(args.platform, args.revision, args.directory.absolute(), signing=args.signing)
    else:
        result = verify(args.directory, args.revision, args.platform, signing=args.signing)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
