"""Run the existing synthetic release checks on a matching native Gitea pilot runner."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PureWindowsPath
import platform
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


HOSTS = {
    "linux-x64": ("Linux", {"x86_64", "amd64"}),
    "linux-arm64": ("Linux", {"arm64", "aarch64"}),
    "windows-x64": ("Windows", {"x86_64", "amd64"}),
    "macos-arm64": ("Darwin", {"arm64", "aarch64"}),
}

# The workflow job cap is 45 minutes. 40 minutes leaves headroom for
# checkout, baseline, and shutdown; the product default of 600s is too
# tight for the full native suite on macOS (with Swift) and Windows.
RELEASE_COMMAND_TIMEOUT = 2400
REQUIRED_WORKLOAD = {"synthetic": True, "sweeps": 128, "bins": 290}


def require_host(lane):
    system, architectures = HOSTS[lane]
    if platform.system() != system or platform.machine().lower() not in architectures:
        raise ValueError(f"runner OS/architecture does not match {lane}")


def docs_only_changes(paths):
    """Conservative docs-only selection; any doubt keeps the full synthetic suite.

    The operator guide and iOS Field app pages ship inside installed packages,
    so their Markdown and images are build inputs, not documentation-only changes.
    """
    return bool(paths) and all(
        path.endswith(".md")
        and not path.startswith(("docs/operator-guide/", "docs/field/"))
        and not path.startswith("/")
        and ".." not in path.split("/")
        for path in paths)


def read_changed_files(path):
    """Read a NUL-terminated git diff --name-only -z list; fail closed to None."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or not raw.endswith(b"\0"):
        return None
    names = [os.fsdecode(part) for part in raw.split(b"\0")[:-1]]
    return names or None


def checkout_revision(source):
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=normal",
                                "--ignore-submodules=none"], cwd=source):
        raise ValueError("pilot requires a clean source checkout")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()


def macos_environment(source, reports, environment):
    developer = Path("/Applications/Xcode_27.2.app/Contents/Developer")
    env = {**environment, "DEVELOPER_DIR": str(developer)}
    def output(*cmd, settings=env):
        return subprocess.check_output(cmd, env=settings, cwd=source, text=True, timeout=90).strip()
    xcode = output("xcodebuild", "-version")
    swift_version = output("xcrun", "swift", "--version")
    if "Xcode 27.2" not in xcode.splitlines() or not re.search(r"^(Apple )?Swift version 6[.]4[.]2(?:\s|$)",
                                                               swift_version, re.MULTILINE):
        raise ValueError("Xcode 27.2 and Swift 6.4.2 are required")
    swift = Path(output("xcrun", "--find", "swift"))
    if not swift.resolve().is_relative_to(developer.resolve()):
        raise ValueError("Swift is outside the selected Xcode")
    # Use the source revision's C/C++ header preflight and apply its verified outputs to this process tree.
    with TemporaryDirectory(dir=reports) as tmp:
        probe = {**env, "RUNNER_TEMP": tmp, "GITHUB_ENV": str(Path(tmp) / "sdk.env")}
        sdk = json.loads(output(sys.executable, "macos/ci/prepare_c_sdk.py", settings=probe))
    env.update({k: sdk[k] for k in ("CC", "CXX", "SDKROOT")})
    env["PATH"] = str(swift.parent) + os.pathsep + env["PATH"]
    return env


def commands(lane, reports):
    py = sys.executable
    release = [py, "-m", "tests.run_release_checks",
               "--command-timeout", str(RELEASE_COMMAND_TIMEOUT)]
    prefix = []
    if lane.startswith("linux-"):
        release = ["xvfb-run", "-a", *release]
    elif lane == "macos-arm64":
        release = [py, "macos/ci/native_ci.py", "--report-dir", str(reports / "native-samples"),
                   "--", *release, "--swift"]
    elif lane == "windows-x64":
        prefix = [[py, "-m", "unittest", "tests.test_windows_audio_stream.AudioCancellationTests"],
                  [py, "-m", "unittest", "tests.test_event_stream_writer",
                   "tests.test_http_event_stream_lifecycle", "tests.test_durable_sse"]]
    return [*prefix, [*release, "--report-dir", str(reports / "release")],
            [py, "-m", "tests.modernization_baseline", "--report-dir", str(reports / "baseline"),
             "--sweeps", "128", "--bins", "290"]]



