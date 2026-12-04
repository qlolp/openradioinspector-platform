"""Select path-dependent PR jobs from complete Git trees and verify their conclusions."""

import argparse
import json
import os
import re
import subprocess
import sys


SHARED_PATHS = (
    ".github/workflows/pr-checks.yml",
    ".github/workflows/conditional-checks.yml",
    "tools/ci/pr_checks.py",
    "tests/test_pr_required_checks.py",
)
# Both native builds compile the workspace and embed the Vite client.
NATIVE_INPUTS = (
    ".gitattributes", ".cargo/**", "Cargo.toml", "Cargo.lock", "rust-toolchain.toml",
    "clients/web/**", "contracts/**", "crates/**", "tools/build_modern_web.py",
)
OPERATOR_GUIDE = "docs/operator-guide/**"
PATHS = {
    "clients": NATIVE_INPUTS + (
        ".github/workflows/modern-clients.yml", "clients/windows/**", "radioinspector/**", "deploy/windows/**",
        ".gitignore", "pyproject.toml", "MANIFEST.in", "LICENSE", "rustfmt.toml", "tests/fixtures/field-strength-rms-v2.json",
        "tools/release/prepare_windows_node.py", "tools/release/native_notices.py",
        "tools/release/operator_manual.py", OPERATOR_GUIDE,
    ),
    "reference": NATIVE_INPUTS + (
        "radioinspector/web/static/**", "radioinspector/web/modern/**", "radioinspector/compact_sweep_history.sql",
        "radioinspector/history_catalog.sql",
        "radioinspector/monitoring/storage_window.sql",
        "radioinspector/monitoring/observation_storage_window.sql",
        ".github/workflows/windows-load.yml", "benchmarks/**", "tools/modernization/api_parity.py",
        "tests/__init__.py", "tests/loopback_dns.py", "tests/release_process_ownership.py", "tests/run_release_checks.py",
    ),
}
REQUIRED_JOBS = {
    "clients": {"web", "native-bridge", "windows-installer"},
    "reference": {"windows-x64", "linux-arm64"},
}
PR_VERDICTS = {"PR / Modern clients", "PR / Native reference load"}
NATIVE_RUNNERS = {"windows-x64": "windows-latest", "linux-arm64": "ubuntu-24.04-arm"}
CLIENT_ARTIFACTS = {"OpenRadioInspector-operator-guide-ru", "modern-web-evidence", "windows-x64-offline-rc-candidate",
                    "windows-x64-rc-diagnostics", "windows-installed-operator-window"}


def changed_suites(base, head):
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)):
        raise ValueError("Expected full base and head commit IDs from the pull_request event")
    if subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"]).strip() != b"false":
        raise ValueError("PR path selection requires complete Git history")
    ancestors = subprocess.check_output(["git", "merge-base", "--all", base, head], text=True).splitlines()
    if len(ancestors) != 1:
        raise ValueError("PR revisions must have an unambiguous merge base")

    # Git returns every changed path, including both sides of a rename, without API pagination.
    names = subprocess.check_output([
        "git", "diff", "--name-only", "-z", "--no-ext-diff", "--no-renames",
        "--ignore-submodules=none", ancestors[0], head, "--",
    ])
    if names and not names.endswith(b"\0"):
        raise ValueError("Incomplete Git path list")
    selected = dict.fromkeys(PATHS, False)
    # Match literal file names and directory prefixes. Only the installed guide includes Markdown.
    files = {
        suite: set(SHARED_PATHS) | {p for p in paths if not p.endswith("/**")}
        for suite, paths in PATHS.items()
    }
    directories = {
        suite: tuple(p.removesuffix("**") for p in paths if p.endswith("/**"))
        for suite, paths in PATHS.items()
    }
    for raw in names.split(b"\0")[:-1]:
        path = os.fsdecode(raw)
        if path.endswith(".md") and not path.startswith(OPERATOR_GUIDE.removesuffix("**")):
            continue
        for suite in PATHS:
            if path in files[suite] or path.startswith(directories[suite]):
                selected[suite] = True
    return selected


def github(path):
    return json.loads(subprocess.check_output(["gh", "api", "--method", "GET", path], text=True, timeout=20))


