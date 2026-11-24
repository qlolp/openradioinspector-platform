"""Report Actions job occupancy for a commit and repository-level metered usage for a UTC month."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import re
import subprocess
import sys

from .portable_synthetic import PROFILE


class ApiError(RuntimeError):
    pass


def github(endpoint, *, paginate=False):
    command = ["gh", "api", "--method", "GET"]
    if paginate:
        command.extend(["--paginate", "--jq", "tojson"])
    result = subprocess.run([*command, endpoint], capture_output=True, text=True)
    if result.returncode:
        status = re.search(r"HTTP (\d{3})", result.stderr)
        raise ApiError(status.group() if status else "GitHub CLI request failed")
    if paginate:
        return [json.loads(line) for line in result.stdout.splitlines()]
    return json.loads(result.stdout, parse_float=Decimal)


def inventory(endpoint, field):
    pages = github(endpoint, paginate=True)
    items = [item for page in pages for item in page[field]]
    if (not pages or len(items) != pages[0]["total_count"]
            or len({item["id"] for item in items}) != len(items)):
        raise ValueError(f"incomplete GitHub {field} inventory")
    return items


def job_state(job):
    if job["status"] != "completed":
        return "pending", None
    if job["conclusion"] == "skipped":
        return "skipped", None
    if not job.get("runner_id") and not job.get("runner_name") and not job.get("steps"):
        return ("pre_start_failure" if job["conclusion"] == "failure" else "unassigned"), None
    if not all((job.get("started_at"), job.get("completed_at"))):
        return "timing_unavailable", None
    start, end = (datetime.fromisoformat(job[key].replace("Z", "+00:00"))
                  for key in ("started_at", "completed_at"))
    duration = int((end - start).total_seconds())
    if duration < 0:
        raise ValueError("invalid provider job times")
    return "executed", duration


def billing_usage(rows, repo):
    amounts = defaultdict(lambda: [Decimal(0), Decimal(0)])
    unattributed = False
    for row in rows:
        if row["product"].lower() != "actions":
            continue
        name = row.get("repositoryName")
        if not name:
            unattributed = True
        if name not in (repo, repo.split("/", 1)[1]):
            continue
        entry = amounts[(row["sku"], row["unitType"])]
        entry[0] += Decimal(str(row["quantity"]))
        entry[1] += Decimal(str(row["netAmount"]))
    return {"status": "unattributed_rows" if unattributed else "reported",
            "net_usd": None if unattributed else str(sum((value[1] for value in amounts.values()), Decimal(0))),
            "repository_items": [{"sku": sku, "unit": unit, "quantity": str(quantity), "net_usd": str(net)}
                                 for (sku, unit), (quantity, net) in sorted(amounts.items())]}


def report(repo, sha, month):
    root = f"repos/{repo}"
    runs = inventory(f"{root}/actions/runs?head_sha={sha}&per_page=100", "workflow_runs")
    totals = defaultdict(Counter)
    attempts = []
    for run in runs:
        if run["head_sha"] != sha or run["repository"]["full_name"] != repo:
            raise ValueError("GitHub returned a run from another source")
        for attempt in range(1, run["run_attempt"] + 1):
            prefix = f"{root}/actions/runs/{run['id']}/attempts/{attempt}"
            jobs = inventory(f"{prefix}/jobs?per_page=100", "jobs")
            states = Counter()
            row = {"run": run["id"], "attempt": attempt, "url": run["html_url"], "event": run["event"],
                   "branch": run["head_branch"], "workflow": run["path"], "states": states}
            for job in jobs:
                eligible = job["name"] == PROFILE and run["path"] == ".github/workflows/windows-core.yml"
                group = totals["azure_pilot_eligible" if eligible else "retained_on_github"]
                state, duration = job_state(job)
                states[state] += 1
                group[state] += 1
                if duration is not None:
                    group["executed_wall_seconds"] += duration
                if eligible:
                    row["eligible_job"] = {"url": job["html_url"], "state": state,
                                           "conclusion": job["conclusion"], "wall_seconds": duration}
                # Sample one failed check per workflow attempt. Unassigned jobs alone do not establish a billing cause.
                if state == "pre_start_failure" and "sample_pre_start_check" not in row:
                    sample = {"url": job["html_url"], "billing_annotation": None}
                    row["sample_pre_start_check"] = sample
                    try:
                        pages = github(f"{root}/check-runs/{job['id']}/annotations?per_page=100", paginate=True)
                        sample["billing_annotation"] = any(
                            any(term in note["message"].lower() for term in ("spending limit", "account payments"))
                            for page in pages for note in page
                        )
                    except ApiError as error:
                        sample["read_error"] = str(error)
            attempts.append(row)
    owner = repo.split("/", 1)[0]
    owner_kind = github(root)["owner"]["type"]
    usage_root = {"User": "users", "Organization": "organizations"}[owner_kind]
    try:
        output = github(f"{usage_root}/{owner}/settings/billing/usage?year={month.year}&month={month.month}")
        billing = billing_usage(output["usageItems"], repo)
    except ApiError as error:
        billing = {"status": "unavailable", "reason": str(error), "net_usd": None}
    return {"repository": repo, "revision": sha, "utc_billing_month": month.strftime("%Y-%m"),
            "observed_at": datetime.now(timezone.utc).isoformat(), "jobs_by_pilot_scope": totals,
            "workflow_attempts": attempts, "repository_month_billing": billing}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="qlolp/openradioinspector-app")
    parser.add_argument("--sha", required=True)
    parser.add_argument("--month", default=datetime.now(timezone.utc).strftime("%Y-%m"))
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo) or not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        parser.error("expected an owner/repository and full lowercase commit SHA")
    month = date.fromisoformat(args.month + "-01")
    print(json.dumps(report(args.repo, args.sha, month), indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, ApiError) as error:
        sys.exit(str(error))
