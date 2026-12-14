"""Prepare project-pinned tools for a single private native build."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[2]
RUSTUP_VERSION = "1.29.3"
# SHA-256 values from the corresponding official rustup archive.
DISTRIBUTIONS = {
    "macos": ("aarch64-apple-darwin", "63752a1919a3a4793173ec70f8f212621a7ce38ba6a246095984482f4de20f9f"),
    "windows": ("x86_64-pc-windows-msvc", "38027d51d69a5d05493627a0634dbea52d6cd793c8f072d2373d3f4163eec7db"),
    "pi": ("aarch64-unknown-linux-gnu", "9f608c142e0e38a78957d0661ba1dfaf0b6fb37184cfaa4b9a0aa57af6184282"),
    "linux-amd64": ("x86_64-unknown-linux-gnu", "b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55"),
}


NODE_VERSION = "26.13.0"
# Published in the v26.13.0 SHASUMS256.txt on nodejs.org.
LINUX_NODE = {
    "pi": ("arm64", "406fe3fbde1c054adff8b297c16fdb5af6659db327c1ac8acd46b56ef1af9a92"),
    "linux-amd64": ("x64", "d28a96af6c38596f6d9d97c0ee531c13d238d757742387d1928de822d959e997"),
}


def sha256_file(path):
    """Hash large installers incrementally, including on Python 3.10."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch_verified(url, path, checksum):
    if path.is_symlink():
        raise ValueError(f"{path.name} must not be a symlink")
    if path.is_file():
        if sha256_file(path) == checksum:
            return
        path.unlink()
    with urllib.request.urlopen(url, timeout=90) as response, path.open("xb") as out:
        shutil.copyfileobj(response, out)
    actual = sha256_file(path)
    if actual != checksum:
        path.unlink(missing_ok=True)
        raise ValueError(f"{path.name} SHA-256 mismatch")


def fetch_rustup(executable, host, checksum):
    url = f"https://static.rust-lang.org/rustup/archive/{RUSTUP_VERSION}/{host}/rustup-init{executable.suffix}"
    fetch_verified(url, executable, checksum)
    executable.chmod(0o700)


def private_windows_node(scratch):
    name = f"node-v{NODE_VERSION}-win-x64"
    archive = scratch / (name + ".zip")
    checksum = "dcc60d59a0746999f99064a01c020445d54d84228c691cdbf25b49ac3b59150a"
    fetch_verified(f"https://nodejs.org/dist/v{NODE_VERSION}/{archive.name}", archive, checksum)
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(scratch)
    directory = scratch / name
    if not all((directory / tool).is_file() for tool in ("node.exe", "npm.cmd")):
        raise ValueError("Windows Node distribution is missing its executables")
    return directory