def verify_baseline(data):
    """Require the offered synthetic workload and 128 preserved sources.

    Extra workload keys such as archive_schema are ignored: modernization_baseline
    records the live PRAGMA user_version and is not required to match an exact dict.
    """
    counts = {key: data["sources"][key] for key in ("offered", "persisted", "verified")}
    workload = data["workload"]
    if (data["raw_preserved"] is not True
            or any(workload.get(key) != value for key, value in REQUIRED_WORKLOAD.items())
            or set(counts.values()) != {128}):
        raise ValueError("archived synthetic sources differ from the offered baseline")
    return counts


def failing_test_ids(logs):
    # Keep private exception messages, subtest parameters and paths on the runner.
    heading = re.compile(r"^(?:FAIL|ERROR): (\w+) \((tests(?:\.\w+)+)\)")
    names = set()
    for path in logs:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                match = heading.match(line)
                if match:
                    method, owner = match.groups()
                    names.add(owner if owner.endswith("." + method) else owner + "." + method)
                    if len(names) == 30:
                        return sorted(names)
    return sorted(names)


def release_diagnostics(directory):
    """Select public test identifiers and fixed error categories from this run."""
    snapshots = list(directory.glob("run-*/summary.json"))
    if len(snapshots) != 1:
        return {"summary_available": False}
    summary = snapshots[0]
    error = json.loads(summary.read_text(encoding="utf-8")).get("error") or ""
    error_class = error.partition(":")[0]
    result = {"summary_available": True}
    for name in ("ReleaseCheckError", "FileNotFoundError", "PermissionError", "TimeoutExpired",
                 "CalledProcessError", "UnicodeEncodeError", "OSError", "ValueError", "RuntimeError"):
        if error_class == name:
            result["exception"] = name
    for phase in ("python-node-tk", "monitoring-seven-day", "dependencies", "xcode-unsigned", "node"):
        if re.search(r"(?<![a-z0-9_-])" + phase + r"(?=[: ])", error):
            result["phase"] = phase
            break
    for pattern, label in ((r"active owned descendant", "active_owned_descendant"),
                           (r"exited with status -?[0-9]+", "nonzero_exit"),
                           (r"timed out|timeout", "timeout"), (r"release gate", "suite_gate"),
                           (r"synthetic monitoring acceptance", "monitoring_acceptance")):
        if re.search(pattern, error, re.I):
            result["reason"] = label
            break
    job = summary.with_name("python-node-tk.windows-job.json")
    if job.is_file():
        processes = json.loads(job.read_text(encoding="utf-8")).get("members", [])
        known = {"python.exe", "pythonw.exe", "node.exe", "git.exe", "git-filter-repo.exe", "git-lfs.exe",
                 "git-credential-manager.exe", "cmd.exe", "bash.exe", "sh.exe", "conhost.exe",
                 "powershell.exe", "pwsh.exe", "ssh.exe", "werfault.exe"}
        images = set()
        for row in processes:
            if row.get("membership") == "confirmed" and row.get("wait") == "not_signaled":
                name = PureWindowsPath(row.get("image", "")).name.lower()
                images.add(name if name in known else "other")
        result["active_job_images"] = sorted(images)
    suite = summary.with_name("python-results.json")
    if suite.is_file():
        data = json.loads(suite.read_text(encoding="utf-8"))
        count = data.get("tests_run")
        if type(count) is int and count >= 0:
            result["tests_run"] = count
        result["suite_successful"] = data.get("successful") is True
        result["unexpected_skips"] = sorted({row[0] for row in data.get("unexpected_skips", [])
            if isinstance(row, list) and len(row) == 2 and isinstance(row[0], str)
            and re.fullmatch(r"tests(?:\.\w+)+", row[0])})[:30]
    return result


