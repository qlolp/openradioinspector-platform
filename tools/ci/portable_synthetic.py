"""Run and compare the Linux x64/Python 3.12 synthetic job on GitHub and Azure."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import platform
import re
import subprocess
import sys
import time


PROFILE = "synthetic-ubuntu-latest-py3.12"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def proof(reports):
    runs = list(reports.glob("run-*/summary.json"))
    if len(runs) != 1:
        raise ValueError("expected one release report in this job")
    summary = read_json(runs[0])
    tests = read_json(runs[0].with_name("python-results.json"))
    baseline = read_json(reports / "baseline/baseline.json")
    sources = {name: baseline["sources"][name] for name in ("offered", "persisted", "verified")}
    # New baselines include PRAGMA user_version alongside the workload.
    # Keep accepting historical reports without it and reject unknown inputs.
    workload = dict(baseline["workload"])
    schema = workload.pop("archive_schema", 0)
    if (summary["successful"] is not True or summary["profile"] != "legacy"
            or summary["hardware_validation"] != "not_run" or summary["swift_requested"] is not False
            or tests["successful"] is not True or tests["unexpected_skips"] or tests["tests_run"] <= 0
            or type(schema) is not int or schema < 0
            or workload.get("synthetic") is not True
            or workload != {"synthetic": True, "sweeps": 128, "bins": 290}
            or baseline["raw_preserved"] is not True or set(sources.values()) != {128}):
        raise ValueError("release suite or raw source verification did not pass")
    # Compare identities of allowed skips without exporting host paths or diagnostic text.
    skip_ids = sorted(test for test, _reason in tests["skipped"])
    return {"tests": tests["tests_run"], "skipped": len(skip_ids),
            "skip_ids_sha256": hashlib.sha256(json.dumps(skip_ids).encode()).hexdigest(),
            "sources": sources, "bins": 290}


def run(args):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", args.source) or revision != args.source:
        raise ValueError("checkout differs from the requested full Git revision")
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"]):
        raise ValueError("pilot evidence requires a clean checkout of the requested revision")
    if sys.platform != "linux" or platform.machine().lower() != "x86_64" or sys.version_info[:2] != (3, 12):
        raise ValueError("the pilot requires native Linux x64 and Python 3.12")
    if args.run_id < 1 or args.attempt < 1:
        raise ValueError("invalid provider run or attempt")
    node = subprocess.check_output(["node", "--version"], text=True).strip()
    if not re.fullmatch(r"v26\.\d+\.\d+", node):
        raise ValueError("the pilot requires Node 26")
    reports = args.report_dir.resolve()
    reports.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    receipt = {"schema": 1, "profile": PROFILE, "provider": args.provider, "run_id": args.run_id,
               "attempt": args.attempt, "revision": revision, "python": platform.python_version(),
               "node": node, "platform": "linux-x86_64", "passed": False}
    stage = "release"
    try:
        commands = (
            ("release", ["xvfb-run", "-a", sys.executable, "-m", "tests.run_release_checks",
                         "--report-dir", str(reports)]),
            ("baseline", [sys.executable, "-m", "tests.modernization_baseline", "--report-dir",
                          str(reports / "baseline"), "--sweeps", "128", "--bins", "290"]),
        )
        for stage, command in commands:
            if args.provider == "azure":
                # Azure receives bounded metadata. The disposable agent keeps raw logs and fixtures.
                with (reports / (stage + ".log")).open("wb") as output:
                    subprocess.run(command, check=True, stdout=output, stderr=subprocess.STDOUT)
            else:
                subprocess.run(command, check=True)
        stage = "evidence"
        receipt["checks"] = proof(reports)
        receipt["passed"] = True
    finally:
        receipt["last_stage"] = stage
        receipt["checks_elapsed_seconds"] = round(time.monotonic() - start, 3)
        encoded = json.dumps(receipt, sort_keys=True, allow_nan=False)
        (reports / "portable-ci.json").write_text(encoded + "\n", encoding="utf-8")
        print("ORI_CI_RECEIPT " + encoded, flush=True)


def compare(github, azure):
    for receipt, provider in ((github, "github"), (azure, "azure")):
        if (receipt["schema"] != 1 or receipt["provider"] != provider or receipt["profile"] != PROFILE
                or receipt["passed"] is not True or receipt["last_stage"] != "evidence"
                or not re.fullmatch(r"[0-9a-f]{40}", receipt["revision"])
                or not re.fullmatch(r"3\.12\.\d+", receipt["python"])
                or not re.fullmatch(r"v26\.\d+\.\d+", receipt["node"])
                or receipt["platform"] != "linux-x86_64"
                or type(receipt["run_id"]) is not int or receipt["run_id"] < 1
                or type(receipt["attempt"]) is not int or receipt["attempt"] < 1
                or type(receipt["checks_elapsed_seconds"]) not in (int, float)
                or not math.isfinite(receipt["checks_elapsed_seconds"]) or receipt["checks_elapsed_seconds"] < 0):
            raise ValueError(f"invalid or unsuccessful {provider} receipt")
        checks = receipt["checks"]
        if (set(checks) != {"tests", "skipped", "skip_ids_sha256", "sources", "bins"}
                or type(checks["tests"]) is not int or checks["tests"] <= 0 or type(checks["skipped"]) is not int
                or not 0 <= checks["skipped"] < checks["tests"]
                or not re.fullmatch(r"[0-9a-f]{64}", checks["skip_ids_sha256"])
                or checks["sources"] != {"offered": 128, "persisted": 128, "verified": 128}
                or checks["bins"] != 290):
            raise ValueError(f"incomplete {provider} checks")
    for field in ("revision", "python", "node", "platform", "checks"):
        if github[field] != azure[field]:
            raise ValueError(f"provider receipts differ in {field}")
    return {"revision": github["revision"], "profile": PROFILE, "checks": github["checks"],
            "azure_minus_github_checks_seconds": round(azure["checks_elapsed_seconds"] - github["checks_elapsed_seconds"], 3),
            "runs": [{key: receipt[key] for key in ("provider", "run_id", "attempt", "checks_elapsed_seconds")}
                     for receipt in (github, azure)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    execute = commands.add_parser("run")
    execute.add_argument("--provider", choices=("github", "azure"), required=True)
    execute.add_argument("--source", required=True)
    execute.add_argument("--run-id", type=int, required=True)
    execute.add_argument("--attempt", type=int, required=True)
    execute.add_argument("--report-dir", type=Path, required=True)
    check = commands.add_parser("compare")
    check.add_argument("github", type=Path)
    check.add_argument("azure", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        run(args)
    else:
        print(json.dumps(compare(read_json(args.github), read_json(args.azure)), indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