def prepare_package_node(target, scratch, env):
    search = env.get("PATH", "")
    node = shutil.which("node", path=search)
    if node and shutil.which("npm.cmd" if target == "windows" else "npm", path=search):
        result = subprocess.run([node, "--version"], cwd=scratch, env=env, capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip() == f"v{NODE_VERSION}":
            return
    if target == "windows":
        directory = private_windows_node(scratch)
        env["PATH"] = os.pathsep.join((str(directory), search))
        return
    arch, checksum = LINUX_NODE[target]
    name = f"node-v{NODE_VERSION}-linux-{arch}"
    archive = scratch / (name + ".tar.xz")
    fetch_verified(f"https://nodejs.org/dist/v{NODE_VERSION}/{archive.name}", archive, checksum)
    with tarfile.open(archive, "r:xz") as bundle:
        bundle.extractall(scratch, filter="data")
    env["PATH"] = os.pathsep.join((str(scratch / name / "bin"), search))


def prepare(target, scratch, env):
    if target == "ios":
        return
    host, checksum = DISTRIBUTIONS["linux-amd64" if target == "android" else target]
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10, pinned in requirements/core.lock
        import tomli as tomllib
    version = tomllib.loads((ROOT / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"]
    installed_root = Path(env.get("RUSTUP_HOME") or Path.home() / ".rustup")
    installed_bin = installed_root / "toolchains" / f"{version}-{host}" / "bin"
    search = os.pathsep.join((str(installed_bin), env.get("PATH", "")))
    compiler = shutil.which("rustc", path=search)
    if compiler and shutil.which("cargo", path=search):
        result = subprocess.run([compiler, "--version"], cwd=scratch, env=env, capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.startswith(f"rustc {version} "):
            libraries = subprocess.check_output([compiler, "--print", "sysroot"], cwd=scratch, env=env, text=True)
            if target != "android" or (Path(libraries.strip()) / "lib/rustlib/aarch64-linux-android/lib").is_dir():
                env["PATH"] = search
                return

    # Run the verified manager under the rustup name. Its toolchain subcommand
    # installs only into these private directories and does not install shell shims.
    executable = scratch / ("rustup.exe" if target == "windows" else "rustup")
    fetch_rustup(executable, host, checksum)
    env.update(RUSTUP_HOME=str(scratch / "rustup-home"), CARGO_HOME=str(scratch / "cargo-home"),
               RUSTUP_DIST_SERVER="https://static.rust-lang.org")
    name = f"{version}-{host}"
    command = [str(executable), "toolchain", "install", name, "--profile", "minimal", "--no-self-update"]
    if target == "android":
        command.extend(["--target", "aarch64-linux-android"])
    subprocess.run(command, env=env, cwd=scratch, check=True)
    installed = Path(env["RUSTUP_HOME"]) / "toolchains" / name / "bin"
    env["PATH"] = os.pathsep.join((str(installed), env.get("PATH", "")))

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Print the verified private Windows Node directory.")
    parser.add_argument("scratch", type=Path)
    args = parser.parse_args()
    print(private_windows_node(args.scratch.resolve()))


# Android Field pins from clients/android/app/build.gradle.kts and docs/field/distribution.md.
# SHA-256 values were computed from the archives downloaded from dl.google.com/android/repository.
ANDROID_SDK_PACKAGES = (
    ("platforms/android-36/android.jar", "platform-36_r02.zip",
     "37607369a28c5b640b3a7998868d45898ebcb777565a0e85f9acf36f29631d2e", "android-36"),
    ("build-tools/36.0.0/aapt2", "build-tools_r36_linux.zip",
     "5d9ac77fb6ff43d9da518a337b4fcf8f9097113df531d99ccefe80ef7ce8250b", "36.0.0"),
    ("platform-tools/adb", "platform-tools_r37.0.4-linux.zip",
     "dc3b78d8707b2163a510bc6a4715315e7735df71282d5112544fceeb96ad9ec8", "platform-tools"),
    ("ndk/28.2.13676358/source.properties", "android-ndk-r28c-linux.zip",
     "dfb20d396df28ca02a8c708314b814a4d961dc9074f9a161932746f815aa552f", "28.2.13676358"),
)
ANDROID_SDK_REPOSITORY = "https://dl.google.com/android/repository/"


def _extract_sdk_zip(archive, destination):
    """Extract an SDK archive, keeping Unix modes and symlinks (zipfile drops both)."""
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            target = destination / info.filename
            if not target.resolve().is_relative_to(destination.resolve()):
                raise ValueError(f"unsafe path in {archive.name}: {info.filename}")
            mode = info.external_attr >> 16
            if mode & 0o170000 == 0o120000:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(bundle.read(info).decode())
                continue
            bundle.extract(info, destination)
            if mode & 0o111 and target.is_file():
                target.chmod(target.stat().st_mode | 0o111)


def _java_home(env):
    configured = env.get("JAVA_HOME")
    if configured and (Path(configured) / "bin" / "java").is_file():
        return Path(configured)
    java = shutil.which("java", path=env.get("PATH", ""))
    if java:
        return Path(java).resolve().parent.parent
    candidates = [Path.home() / "jdk17", *sorted((Path.home() / ".gradle" / "jdks").glob("*")),
                  Path("/usr/lib/jvm/java-17-openjdk-amd64"), Path.home() / "jdk21"]
    return next((path for path in candidates if (path / "bin" / "java").is_file()), None)


def _sdk_complete(sdk):
    return sdk is not None and all((Path(sdk) / marker).is_file() for marker, *_ in ANDROID_SDK_PACKAGES)


def prepare_android(scratch, env):
    """Point the Android build at a JDK and SDK, provisioning pinned SDK packages privately if needed."""
    java_home = _java_home(env)
    if java_home is None:
        raise ValueError("Android build needs a JDK (JDK 17 or newer); set JAVA_HOME")
    env["JAVA_HOME"] = str(java_home)
    env["PATH"] = os.pathsep.join((str(java_home / "bin"), env.get("PATH", "")))

    configured = env.get("ANDROID_HOME") or env.get("ANDROID_SDK_ROOT")
    sdk = Path(configured) if configured else Path.home() / "android-sdk"
    if not _sdk_complete(sdk):
        private = Path(env.get("ORI_ANDROID_SDK_CACHE") or Path.home() / ".cache" / "ori-pilot-android-sdk")
        if not _sdk_complete(private):
            downloads = scratch / "android-sdk-downloads"
            downloads.mkdir(exist_ok=True)
            private.mkdir(mode=0o700, parents=True, exist_ok=True)
            for marker, archive, checksum, destination in ANDROID_SDK_PACKAGES:
                if (private / marker).is_file():
                    continue
                fetch_verified(ANDROID_SDK_REPOSITORY + archive, downloads / archive, checksum)
                parent = (private / marker).parent.parent
                parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=parent) as staging:
                    _extract_sdk_zip(downloads / archive, Path(staging))
                    roots = list(Path(staging).iterdir())
                    if len(roots) != 1 or not roots[0].is_dir():
                        raise ValueError(f"unexpected layout in {archive}")
                    target = parent / destination
                    if target.exists():
                        shutil.rmtree(target)
                    roots[0].rename(target)
        if not _sdk_complete(private):
            raise ValueError(f"Android SDK at {private} lacks API 36, Build Tools 36.0.0 or NDK 28.2.13676358")
        sdk = private
    env["ANDROID_HOME"] = env["ANDROID_SDK_ROOT"] = str(sdk)
