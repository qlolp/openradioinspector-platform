"""Exercise the Git comparison and the PR verdict with Actions job conclusions."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / "tools" / "ci" / "pr_checks.py"


def check(*args, cwd=ROOT):
    return subprocess.run(
        [sys.executable, str(CHECKS), *args], cwd=cwd, text=True, capture_output=True
    )


class ChangeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.repo = Path(self.directory.name)
        self.git("init", "-q")
        self.git("config", "user.name", "CI test")
        self.git("config", "user.email", "ci@example.invalid")
        self.blob = self.git("hash-object", "-w", "--stdin", data="content")

    def git(self, *args, data=""):
        return subprocess.run(
            ["git", *args], cwd=self.repo, input=data, text=True, capture_output=True, check=True
        ).stdout.strip()

    def commit(self, paths, parent=None):
        self.git("read-tree", "--empty")
        entries = "".join(f"100644 {self.blob}\t{path}\0" for path in paths)
        self.git("update-index", "-z", "--index-info", data=entries)
        tree = self.git("write-tree")
        return self.git("commit-tree", tree, *(["-p", parent] if parent else []), "-m", "fixture")

    def selections(self, base, head):
        result = check("paths", base, head, cwd=self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("=") for line in result.stdout.splitlines())

    def test_docs_only_pr_uses_the_merge_base_even_after_main_changes_clients(self):
        common = self.commit(["README.md"])
        base = self.commit(["README.md", "clients/web/main.ts"], common)
        head = self.commit(["README.md", "docs/release/status.md"], common)
        self.assertEqual(self.selections(base, head), {"clients": "false", "reference": "false"})

    def test_a_relevant_file_after_three_thousand_docs_is_still_selected(self):
        base = self.commit([])
        head = self.commit(
            [f"docs/{index:04}.md" for index in range(3001)] + ["radioinspector/worker.py"], base
        )
        self.assertEqual(self.selections(base, head), {"clients": "true", "reference": "false"})

    def test_renames_and_deletions_include_the_old_scope(self):
        base = self.commit(["benchmarks/old.py"])
        head = self.commit(["docs/new.py"], base)
        self.assertEqual(self.selections(base, head), {"clients": "false", "reference": "true"})

    def test_the_selector_itself_exercises_both_scopes(self):
        base = self.commit([])
        head = self.commit(["tools/ci/pr_checks.py"], base)
        self.assertEqual(self.selections(base, head), {"clients": "true", "reference": "true"})

    def test_build_inputs_select_their_consumers(self):
        base = self.commit([])
        cases = {
            ("true", "true"): (
                ".gitattributes", "Cargo.toml", "Cargo.lock", ".cargo/config.toml", "rust-toolchain.toml",
                "tools/build_modern_web.py", "crates/ori-core/src/lib.rs",
                "clients/web/package-lock.json", "contracts/generated/runtime-openapi-v1.json",
                "radioinspector/web/static/app.js", "radioinspector/compact_sweep_history.sql",
                "radioinspector/history_catalog.sql",
                "radioinspector/monitoring/storage_window.sql",
                "radioinspector/monitoring/observation_storage_window.sql",
            ),
            ("true", "false"): (
                ".gitignore", "pyproject.toml", "rustfmt.toml", "LICENSE", "deploy/windows/operator-window-fixture.json",
                "tests/fixtures/field-strength-rms-v2.json", "docs/operator-guide/guide.md",
            ),
            ("false", "true"): (
                "tests/release_process_ownership.py", "tests/run_release_checks.py",
                "tests/loopback_dns.py", "tools/modernization/api_parity.py",
            ),
            ("false", "false"): (
                "docs/release/status.md", "clients/web/SECURITY.md",
                "crates/ori-archive/tests/fixtures/README.md", "tests/test_windows_monitoring.py",
            ),
        }
        for (clients, reference), filenames in cases.items():
            for filename in filenames:
                with self.subTest(filename=filename):
                    head = self.commit([filename], base)
                    self.assertEqual(self.selections(base, head), {"clients": clients, "reference": reference})

    def test_unknown_revision_and_incomplete_history_cannot_certify_a_skip(self):
        base = self.commit([])
        head = self.commit(["docs/guide.md"], base)
        self.git("update-ref", "refs/heads/main", head)
        shallow = self.repo / "shallow-copy"
        self.git("clone", "-q", "--depth=1", "--branch", "main", self.repo.as_uri(), str(shallow))
        for cwd, older, newer in ((self.repo, "0" * 40, head), (shallow, head, head)):
            with self.subTest(repository=cwd):
                result = check("paths", older, newer, cwd=cwd)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")


class PushPathTests(unittest.TestCase):
    def test_push_and_pr_filters_cover_the_same_build_inputs(self):
        from tools.ci.pr_checks import OPERATOR_GUIDE, PATHS

        for suite, workflow in (("clients", "modern-clients"), ("reference", "windows-load")):
            with self.subTest(suite=suite):
                source = (ROOT / ".github/workflows" / (workflow + ".yml")).read_text(encoding="utf-8")
                # The push paths are a JSON array inside YAML, so this check needs only the standard library.
                push = source.split("  push:\n", 1)[1].split("  workflow_call:", 1)[0]
                self.assertEqual(push.splitlines()[0].strip(), "branches: [main, 'release/0.4.0']")
                patterns, _ = json.JSONDecoder().raw_decode(push.split("    paths:", 1)[1].lstrip())
                expected = [path for path in PATHS[suite] if path != OPERATOR_GUIDE] + ["!**/*.md"]
                if OPERATOR_GUIDE in PATHS[suite]:
                    expected.append(OPERATOR_GUIDE)
                self.assertEqual(patterns, expected)


class RequiredWorkflowTests(unittest.TestCase):
    def test_each_subscribed_pr_event_requests_both_protected_verdicts(self):
        workflow = (ROOT / ".github/workflows/pr-checks.yml").read_text()
        caller = workflow.split("\n  pr:\n", 1)[1]
        self.assertIn("uses: ./.github/workflows/conditional-checks.yml", caller)
        self.assertNotIn("\n    if:", caller, "A skipped caller leaves both required contexts expected")


class RequiredVerdictTests(unittest.TestCase):
    suites = {
        "clients": ("web", "native-bridge", "windows-installer"),
        "reference": ("windows-x64", "linux-arm64"),
    }

    def verdict(self, suite, comparison, selected, outcome, evidence):
        return check("verify", suite, comparison, selected, outcome, json.dumps(evidence))

    def test_only_a_successful_comparison_can_exempt_a_suite(self):
        for suite in self.suites:
            allowed = self.verdict(suite, "success", "false", "skipped", {})
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            for comparison, selected, outcome in (
                ("failure", "false", "skipped"),
                ("skipped", "false", "skipped"),
                ("cancelled", "false", "skipped"),
                ("success", "", "skipped"),
                ("success", "false", "failure"),
            ):
                with self.subTest(suite=suite, comparison=comparison, selected=selected, outcome=outcome):
                    self.assertNotEqual(self.verdict(suite, comparison, selected, outcome, {}).returncode, 0)

    def test_selected_suites_require_success_from_every_named_job(self):
        for suite, jobs in self.suites.items():
            successful = dict.fromkeys(jobs, "success")
            allowed = self.verdict(suite, "success", "true", "success", successful)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            for job in jobs:
                for conclusion in ("failure", "skipped", "cancelled", None):
                    evidence = successful.copy()
                    if conclusion is None:
                        del evidence[job]
                    else:
                        evidence[job] = conclusion
                    with self.subTest(suite=suite, job=job, conclusion=conclusion):
                        self.assertNotEqual(self.verdict(suite, "success", "true", "success", evidence).returncode, 0)
            for conclusion in ("skipped", "failure", "cancelled"):
                with self.subTest(suite=suite, conclusion=conclusion):
                    self.assertNotEqual(self.verdict(suite, "success", "true", conclusion, successful).returncode, 0)


class SameRevisionEvidenceTests(unittest.TestCase):
    base = 'a' * 40
    head = 'b' * 40
    repo = 'qlolp/openradioinspector-app'

    def run_metadata(self, run_id=17):
        return {'id': run_id, 'display_title': f'PR 2 / {self.base} / {self.head} / smoke',
                'head_sha': self.head, 'repository': {'full_name': self.repo}, 'event': 'pull_request',
                'path': '.github/workflows/pr-checks.yml', 'run_attempt': 2, 'run_started_at': '2026-11-24T10:00:00Z',
                'pull_requests': [{'number': 2, 'base': {'sha': self.base}, 'head': {'sha': self.head}}],
                'status': 'completed', 'conclusion': 'success'}

    def jobs(self):
        return [dict(name=name, status='completed', conclusion='success') for name in (
            'PR / Modern clients', 'PR / Native reference load', 'PR / Test modern clients / web',
            'PR / Test modern clients / native-bridge', 'PR / Test modern clients / windows-installer',
            'PR / Test native reference load / reference (windows-latest, windows-x64)',
            'PR / Test native reference load / reference (ubuntu-24.04-arm, linux-arm64)')]

    def artifacts(self, run_id=17):
        from tools.ci.pr_checks import CLIENT_ARTIFACTS, NATIVE_RUNNERS

        names = CLIENT_ARTIFACTS | {f'{platform}-reference-{run_id}-2' for platform in NATIVE_RUNNERS}
        return [{'name': name, 'expired': False, 'size_in_bytes': 80, 'digest': 'sha256:' + 'c' * 64,
                 'created_at': '2026-11-24T11:00:00Z', 'workflow_run': {'head_sha': self.head, 'id': run_id}}
                for name in names]

    def prior(self, runs, jobs, total=None, artifacts=None, linked_jobs=None):
        from tools.ci.pr_checks import prior_evidence

        def read(path):
            if '/workflows/pr-checks.yml/runs?' in path:
                self.assertIn('head_sha=' + self.head, path)
                return {'workflow_runs': runs}
            if path.endswith('/actions/runs/17'):
                return self.run_metadata(17)
            if '/artifacts?' in path:
                records = self.artifacts() if artifacts is None else artifacts
                return {'total_count': len(records), 'artifacts': records}
            self.assertIn('/attempts/2/jobs?', path)
            if linked_jobs is not None and '/runs/19/' in path:
                return {'total_count': len(linked_jobs), 'jobs': linked_jobs}
            return {'total_count': len(jobs) if total is None else total, 'jobs': jobs}

        return prior_evidence(self.repo, 23, 2, self.base, self.head, 'smoke', {'clients', 'reference'}, read)

    def test_original_success_binds_all_inputs_and_original_attempt(self):
        self.assertEqual(self.prior([self.run_metadata()], self.jobs()), '17/attempts/2')
        for field, value in [('id', 23), ('display_title', 'edited'), ('head_sha', self.base),
                             ('repository', {'full_name': 'another/repo'}), ('event', 'push'),
                             ('path', '.github/workflows/modern-core.yml'), ('pull_requests', []),
                             ('status', 'in_progress'), ('conclusion', 'failure')]:
            with self.subTest(field=field):
                self.assertEqual(self.prior([dict(self.run_metadata(), **{field: value})], self.jobs()), '')
        for key, value in [('number', 3), ('base', {'sha': self.head}), ('head', {'sha': self.base})]:
            with self.subTest(pr=key):
                run = self.run_metadata()
                run['pull_requests'][0][key] = value
                self.assertEqual(self.prior([run], self.jobs()), '')
        run = self.run_metadata()
        run['display_title'] = run['display_title'].replace('smoke', 'full')
        self.assertEqual(self.prior([run], self.jobs()), '')

    def test_skipped_nested_jobs_partial_inventory_and_later_failure_cannot_reuse_success(self):
        for index in range(len(self.jobs())):
            jobs = self.jobs()
            jobs[index]['conclusion'] = 'skipped'
            with self.subTest(index=index):
                self.assertEqual(self.prior([self.run_metadata()], jobs), '')
        self.assertEqual(self.prior([self.run_metadata()], self.jobs(), total=1000), '')
        runs = [self.run_metadata(16), dict(self.run_metadata(17), conclusion='failure')]
        self.assertEqual(self.prior(runs, self.jobs()), '')

    def test_expired_missing_wrong_revision_or_undigested_artifact_forces_a_fresh_run(self):
        for change in ({'expired': True}, {'digest': 'sha256:bad'}, {'created_at': '2025-01-01T00:00:00Z'},
                       {'workflow_run': {'head_sha': self.base, 'id': 17}}, {'size_in_bytes': 0}):
            artifacts = self.artifacts()
            artifacts[-1].update(change)
            with self.subTest(change=change):
                self.assertEqual(self.prior([self.run_metadata()], self.jobs(), artifacts=artifacts), '')
        self.assertEqual(self.prior([self.run_metadata()], self.jobs(), artifacts=self.artifacts()[:-1]), '')

    def test_later_metadata_run_points_to_the_original_attempt_and_artifacts(self):
        verdicts = self.jobs()[:2]
        for job in verdicts:
            job['steps'] = [{'name': 'Verify original run 17/attempts/2', 'conclusion': 'success'}]
        self.assertEqual(self.prior([self.run_metadata(19)], self.jobs(), linked_jobs=verdicts), '17/attempts/2')
        verdicts[0]['steps'][0]['name'] = 'Verify original run 17/attempts/1'
        self.assertEqual(self.prior([self.run_metadata(19)], self.jobs(), linked_jobs=verdicts), '')

    def test_original_run_link_only_satisfies_successful_comparison_and_skipped_duplicate(self):
        from unittest.mock import patch
        from tools.ci.pr_checks import verify

        with patch.dict('os.environ', GITHUB_REPOSITORY=self.repo):
            with patch('builtins.print') as printed:
                verify('reference', 'success', 'true', 'skipped', '{}', '17/attempts/2')
                self.assertIn('/actions/runs/17/attempts/2', printed.call_args.args[0])
            for comparison, result, prior in [('failure', 'skipped', '17/attempts/2'),
                                               ('success', 'failure', '17/attempts/2'),
                                               ('success', 'skipped', '17'), ('success', 'cancelled', '17/attempts/2')]:
                with self.subTest(comparison=comparison, result=result, prior=prior), self.assertRaises(ValueError):
                    verify('reference', comparison, 'true', result, '{}', prior)