def prior_evidence(repo, current, number, base, head, mode, selected, read=github):
    if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or current < 1 or number < 1
            or not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)) or mode not in ("full", "smoke")):
        raise ValueError("Invalid PR evidence identity")
    title = f"PR {number} / {base} / {head} / {mode}"
    actions = f"repos/{repo}/actions"
    # Bounded lookup. Missing, expired, or unreadable prior evidence runs the two suites normally.
    inventory = read(f"{actions}/workflows/pr-checks.yml/runs?event=pull_request&head_sha={head}&per_page=100")
    expected = set(PR_VERDICTS)
    if "clients" in selected:
        expected.update(f"PR / Test modern clients / {job}" for job in REQUIRED_JOBS["clients"])
    if "reference" in selected:
        expected.update(f"PR / Test native reference load / reference ({runner}, {platform})"
                        for platform, runner in NATIVE_RUNNERS.items())
    def same_request(run):
        return (run["id"] < current and run["display_title"] == title and run["head_sha"] == head
                and run["repository"]["full_name"] == repo and run["path"] == ".github/workflows/pr-checks.yml"
                and run["event"] == "pull_request" and any(
                    pr["number"] == number and pr["base"]["sha"] == base and pr["head"]["sha"] == head
                    for pr in run["pull_requests"]))

    matching = (run for run in inventory["workflow_runs"] if same_request(run))
    run = max(matching, key=lambda item: item["id"], default=None)
    # A later failure/cancellation on this tuple takes precedence over older passes.
    # A metadata-only repeat points back to the original jobs, even after many label edits.
    for follow_link in (True, False):
        if not run or run["status"] != "completed" or run["conclusion"] != "success":
            return ""
        attempt = run["run_attempt"]
        suffix = f"{run['id']}/attempts/{attempt}"
        inventory = read(f"{actions}/runs/{suffix}/jobs?per_page=100")
        if inventory["total_count"] != len(inventory["jobs"]):
            return ""
        passed = {job["name"]: job for job in inventory["jobs"]
                  if job["status"] == "completed" and job["conclusion"] == "success"}
        if expected <= passed.keys():
            break
        if not follow_link or not PR_VERDICTS <= passed.keys():
            return ""
        links = [{step["name"].removeprefix("Verify original run ") for step in passed[verdict].get("steps", [])
                  if step["conclusion"] == "success" and step["name"].startswith("Verify original run ")}
                 for verdict in PR_VERDICTS]
        if len(links[0]) != 1 or links[0] != links[1]:
            return ""
        original = re.fullmatch(r"([1-9]\d*)/attempts/([1-9]\d*)", links[0].pop())
        if not original or int(original[1]) >= run["id"]:
            return ""
        run = read(f"{actions}/runs/{original[1]}")
        if not same_request(run) or run["id"] != int(original[1]) or run["run_attempt"] != int(original[2]):
            return ""
    expected_artifacts = set(CLIENT_ARTIFACTS) if "clients" in selected else set()
    if "reference" in selected:
        expected_artifacts.update(f"{platform}-reference-{run['id']}-{attempt}" for platform in NATIVE_RUNNERS)
    artifacts = read(f"{actions}/runs/{run['id']}/artifacts?per_page=100")
    available = {item["name"] for item in artifacts["artifacts"] if item["expired"] is False
                 and item["size_in_bytes"] > 0 and re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest") or "")
                 and item["workflow_run"]["head_sha"] == head and item["workflow_run"]["id"] == run["id"]
                 and item["created_at"] >= run["run_started_at"]}
    if artifacts["total_count"] == len(artifacts["artifacts"]) and expected_artifacts <= available:
        return suffix
    return ""


def verify(suite, comparison, selected, result, evidence, prior=""):
    if comparison != "success":
        raise ValueError(f"PR file comparison concluded {comparison!r}")
    if selected == "false" and result == "skipped":
        print(f"{suite}: no matching files in this PR")
        return
    if selected == "true" and result == "skipped" and re.fullmatch(r"[1-9]\d*/attempts/[1-9]\d*", prior):
        print(f"{suite} passed on this head, base, PR and load schedule. "
              f"[Original jobs and artifacts](https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{prior})")
        return
    if selected != "true" or result != "success":
        raise ValueError(f"{suite}: selection={selected!r}, workflow={result!r}")
    expected = dict.fromkeys(REQUIRED_JOBS[suite], "success")
    if json.loads(evidence) != expected:
        raise ValueError(f"{suite}: expected success from {sorted(expected)}, received {evidence}")
    print(f"{suite}: all required jobs passed ({', '.join(sorted(expected))})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    paths = commands.add_parser("paths")
    paths.add_argument("base")
    paths.add_argument("head")
    prior = commands.add_parser("prior")
    prior.add_argument("number", type=int)
    prior.add_argument("base")
    prior.add_argument("head")
    prior.add_argument("mode", choices=("smoke", "full"))
    for suite in REQUIRED_JOBS:
        prior.add_argument(suite, choices=("true", "false"))
    verdict = commands.add_parser("verify")
    verdict.add_argument("suite", choices=REQUIRED_JOBS)
    verdict.add_argument("comparison")
    verdict.add_argument("selected")
    verdict.add_argument("result")
    verdict.add_argument("evidence")
    verdict.add_argument("prior", nargs="?", default="")
    args = parser.parse_args()
    if args.command == "paths":
        for suite, selected in changed_suites(args.base, args.head).items():
            print(f"{suite}={str(selected).lower()}")
    elif args.command == "prior":
        selected = {suite for suite in REQUIRED_JOBS if getattr(args, suite) == "true"}
        try:
            source = prior_evidence(os.environ["GITHUB_REPOSITORY"], int(os.environ["GITHUB_RUN_ID"]),
                                    args.number, args.base, args.head, args.mode, selected)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, subprocess.SubprocessError) as error:
            print(f"Previous evidence unavailable ({type(error).__name__}). Running selected checks.", file=sys.stderr)
            source = ""
        print("prior=" + source)
    else:
        verify(args.suite, args.comparison, args.selected, args.result, args.evidence, args.prior)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
