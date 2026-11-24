"""Run the existing synthetic release checks on a matching native Gitea pilot runner."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time


HOSTS = {
    "linux-x64": ("Linux", {"x86_64", "amd64"}),
    "linux-arm64": ("Linux", {"arm64", "aarch64"}),
    "windows-x64": ("Windows", {"x86_64", "amd64"}),
    "macos-arm64": ("Darwin", {"arm64", "aarch64"}),
}


def require_host(lane):
    system, architectures = HOSTS[lane]
    if platform.system() != system or platform.machine().lower() not in architectures:
        raise ValueError(f"runner OS/architecture does not match {lane}")


def checkout_revision(source):
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=normal",
                                "--ignore-submodules=none"], cwd=source):
        raise ValueError("pilot requires a clean source checkout")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()


def commands(lane, reports):
    py = sys.executable
    release = [py, "-m", "tests.run_release_checks"]
    prefix = []
    if lane.startswith("linux-"):
        release = ["xvfb-run", "-a", *release]
    elif lane == "macos-arm64":
        prefix = [["bash", "macos/ci/select-xcode.sh"]]
        release = [py, "macos/ci/native_ci.py", "--", *release, "--swift"]
    elif lane == "windows-x64":
        prefix = [[py, "-m", "unittest", "tests.test_windows_audio_stream.AudioCancellationTests"],
                  [py, "-m", "unittest", "tests.test_event_stream_writer",
                   "tests.test_http_event_stream_lifecycle", "tests.test_durable_sse"]]
    return [*prefix, [*release, "--report-dir", str(reports / "release")],
            [py, "-m", "tests.modernization_baseline", "--report-dir", str(reports / "baseline"),
             "--sweeps", "128", "--bins", "290"]]


def run(lane, source, revision, reports):
    require_host(lane)
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or checkout_revision(source) != revision:
        raise ValueError("source revision differs from the requested commit")
    reports = reports.resolve()
    reports.mkdir(mode=0o700, parents=True, exist_ok=False)
    receipt = {"lane": lane, "revision": revision, "os": platform.system(), "architecture": platform.machine(),
               "python": platform.python_version(), "passed": False, "completed_steps": 0,
               "started_utc": datetime.now(timezone.utc).isoformat(), "hardware_tested": False}
    if os.environ.get("GITEA_ACTIONS") == "true":
        receipt["gitea_run_id"] = os.environ.get("GITHUB_RUN_ID")
        receipt["workflow_revision"] = os.environ.get("GITHUB_SHA")
    start = time.monotonic()
    try:
        receipt["node"] = subprocess.check_output(["node", "--version"], text=True).strip()
        if sys.version_info[:2] != (3, 12) or not re.fullmatch(r"v26\.\d+\.\d+", receipt["node"]):
            raise ValueError("provision Python 3.12 and Node 26 for this pilot")
        for index, command in enumerate(commands(lane, reports), 1):
            with (reports / f"step-{index}.log").open("xb") as out:
                subprocess.run(command, cwd=source, stdout=out, stderr=subprocess.STDOUT, check=True)
            receipt["completed_steps"] = index
        data = json.loads((reports / "baseline/baseline.json").read_text(encoding="utf-8"))
        counts = {key: data["sources"][key] for key in ("offered", "persisted", "verified")}
        if (data["raw_preserved"] is not True or data["workload"] != {"synthetic": True, "sweeps": 128, "bins": 290}
                or set(counts.values()) != {128}):
            raise ValueError("archived synthetic sources differ from the offered baseline")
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
    args = parser.parse_args()
    try:
        run(args.lane, args.source.resolve(), args.revision, args.report_dir)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
