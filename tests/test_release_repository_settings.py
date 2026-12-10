"""Repository-owned settings and workflow authorization for the standalone release."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

from tools.release import publish_release as publish, repository_settings as policy


def approval_endpoints(environment):
    """GitHub REST shapes for one human-approved environment in a fixture run."""
    return {
        "actions/runs/123/approvals": [{"state": "approved", "user": {"type": "User", "id": 21},
                                        "environments": [{"name": environment, "id": 7}]}],
        "environments/" + environment: {"name": environment, "id": 7, "deployment_branch_policy": policy.CUSTOM_BRANCHES,
            "protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "User", "reviewer": {"id": 21}}]}]},
        f"environments/{environment}/deployment-branch-policies?per_page=100&page=1":
            {"branch_policies": [{"type": "branch", "name": branch} for branch in policy.allowed_branches(environment)]},
    }


class FakeGitHub:
    def __init__(self):
        self.immutable = False
        self.environments = {}
        self.branches = {}
        self.source_branches = set(policy.BRANCHES)
        self.rulesets = {}
        self.writes = []

    def __call__(self, method, path, body=None):
        if method != "GET":
            self.writes.append((method, path))
        if path.startswith("branches/"):
            name = unquote(path.removeprefix("branches/"))
            if name not in self.source_branches:
                raise RuntimeError("404 branch")
            return {"name": name, "protected": any(rule["target"] == "branch" for rule in self.rulesets.values())}
        if path == "immutable-releases":
            if method == "PUT":
                self.immutable = True
            return {"enabled": self.immutable}
        if path.startswith("rulesets?includes_parents=false&"):
            return list(self.rulesets.values())
        if path == "rulesets" and method == "POST":
            rule_id = len(self.rulesets) + 1
            self.rulesets[rule_id] = dict(body, id=rule_id, current_user_can_bypass="never")
            return self.rulesets[rule_id]
        if path.startswith("rulesets/"):
            return self.rulesets[int(path.split("/")[1])]
        if path.startswith("environments?"):
            return {"environments": list(self.environments.values())}
        _, name, *suffix = path.split("/")
        if not suffix:
            if method == "PUT":
                rules = [{"type": "required_reviewers", "reviewers": [
                    {"type": "User", "reviewer": {"id": row["id"]}} for row in body["reviewers"]]}] if body["reviewers"] else []
                self.environments[name] = {"name": name, "deployment_branch_policy": body["deployment_branch_policy"], "protection_rules": rules}
                self.branches[name] = []
            return self.environments[name]
        if method == "POST":
            self.branches[name].append(body)
        return {"branch_policies": self.branches[name]}

    def rule(self, target):
        return next(rule for rule in self.rulesets.values() if rule["target"] == target)


class RepositorySettingsTests(unittest.TestCase):
    def test_initialization_then_read_only_verification(self):
        api = FakeGitHub()
        self.assertTrue(policy.configure(api, 123, apply=False))
        self.assertEqual(api.writes, [])
        self.assertEqual(policy.configure(api, 123, apply=True), [])
        api.writes.clear()
        self.assertEqual(policy.configure(api, 123), [])
        self.assertEqual(policy.configure(api, 123, apply=True), [])
        self.assertEqual(api.writes, [])
        for name, human_review in policy.ENVIRONMENTS.items():
            branches = ["main"] if name.startswith("android-field-") else ["main", "release/0.4.0"]
            self.assertCountEqual(api.branches[name], [{"type": "branch", "name": branch} for branch in branches])
            self.assertEqual(policy.reviewer(api.environments[name]), 123 if human_review else None)

    def test_existing_tag_extra_branch_or_wrong_reviewer_cannot_be_overwritten(self):
        for name, extra in (("release-publication", {"type": "tag", "name": "main"}),
                            ("android-field-signing", {"type": "branch", "name": "release/0.4.0"}),
                            ("release-acceptance", None)):
            with self.subTest(environment=name):
                api = FakeGitHub()
                policy.configure(api, 123, apply=True)
                if extra:
                    api.branches[name].append(extra)
                else:
                    api.environments[name]["protection_rules"] = []
                api.writes.clear()
                self.assertTrue(any(name in item for item in policy.configure(api, 123, apply=True)))
                self.assertEqual(api.writes, [])

    def test_partial_environment_initialization_only_adds_missing_allowed_branches(self):
        api = FakeGitHub()
        policy.configure(api, 123, apply=True)
        api.branches["release-acceptance"] = [{"type": "branch", "name": "main"}]
        api.writes.clear()
        self.assertTrue(policy.configure(api, 123))
        self.assertEqual(policy.configure(api, 123, apply=True), [])
        self.assertEqual(api.writes, [("POST", "environments/release-acceptance/deployment-branch-policies")])

    def test_both_refs_must_exist_before_enabling_any_control(self):
        api = FakeGitHub()
        api.source_branches.remove("release/0.4.0")
        with self.assertRaisesRegex(RuntimeError, "404 branch"):
            policy.configure(api, 123, apply=True)
        self.assertEqual(api.writes, [])

    def test_all_pr_contexts_must_be_current_and_produced_by_github_actions(self):
        api = FakeGitHub()
        policy.configure(api, 123, apply=True)
        rule = api.rule("branch")
        self.assertEqual(set(rule["conditions"]["ref_name"]["include"]), {"refs/heads/main", "refs/heads/release/0.4.0"})
        required = {row["type"]: row.get("parameters") for row in rule["rules"]}
        self.assertEqual(set(required), {"deletion", "non_fast_forward", "pull_request", "required_status_checks"})
        self.assertTrue(required["pull_request"]["required_review_thread_resolution"])
        checks = required["required_status_checks"]["required_status_checks"]
        self.assertEqual(len(checks), 27)
        self.assertEqual({row["integration_id"] for row in checks}, {15368})
        api.writes.clear()
        for settings, key, wrong in ((checks[0], "integration_id", None), (checks[0], "context", "other"),
                                     (required["required_status_checks"], "strict_required_status_checks_policy", False),
                                     (required["pull_request"], "dismiss_stale_reviews_on_push", False),
                                     (rule, "bypass_actors", [{"actor_id": 5}]), (rule, "enforcement", "evaluate")):
            with self.subTest(setting=key), patch.dict(settings, {key: wrong}):
                self.assertTrue(policy.configure(api, 123, apply=True))
                self.assertEqual(api.writes, [])
        required["pull_request"]["required_approving_review_count"] = 2
        checks.append({"context": "extra-stricter-check", "integration_id": 15368})
        self.assertEqual(policy.configure(api, 123, apply=True), [])
        self.assertEqual(api.writes, [])

    def test_release_tag_updates_and_deletions_are_restricted_without_blocking_creation(self):
        api = FakeGitHub()
        policy.configure(api, 123, apply=True)
        rule = api.rule("tag")
        self.assertEqual(rule["enforcement"], "active")
        self.assertEqual(rule["bypass_actors"], [])
        self.assertEqual({r["type"] for r in rule["rules"]}, {"update", "deletion"})
        self.assertCountEqual(rule["conditions"]["ref_name"]["include"], [
            "refs/tags/v0.4.0", "refs/tags/v0.4.0-macos.rc.*", "refs/tags/v0.4.0-windows.rc.*",
            "refs/tags/v0.4.0-pi.rc.*", "refs/tags/linux-amd64-v0.4.0",
            "refs/tags/linux-amd64-v0.4.0-rc.*", "refs/tags/android-field-v0.1.0",
        ])
        rule["rules"] = [{"type": "update"}]
        api.writes.clear()
        self.assertTrue(any("tag" in error for error in policy.configure(api, 123, apply=True)))
        self.assertEqual(api.writes, [])

    def test_setup_refuses_other_repositories_and_redirects_before_writes(self):
        argv = ["repository_settings", "--repo", "unrelated/repo", "--reviewer", "operator", "--apply"]
        with patch("sys.argv", argv), patch.object(policy, "github") as gh, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                policy.main()
            gh.assert_not_called()
        argv[2] = policy.REPOSITORY
        for name, fork, branch in (("redirected/repo", False, "main"), (policy.REPOSITORY, True, "main"),
                                   (policy.REPOSITORY, False, "unexpected")):
            response = {"full_name": name, "fork": fork, "default_branch": branch}
            with patch("sys.argv", argv), patch.object(policy, "github", return_value=response) as gh, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(policy.main(), 1)
                gh.assert_called_once_with("GET", "repos/" + policy.REPOSITORY)

    def test_storefront_configuration_applies_main_and_tag_rulesets_and_immutability(self):
        api = FakeGitHub()
        api.source_branches = {"main"}
        self.assertTrue(policy.configure_storefront(api, apply=False))
        self.assertEqual(api.writes, [])
        self.assertEqual(policy.configure_storefront(api, apply=True), [])
        api.writes.clear()
        self.assertEqual(policy.configure_storefront(api, apply=False), [])
        self.assertTrue(api.immutable)
        branch_rule = api.rule("branch")
        self.assertEqual(branch_rule["name"], policy.STOREFRONT_BRANCH_RULE)
        self.assertEqual(branch_rule["conditions"]["ref_name"]["include"], ["refs/heads/main"])
        tag_rule = api.rule("tag")
        self.assertCountEqual(tag_rule["conditions"]["ref_name"]["include"], policy.RELEASE_TAG_REFS)

        argv = ["repository_settings", "--repo", policy.STOREFRONT, "--apply"]
        bad_repo = {"full_name": policy.STOREFRONT, "visibility": "private", "fork": False, "archived": False, "default_branch": "main"}
        with patch("sys.argv", argv), patch.object(policy, "github", return_value=bad_repo), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(policy.main(), 1)


class ReleaseAuthorizationTests(unittest.TestCase):
    def test_immutable_publication_requires_the_planned_tag_and_active_server_policies(self):
        api = FakeGitHub()
        policy.configure(api, 123, apply=True)
        repo = publish.Repository.__new__(publish.Repository)
        repo.api = lambda path, **kwargs: api("GET", path)
        repo.immutable("v0.4.0")
        with self.assertRaisesRegex(ValueError, "outside"):
            repo.immutable("android-field-v0.2.0")
        api.immutable = False
        with self.assertRaisesRegex(ValueError, "immutable"):
            repo.immutable("v0.4.0")
        api.immutable = True
        rule = api.rule("tag")
        del rule["bypass_actors"]
        self.assertTrue(policy.configure(api, 123), "an administrative audit needs the complete bypass list")
        repo.immutable("linux-amd64-v0.4.0-rc.2")
        for kind in ("always", "exempt", None):
            with patch.dict(rule, current_user_can_bypass=kind), self.assertRaisesRegex(ValueError, "bypass"):
                repo.immutable("v0.4.0")
        rule["enforcement"] = "disabled"
        with self.assertRaisesRegex(ValueError, "enforcement"):
            repo.immutable("v0.4.0")

    def test_approval_must_match_current_configured_operator_and_environment_id(self):
        with patch.dict(os.environ, GITHUB_RUN_ID="123"):
            for operator, env_id in ((21, 7), (22, 7), (21, 8)):
                data = approval_endpoints("release-acceptance")
                review = data["actions/runs/123/approvals"][0]
                review["user"]["id"] = operator
                review["environments"][0]["id"] = env_id
                repo = Mock(api=data.__getitem__)
                if (operator, env_id) == (21, 7):
                    publish.require_environment_approval(repo, "release-acceptance")
                else:
                    with self.assertRaisesRegex(ValueError, "recorded human review"):
                        publish.require_environment_approval(repo, "release-acceptance")

    def test_root_needs_no_previous_history_and_release_only_commits_cannot_authorize(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def git(*args):
                return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()

            git("init", "-q", "-b", "main")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("commit", "--allow-empty", "-qm", "initial source")
            root = git("rev-parse", "HEAD")
            self.assertEqual(git("rev-list", "--count", "--all"), "1")
            for branch in policy.BRANCHES:
                git("update-ref", "refs/remotes/origin/" + branch, root)
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "GITHUB_SHA": root,
                   "GITHUB_REPOSITORY": policy.REPOSITORY, "GITHUB_REF_PROTECTED": "true",
                   "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/release/0.4.0"}

            def dispatch(**overrides):
                return subprocess.run([sys.executable, "-B", "-c",
                                       "from tools.release.publish_release import Repository; print(Repository().revision)"],
                                      cwd=directory, env={**env, **overrides}, text=True, capture_output=True)

            result = dispatch()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), root)
            for field, invalid in (("GITHUB_REPOSITORY", "unrelated/repo"), ("GITHUB_REF", "refs/tags/v0.4.0"),
                                   ("GITHUB_REF_PROTECTED", "false"), ("GITHUB_SHA", "f" * 40)):
                with self.subTest(field=field):
                    self.assertNotEqual(dispatch(**{field: invalid}).returncode, 0)

            git("switch", "-qc", "release/0.4.0")
            git("commit", "--allow-empty", "-qm", "release-only change")
            new_sha = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/release/0.4.0", new_sha)
            self.assertNotEqual(dispatch(GITHUB_SHA=new_sha).returncode, 0)
            git("update-ref", "refs/remotes/origin/main", new_sha)
            self.assertEqual(dispatch(GITHUB_SHA=new_sha).returncode, 0)

    def test_native_signing_requires_branch_policy_exact_deployment_allowlist_and_approval(self):
        api = FakeGitHub()
        policy.configure(api, 123, apply=True)
        controls = approval_endpoints("release-build-macos")
        def read(path):
            return controls[path] if path in controls else api("GET", path)
        repo = Mock(api=read, branch="release/0.4.0")
        with patch.dict(os.environ, GITHUB_RUN_ID="123"):
            publish.authorize_environment(repo, "release-build-macos")
            publish.authorize_environment(repo, "release-build-pi")
            with self.assertRaisesRegex(ValueError, "unauthorized"):
                publish.authorize_environment(repo, "android-field-signing")
            controls["actions/runs/123/approvals"] = []
            with self.assertRaisesRegex(ValueError, "recorded human review"):
                publish.authorize_environment(repo, "release-build-macos")
            api.branches["release-build-pi"].append({"type": "tag", "name": "main"})
            with self.assertRaisesRegex(ValueError, "no tags"):
                publish.authorize_environment(repo, "release-build-pi")
            api.rule("branch")["enforcement"] = "disabled"
            with self.assertRaisesRegex(ValueError, "enforcement"):
                publish.authorize_environment(repo, "release-build-pi")