def run(lane, source, revision, reports, changed_files=None):
    require_host(lane)
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or checkout_revision(source) != revision:
        raise ValueError("source revision differs from the requested commit")
    profile = "full"
    if changed_files is not None:
        paths = read_changed_files(changed_files)
        if paths is not None and docs_only_changes(paths):
            profile = "docs-only"
    reports = reports.resolve()
    reports.mkdir(mode=0o700, parents=True, exist_ok=False)
    receipt = {"lane": lane, "revision": revision, "os": platform.system(), "architecture": platform.machine(),
               "python": platform.python_version(), "passed": False, "completed_steps": 0,
               "profile": profile, "step_timings": [],
               "started_utc": datetime.now(timezone.utc).isoformat(), "hardware_tested": False}
    if os.environ.get("GITEA_ACTIONS") == "true":
        receipt["gitea_run_id"] = os.environ.get("GITHUB_RUN_ID")
        receipt["workflow_revision"] = os.environ.get("ORI_PILOT_WORKFLOW_SHA")
    start = time.monotonic()
    try:
        receipt["node"] = subprocess.check_output(["node", "--version"], text=True).strip()
        if sys.version_info[:2] != (3, 12) or not re.fullmatch(r"v26\.\d+\.\d+", receipt["node"]):
            raise ValueError("provision Python 3.12 and Node 26 for this pilot")
        env = dict(macos_environment(source, reports, os.environ) if lane == "macos-arm64" else os.environ)
        # Pi-class arm64 runners keep the conservative default; larger runners may
        # override ORI_CI_JOBS explicitly.
        env.setdefault("ORI_CI_JOBS", "2" if lane == "linux-arm64" else str(min(os.cpu_count() or 2, 8)))
        cache_root = env.get("ORI_PILOT_CACHE_ROOT")
        if cache_root:
            env["ORI_PILOT_CACHE_ROOT"] = str(Path(cache_root) / lane)
        receipt["jobs"] = env["ORI_CI_JOBS"]
        suite = commands(lane, reports)
        if profile == "docs-only":
            # Documentation outside the shipped operator guide cannot change the
            # synthetic workload; keep the archive baseline as the passing gate.
            suite = suite[-1:]
        for index, command in enumerate(suite, 1):
            step_log = reports / f"step-{index}.log"
            step_start = time.monotonic()
            with step_log.open("xb") as out:
                result = subprocess.run(command, cwd=source, stdout=out, stderr=subprocess.STDOUT, env=env)
            receipt["step_timings"].append(
                {"step": index, "elapsed_seconds": round(time.monotonic() - step_start, 3)})
            if result.returncode:
                receipt["failed_step"] = index
                receipt["exit_code"] = result.returncode
                try:
                    receipt["failed_tests"] = failing_test_ids(
                        [step_log, *sorted((reports / "release").glob("run-*/python-node-tk.log"))])
                    receipt["release_diagnostics"] = release_diagnostics(reports / "release")
                except (OSError, ValueError, TypeError, AttributeError):
                    receipt["diagnostics_unavailable"] = True
                result.check_returncode()
            receipt["completed_steps"] = index
        data = json.loads((reports / "baseline/baseline.json").read_text(encoding="utf-8"))
        counts = verify_baseline(data)
        receipt.update(passed=True, sources=counts)
    finally:
        receipt["elapsed_seconds"] = round(time.monotonic() - start, 3)
        encoded = json.dumps(receipt, sort_keys=True, allow_nan=False)
        (reports / "receipt.json").write_text(encoded + "\n", encoding="utf-8")
        print("ORI_GITEA_RECEIPT " + encoded, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=HOSTS, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--changed-files", type=Path,
                        help="NUL-terminated git diff --name-only -z list of the PR; absent or unreadable keeps the full suite")
    args = parser.parse_args()
    try:
        run(args.lane, args.source.resolve(), args.revision, args.report_dir, args.changed_files)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
