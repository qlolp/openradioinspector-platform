"""Run a private, serial pair of the original native concurrent workload.

Invoke in a clean, built checkout with the same tool versions as the build.
Hardware access is never requested. Only directories outside Git are accepted.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def utc():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024**2), b""):
            hasher.update(block)
    return hasher.hexdigest()


def web_digest():
    base = ROOT / "radioinspector/web/modern"
    if not (base / "index.html").is_file():
        raise ValueError("Missing packaged client")
    hashes = []
    for item in sorted(base.rglob("*")):
        if item.is_symlink():
            raise ValueError("Linked asset")
        if item.is_file():
            hashes.append([item.relative_to(base).as_posix(), digest(item)])
    return hashlib.sha256(json.dumps(hashes, separators=(",", ":")).encode()).hexdigest()


def host():
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in ("amd64", "x86_64"):
        return "windows-x64"
    if sys.platform == "linux" and machine in ("arm64", "aarch64"):
        return "linux-arm64"
    raise ValueError("Run on native Windows x64 or Linux ARM64")


def revision():
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT, text=True).strip()
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Use a clean checkout")
    return git("rev-parse", "HEAD")


def completed_with_render_failure(folder, report):
    """Allow a diagnostic second attempt only after a fully closed first run."""
    nodes = report.get("owned_nodes", [])
    if (report.get("run_status") != "failed" or report.get("errors") != []
            or report.get("producer_status") != 1 or report.get("full_30_minute_reference") is not True
            or report.get("background", {}).get("status") != "passed"
            or report.get("restore", {}).get("status") != "passed"
            or report["restore"].get("joined") is not True or len(nodes) != 1
            or nodes[0].get("joined") is not True or nodes[0].get("graceful") is not True
            or nodes[0].get("exit_code") != 0):
        return False
    producer = json.loads((folder / "reference/producer/report.json").read_bytes())
    checks = producer.get("checks", {})
    return (producer.get("errors") == [] and producer.get("observer_completed") is True
            and producer.get("production", {}).get("production_elapsed_seconds", 0) >= 1800
            and checks.get("render_latency", {}).get("status") == "failed"
            and all(checks.get(k, {}).get("status") == "passed"
                    for k in ("complete_delivery", "archive_integrity", "offered_accounting")))


def run(args):
    stand = host()
    repeat = getattr(args, "repeat_on_render_failure", False)
    if repeat and args.mode != "pair":
        raise ValueError("Repeat requires a full pair")
    failed = False
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,38}", args.series):
        raise ValueError("Invalid series id")
    root = args.output.resolve()
    if any((p / ".git").exists() for p in (root, *root.parents)):
        raise ValueError("Keep all evidence outside a worktree")
    binary = args.candidate.resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("Expected the native benchmark_background executable")
    sha = revision()
    if sha != args.revision or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Source revision mismatch")
    subprocess.run([sys.executable, "-B", "tools/build_modern_web.py", "--check"], cwd=ROOT, check=True)
    web = web_digest()
    candidate = digest(binary)
    chromium = os.environ.get("ORI_BROWSER_EXECUTABLE")
    browser_hash = digest(Path(chromium)) if chromium else None
    env = dict(os.environ, ORI_PLAYWRIGHT_MODULE=str(
        (ROOT / "clients/web/node_modules/playwright/index.mjs").resolve(strict=True)))
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    full = args.mode == "pair"
    for attempt in range(1, 3 if full else 2):
        if sha != revision() or web != web_digest() or candidate != digest(binary):
            raise ValueError("Source or build changed")
        if chromium and browser_hash != digest(Path(chromium)):
            raise ValueError("Browser changed")
        folder = root / str(attempt)
        folder.mkdir(mode=0o700)
        run_id = f"{args.series}-{stand}-{attempt}"
        receipt = dict(source_revision=sha, stand_id=stand, start_utc=utc(),
                       host_sha256=hashlib.sha256(socket.gethostname().encode()).hexdigest(),
                       run_id=run_id, series_id=args.series, attempt=attempt, architecture=platform.machine().lower(),
                       os=platform.platform(), python=platform.python_version(), history_profile="paged-history",
                       full_requested=full, hardware_tested=False, web_sha256=web, candidate_sha256=candidate,
                       browser_sha256=browser_hash, free_bytes=shutil.disk_usage(folder).free,
                       diagnostic_only="startup" if args.mode == "startup" else None,
                       smoke_seconds={"startup": 150, "smoke": 60, "pair": None}[args.mode])
        cmd = [sys.executable, "-B", "-m", "benchmarks.ori_bench.concurrent",
               "--candidate", str(binary), "--output-dir", str(folder / "reference"),
               "--history-profile", "paged-history", "--run-id", run_id]
        if args.mode == "startup":
            cmd += ["--diagnostic-only", "startup"]
        elif args.mode == "smoke":
            cmd += ["--smoke-seconds", "60"]
        print(run_id, "started", receipt["start_utc"], flush=True)
        with (folder / "start.json").open("x", encoding="utf8") as out:
            json.dump(receipt, out, sort_keys=True)
        code = subprocess.run(cmd, cwd=ROOT, env=env, check=False).returncode
        # A successful child alone cannot certify the executable or browser.
        # Retain a failed receipt even when parsing or the final checks raise.
        receipt.update(finish_utc=utc(), child_exit_code=code, exit_code=code or 1)
        try:
            report_path = folder / "reference/report.json"
            if not report_path.is_file():
                return 1
            report = json.loads(report_path.read_bytes())
            phase = report.get("phase_latency", {})
            print(run_id, report.get("run_status"), phase.get("phases", {}).get("all", {}), flush=True)
            expected = "diagnostic_passed" if args.mode == "startup" else "passed"
            if report.get("candidate_sha256") != candidate or phase.get("status") != "measured":
                return 1
            retry = (repeat and attempt == 1 and code == 1
                     and completed_with_render_failure(folder, report))
            if not retry and (code or report.get("run_status") != expected or (full and (
                    report.get("actual_30_minute_run_observed") is not True
                    or report.get("restore", {}).get("status") != "passed"))):
                return 1
            if sha != revision() or web != web_digest() or candidate != digest(binary):
                raise ValueError("Source or build changed during run")
            if chromium and browser_hash != digest(Path(chromium)):
                raise ValueError("Browser changed during run")
            if retry:
                failed = True  # One failed run always fails the entire pair.
            else:
                receipt["exit_code"] = 0
        finally:
            with (folder / "reference-build.json").open("x", encoding="utf8") as out:
                json.dump(receipt, out, sort_keys=True)
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--repeat-on-render-failure", action="store_true",
                        help="Finish a second diagnostic run after a render-only failure. The pair still fails.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--mode", required=True, choices=("startup", "smoke", "pair"))
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
