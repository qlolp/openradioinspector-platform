"""Audit or initialize the GitHub controls for OpenRadioInspector public distribution."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

REPOSITORY = "qlolp/openradioinspector-platform"
STOREFRONT = "qlolp/openradioinspector-releases"
STOREFRONT_BRANCH_RULE = "OpenRadioInspector storefront main"
BRANCHES = ("main", "release/0.4.0")
BRANCH_RULE = "OpenRadioInspector protected branches"
BRANCH_POLICY = Path(__file__).resolve().parents[2] / "docs/release/main-protection.json"

# True means this job must pass review by the designated bench operator.
ENVIRONMENTS = {
    "release-build-macos": True,
    "release-build-windows": True,
    "release-build-pi": False,
    "release-build-linux-amd64": False,
    "release-acceptance": True,
    "release-publication": True,
    "android-field-signing": True,
    "android-field-review": True,
    "android-field-publication": True,
}
CUSTOM_BRANCHES = {"protected_branches": False, "custom_branch_policies": True}
RELEASE_TAG_RULE = "OpenRadioInspector distribution tags"
RELEASE_TAG_REFS = [
    "refs/tags/v0.4.0", "refs/tags/v0.4.0-macos.rc.*", "refs/tags/v0.4.0-windows.rc.*",
    "refs/tags/v0.4.0-pi.rc.*", "refs/tags/linux-amd64-v0.4.0",
    "refs/tags/linux-amd64-v0.4.0-rc.*", "refs/tags/android-field-v0.1.0",
]


def pages(api, path, key=None):
    rows = []
    separator = "&" if "?" in path else "?"
    page = 1
    while True:
        response = api("GET", f"{path}{separator}per_page=100&page={page}")
        chunk = response[key] if key else response
        rows.extend(chunk)
        if len(chunk) < 100:
            return rows
        page += 1


def ruleset(name, target, refs, rules):
    return {
        "name": name, "target": target, "enforcement": "active", "bypass_actors": [],
        "conditions": {"ref_name": {"include": refs, "exclude": []}}, "rules": rules,
    }


def branch_ruleset():
    policy = json.loads(BRANCH_POLICY.read_text(encoding="utf-8"))
    checks = policy["required_status_checks"]
    reviews = policy["required_pull_request_reviews"]
    return ruleset(BRANCH_RULE, "branch", ["refs/heads/" + branch for branch in BRANCHES], [
        {"type": "deletion"}, {"type": "non_fast_forward"},
        {"type": "pull_request", "parameters": {
            "dismiss_stale_reviews_on_push": reviews["dismiss_stale_reviews"],
            "require_code_owner_review": reviews["require_code_owner_reviews"],
            "require_last_push_approval": False,
            "required_approving_review_count": reviews["required_approving_review_count"],
            "required_review_thread_resolution": policy["required_conversation_resolution"],
        }},
        {"type": "required_status_checks", "parameters": {
            "strict_required_status_checks_policy": checks["strict"],
            "required_status_checks": [{"context": row["context"], "integration_id": row["app_id"]}
                                       for row in checks["checks"]],
        }},
    ])


def tag_ruleset():
    return ruleset(RELEASE_TAG_RULE, "tag", RELEASE_TAG_REFS, [{"type": "update"}, {"type": "deletion"}])


def storefront_branch_ruleset():
    return ruleset(STOREFRONT_BRANCH_RULE, "branch", ["refs/heads/main"], [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "pull_request", "parameters": {
            "dismiss_stale_reviews_on_push": True,
            "require_code_owner_review": False,
            "require_last_push_approval": False,
            "required_approving_review_count": 1,
            "required_review_thread_resolution": True,
        }},
    ])


def configure_storefront(api, *, apply=False):
    if api("GET", "branches/main").get("name") != "main":
        return ["expected existing storefront branch main"]
    issues = check_ruleset(api, storefront_branch_ruleset(), apply=apply)
    if issues:
        return issues
    if api("GET", "branches/main").get("protected") is not True:
        issues.append("expected protected branch main")
        return issues
    issues.extend(check_ruleset(api, tag_ruleset(), apply=apply))
    if api("GET", "immutable-releases").get("enabled") is not True:
        if apply:
            api("PUT", "immutable-releases")
        if not apply or api("GET", "immutable-releases").get("enabled") is not True:
            issues.append("immutable releases disabled")
    return issues


def rule_matches(actual, wanted):
    if actual.get("type") != wanted["type"]:
        return False
    params = actual.get("parameters", {})
    for key, value in wanted.get("parameters", {}).items():
        if key == "required_status_checks":
            current = {(row.get("context"), row.get("integration_id")) for row in params.get(key, [])}
            if any((row["context"], row["integration_id"]) not in current for row in value):
                return False
        elif key == "required_approving_review_count":
            if type(params.get(key)) is not int or params[key] < value:
                return False
        elif key not in params or (value is True and params[key] is not True):
            return False
    return True


def check_ruleset(api, wanted, *, apply=False, administrative=True):
    # Always add a separate repository ruleset. Never replace a classic, inherited
    # or independently managed restriction with a PUT.
    matches = [row for row in pages(api, "rulesets?includes_parents=false") if row["name"] == wanted["name"]]
    if not matches and apply:
        matches = [api("POST", "rulesets", wanted)]
    name = wanted["name"]
    if len(matches) != 1:
        return [f"{name}: expected one repository ruleset"]
    rule = api("GET", f"rulesets/{matches[0]['id']}")
    conditions = rule.get("conditions", {})
    refs = conditions.get("ref_name", {})
    if (rule.get("target") != wanted["target"] or rule.get("enforcement") != "active"
            or set(conditions) != {"ref_name"} or refs.get("exclude") != []
            or set(refs.get("include", [])) != set(wanted["conditions"]["ref_name"]["include"])):
        return [f"{name}: wrong target, enforcement or ref conditions"]
    # GitHub omits bypass_actors for identities without ruleset write access.
    # The owner audits the full actor list. A least-privilege job can inspect
    # its own bypass status. Any visible bypass actor is always a failure.
    if "bypass_actors" in rule:
        if rule["bypass_actors"] != []:
            return [f"{name}: bypass actors are configured"]
    elif administrative or rule.get("current_user_can_bypass") != "never":
        return [f"{name}: unable to verify bypass protection"]
    rules = rule.get("rules", [])
    if wanted["target"] == "tag" and {row.get("type") for row in rules} != {"update", "deletion"}:
        return [f"{name}: expected update and deletion protection with tag creation permitted"]
    return [f"{name}: missing or weaker {expected['type']} rule" for expected in wanted["rules"]
            if not any(rule_matches(row, expected) for row in rules)]


def allowed_branches(name):
    return ("main",) if name.startswith("android-field-") else BRANCHES


def reviewer(env):
    reviewers = [item for rule in env.get("protection_rules", []) if rule["type"] == "required_reviewers"
                 for item in rule["reviewers"]]
    if len(reviewers) == 1 and reviewers[0].get("type") == "User":
        user_id = reviewers[0]["reviewer"].get("id")
        if type(user_id) is int and user_id > 0:
            return user_id
    return None


def environment_issues(api, name, env, reviewer_id, *, apply=False):
    if env.get("deployment_branch_policy") != CUSTOM_BRANCHES:
        return [f"{name}: expected a custom deployment branch allowlist"]
    if ENVIRONMENTS[name] and reviewer(env) != reviewer_id:
        return [f"{name}: expected the designated release reviewer"]
    path = f"environments/{name}/deployment-branch-policies"
    wanted = {("branch", branch) for branch in allowed_branches(name)}
    current = {(b.get("type"), b["name"]) for b in pages(api, path, "branch_policies")}
    if apply and current < wanted:
        for kind, branch in sorted(wanted - current):
            api("POST", path, {"type": kind, "name": branch})
        current = {(b.get("type"), b["name"]) for b in pages(api, path, "branch_policies")}
    if current != wanted:
        return [f"{name}: expected only branches {', '.join(allowed_branches(name))} and no tags"]
    return []


def configure(api, reviewer_id, *, apply=False):
    # The administrator seeds both branches from the clean initial commit before
    # enabling the rules. A missing branch or wrong repository fails before writes.
    for branch in BRANCHES:
        if api("GET", "branches/" + quote(branch, safe="")).get("name") != branch:
            return [f"expected existing source branch {branch}"]
    issues = check_ruleset(api, branch_ruleset(), apply=apply)
    if issues:
        return issues
    for branch in BRANCHES:
        if api("GET", "branches/" + quote(branch, safe="")).get("protected") is not True:
            issues.append(f"expected protected branch {branch}")
    if issues:
        return issues
    issues.extend(check_ruleset(api, tag_ruleset(), apply=apply))
    if api("GET", "immutable-releases").get("enabled") is not True:
        if apply:
            api("PUT", "immutable-releases")
        if not apply or api("GET", "immutable-releases").get("enabled") is not True:
            issues.append("immutable releases disabled")
    if issues:
        return issues
    existing = {row["name"] for row in pages(api, "environments", "environments")}
    for name, human_review in ENVIRONMENTS.items():
        path = f"environments/{name}"
        if name not in existing:
            if not apply:
                issues.append(f"{name}: environment missing")
                continue
            api("PUT", path, {"deployment_branch_policy": CUSTOM_BRANCHES,
                              "reviewers": [{"type": "User", "id": reviewer_id}] if human_review else []})
        issues.extend(environment_issues(api, name, api("GET", path), reviewer_id, apply=apply))
    return issues


def github(method, endpoint, body=None):
    args = ["gh", "api", "--hostname", "github.com", "--method", method, endpoint]
    if body is not None:
        args.extend(["--input", "-"])
    result = subprocess.run(args, input=json.dumps(body) if body is not None else None,
                            capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{method} {endpoint}: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}



def verify_storefront():
    repo = github("GET", f"repos/{STOREFRONT}")
    if (repo.get("full_name") != STOREFRONT or repo.get("visibility") != "public"
            or repo.get("fork") is not False or repo.get("archived") is not False
            or repo.get("default_branch") != "main"):
        raise ValueError("expected the standalone public storefront")
    base = f"repos/{STOREFRONT}"
    rules = github("GET", base + "/rules/branches/main?per_page=100")
    if any(rule.get("type") == "pull_request" and
           rule.get("parameters", {}).get("required_approving_review_count", 0) >= 1 for rule in rules):
        return
    classic = github("GET", base + "/branches/main/protection/required_pull_request_reviews")
    if classic.get("required_approving_review_count", 0) < 1:
        raise ValueError("at least one approving review is required on public main")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", choices=[REPOSITORY, STOREFRONT], required=True, help="Distribution or public storefront repository")
    parser.add_argument("--reviewer", required=False, help="GitHub login of the designated bench operator (required for private source repo)")
    parser.add_argument("--apply", action="store_true", help="Initialize branch protections, tags, immutability and deployment allowlists")
    args = parser.parse_args()
    if args.repo == REPOSITORY and not args.reviewer:
        parser.error("--reviewer is required for " + REPOSITORY)
    if args.reviewer is not None and not re.fullmatch(r"[\w-]+", args.reviewer):
        parser.error("invalid GitHub reviewer")
    try:
        repository = github("GET", f"repos/{args.repo}")
        def api(method, path, body=None):
            return github(method, f"repos/{args.repo}/{path}", body)

        if args.repo == STOREFRONT:
            if (repository.get("full_name") != STOREFRONT or repository.get("visibility") != "public"
                    or repository.get("fork") is not False or repository.get("archived") is not False
                    or repository.get("default_branch") != "main"):
                raise ValueError("expected the standalone public storefront with default branch main")
            issues = configure_storefront(api, apply=args.apply)
        else:
            if repository.get("full_name") != REPOSITORY or repository.get("fork") is not False or repository.get("default_branch") != "main":
                raise ValueError("expected the standalone distribution repository with default branch main")
            user = github("GET", f"users/{quote(args.reviewer)}")
            if user.get("type") != "User" or type(user.get("id")) is not int or user["id"] <= 0:
                raise ValueError("the release reviewer must be a user")
            permission = api("GET", f"collaborators/{quote(args.reviewer)}/permission").get("permission")
            if permission not in {"read", "triage", "write", "maintain", "admin"}:
                raise ValueError("the release reviewer must have repository access")
            issues = configure(api, user["id"], apply=args.apply)
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        print(exc, file=sys.stderr)
        return 1
    if issues:
        print("\n".join(issues), file=sys.stderr)
        return 1
    if args.repo == STOREFRONT:
        print(f"{args.repo}: protected main, tag protection and immutable releases verified")
    else:
        print(f"{args.repo}: both protected branches, required CI, immutable releases, tag protection and {len(ENVIRONMENTS)} release environments verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
