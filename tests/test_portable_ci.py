"""Verify the Azure pilot's scope, comparable receipts and Actions accounting."""

from copy import deepcopy
from datetime import date
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.ci import portable_synthetic as pilot
from tools.ci import usage


ROOT = Path(__file__).resolve().parents[1]
SHA = 'a' * 40


class PilotEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.reports = Path(temporary.name)
        self.write('run-example/summary.json', dict(successful=True, profile='legacy', hardware_validation='not_run', swift_requested=False))
        self.write('run-example/python-results.json', dict(successful=True, tests_run=8, skipped=[['case.id', 'local reason']], unexpected_skips=[]))
        self.baseline = {'workload': {'synthetic': True, 'sweeps': 128, 'bins': 290},
                         'sources': dict(offered=128, persisted=128, verified=128), 'raw_preserved': True}
        self.write('baseline/baseline.json', self.baseline)

    def write(self, name, value):
        path = self.reports / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')

    def receipt(self, provider):
        return {'schema': 1, 'provider': provider, 'profile': pilot.PROFILE, 'platform': 'linux-x86_64',
                'python': '3.12.14', 'node': 'v26.13.0', 'run_id': 21, 'attempt': 1, 'revision': SHA,
                'passed': True, 'last_stage': 'evidence', 'checks_elapsed_seconds': 43.25,
                'checks': pilot.proof(self.reports)}

    def test_only_successful_original_suite_and_all_raw_sources_supply_a_receipt(self):
        checks = pilot.proof(self.reports)
        self.assertEqual(checks['skipped'], 1)
        self.assertNotIn('local reason', json.dumps(checks))
        self.assertNotIn('case.id', json.dumps(checks))
        self.baseline['sources']['verified'] = 127
        self.write('baseline/baseline.json', self.baseline)
        with self.assertRaises(ValueError):
            pilot.proof(self.reports)
        self.write('run-other/summary.json', {})
        with self.assertRaisesRegex(ValueError, 'one release report'):
            pilot.proof(self.reports)

    def test_live_archive_version_does_not_change_the_synthetic_workload(self):
        before = pilot.proof(self.reports)
        workload = self.baseline['workload']
        for extra in ({'archive_schema': 6}, {'archive_schema': 7}):
            self.write('baseline/baseline.json', dict(self.baseline, workload={**workload, **extra}))
            self.assertEqual(pilot.proof(self.reports), before)
        for change in ({'sweeps': 127}, {'bins': 289}, {'synthetic': 1}, {'other': 1},
                       {'archive_schema': -1}, {'archive_schema': True}, {'archive_schema': '6'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                modified = {**workload, 'archive_schema': 6, **change}
                self.write('baseline/baseline.json', dict(self.baseline, workload=modified))
                pilot.proof(self.reports)

    def test_compare_rejects_other_revisions_versions_jobs_and_check_contents(self):
        gh, az = self.receipt('github'), self.receipt('azure')
        az['run_id'], az['checks_elapsed_seconds'] = 34, 39.1
        report = pilot.compare(gh, az)
        self.assertEqual([r['run_id'] for r in report['runs']], [21, 34])
        self.assertEqual(report['azure_minus_github_checks_seconds'], -4.15)
        for key, value in [('revision', 'b' * 40), ('platform', 'linux-arm64'), ('python', '3.12.13'),
                           ('node', 'v26.12.0'), ('profile', 'release'), ('provider', 'github'),
                           ('attempt', 0), ('passed', False), ('last_stage', 'release'), ('checks_elapsed_seconds', -1)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                pilot.compare(gh, dict(az, **{key: value}))
        bad = deepcopy(az)
        bad['checks']['tests'] += 1
        with self.assertRaisesRegex(ValueError, 'checks'):
            pilot.compare(gh, bad)

    def test_failure_from_original_runner_cannot_pass_or_expose_private_output_on_azure(self):
        from argparse import Namespace
        args = Namespace(source=SHA, run_id=1, attempt=1, provider='azure', report_dir=self.reports)
        with (patch('subprocess.check_output', side_effect=[SHA, b'', 'v26.13.0']),
              patch.object(pilot.sys, 'platform', 'linux'), patch('platform.machine', return_value='x86_64'),
              patch.object(pilot.sys, 'version_info', (3, 12, 14)),
              patch('subprocess.run', side_effect=subprocess.CalledProcessError(1, 'owned')) as invoke,
              patch('builtins.print') as display, self.assertRaises(subprocess.CalledProcessError)):
            pilot.run(args)
        self.assertIn('tests.run_release_checks', invoke.call_args.args[0])
        self.assertEqual(invoke.call_args.kwargs['stdout'].name, str(self.reports / 'release.log'))
        self.assertEqual(invoke.call_args.kwargs['stderr'], subprocess.STDOUT)
        self.assertEqual(invoke.call_count, 1)
        receipt = json.loads((self.reports / 'portable-ci.json').read_text())
        self.assertFalse(receipt['passed'])
        self.assertEqual(receipt['last_stage'], 'release')
        self.assertNotIn(str(self.reports), display.call_args.args[0])

    def test_uncommitted_checkout_cannot_issue_a_provider_receipt(self):
        from argparse import Namespace
        with (patch('subprocess.check_output', side_effect=[SHA, b' M tracked.py']),
              self.assertRaisesRegex(ValueError, 'clean checkout')):
            pilot.run(Namespace(source=SHA))

    def test_both_provider_entry_points_use_the_same_release_and_baseline_arguments(self):
        from argparse import Namespace

        commands, receipts = [], []
        for provider in ('github', 'azure'):
            args = Namespace(source=SHA, run_id=1, attempt=1, provider=provider, report_dir=self.reports)
            with (patch('subprocess.check_output', side_effect=[SHA, b'', 'v26.13.0']),
                  patch.object(pilot.sys, 'platform', 'linux'), patch('platform.machine', return_value='x86_64'),
                  patch.object(pilot.sys, 'version_info', (3, 12, 14)), patch('platform.python_version', return_value='3.12.14'),
                  patch('subprocess.run') as invoke, patch('builtins.print')):
                pilot.run(args)
            commands.append([call.args[0] for call in invoke.call_args_list])
            receipts.append(json.loads((self.reports / 'portable-ci.json').read_text()))
        self.assertEqual(commands[0], commands[1])
        release, baseline = commands[0]
        self.assertEqual(release[:2], ['xvfb-run', '-a'])
        self.assertIn('tests.run_release_checks', release)
        self.assertIn('tests.modernization_baseline', baseline)
        self.assertEqual(baseline[-4:], ['--sweeps', '128', '--bins', '290'])
        self.assertEqual(pilot.compare(*receipts)['checks']['sources']['verified'], 128)

    def test_azure_self_hosted_pilot_uses_a_fixed_pool_and_checks_system_tools(self):
        workflow = (ROOT / 'azure-pipelines.yml').read_text()
        self.assertIn("default: microsoft-hosted", workflow)
        self.assertIn("name: OriLinuxPilot", workflow)
        self.assertIn("Agent.OSArchitecture -equals X64", workflow)
        setup = workflow.split('        displayName: Check agent system tools', 1)[0].rsplit('      - bash: |\n', 1)[1]
        bash = shutil.which('bash')
        if os.name == 'nt':
            git_bash = Path(os.environ['ProgramFiles']) / 'Git/bin/bash.exe'
            if git_bash.is_file():
                bash = str(git_bash)
        env = dict(os.environ, ORI_AGENT_HOSTING='self-hosted')
        fixture = 'PATH=/missing-ori-test-tools\npython() { echo "$*"; }\nsudo() { return 99; }\n'
        ready = subprocess.run([bash, '-euc', fixture+'pandoc() { :; }\n'+setup], env=env,
                               capture_output=True, text=True, check=True)
        self.assertEqual(ready.stdout.strip(), '-m tools.ci.headless_bootstrap --check-only')
        self.assertNotEqual(subprocess.run([bash, '-euc', fixture+setup], env=env).returncode, 0)

    def test_dedicated_reference_runs_the_complete_paged_history_workload(self):
        workflow = (ROOT / 'azure-pipelines.yml').read_text()
        self.assertIn('self-hosted-reference', workflow)
        step = workflow.split('        displayName: Run full three-client reference', 1)[0].rsplit('      - bash: |\n', 1)[1]
        self.assertIn('cargo build --release --locked -p ori-core --example benchmark_background', step)
        from shlex import split
        args = split(step.split('python -B -m benchmarks.ori_bench.concurrent ', 1)[1]
                     .split(' > ', 1)[0].replace('\\\n', ' '))
        self.assertEqual(args, ['--candidate', '$work/candidate', '--output-dir', '$work/result',
                                '--history-profile', 'paged-history', '--run-id', 'azure-$BUILD_BUILDID-$SYSTEM_JOBATTEMPT'])
        self.assertIn('unset ORI_BROWSER_EXECUTABLE', step)
        self.assertIn('ORI_REFERENCE_ROOT: $(OriReferenceRoot)', workflow)

    def test_azure_checkout_guard_rejects_mismatched_repo_sha_and_automatic_triggers(self):
        script = (ROOT / 'azure-pipelines.yml').read_text().split('      - bash: |\n', 1)[1].split('        displayName:', 1)[0]
        bash = shutil.which('bash')
        if os.name == 'nt':
            path = Path(os.environ['ProgramFiles']) / 'Git/bin/bash.exe'
            if path.is_file():
                bash = str(path)
        self.assertIsNotNone(bash)
        subprocess.run(['git', 'init', '-q'], cwd=self.reports, check=True)
        subprocess.run(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid', '-c', 'commit.gpgsign=false',
                        'commit', '-q', '--allow-empty', '-m', 'fixture'], cwd=self.reports, check=True)
        head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.reports, text=True).strip()
        env = dict(os.environ, BUILD_REASON='Manual', BUILD_REPOSITORY_PROVIDER='GitHub',
                   BUILD_REPOSITORY_URI='https://github.com/qlolp/openradioinspector-app.git',
                   REQUESTED_SHA=head, BUILD_SOURCEVERSION=head)
        self.assertEqual(subprocess.run([bash, '-c', script], cwd=self.reports, env=env).returncode, 0)
        repository_id = '2a261305-69d6-4271-9e23-d403c4331490'
        azure = dict(env, BUILD_REPOSITORY_PROVIDER='TfsGit',
                     BUILD_REPOSITORY_URI='https://dev.azure.com/example/private/_git/radio',
                     BUILD_REPOSITORY_ID=repository_id, ORI_AZURE_REPOSITORY_ID=repository_id.upper())
        self.assertEqual(subprocess.run([bash, '-c', script], cwd=self.reports, env=azure).returncode, 0)
        for key, value in [('BUILD_REPOSITORY_ID', 'bec4c65c-c8a0-406a-be44-6deae8607ef1'),
                           ('ORI_AZURE_REPOSITORY_ID', ''), ('ORI_AZURE_REPOSITORY_ID', '$(missing)'),
                           ('BUILD_REASON', 'PullRequest'), ('BUILD_SOURCEVERSION', '0' * 40)]:
            with self.subTest(azure_key=key):
                self.assertNotEqual(subprocess.run([bash, '-c', script], cwd=self.reports,
                                                   env=dict(azure, **{key: value})).returncode, 0)
        for key, value in [('BUILD_REASON', 'IndividualCI'), ('BUILD_REPOSITORY_PROVIDER', 'TfsGit'),
                           ('BUILD_REPOSITORY_URI', 'https://github.com/other/private'), ('REQUESTED_SHA', '0' * 40),
                           ('BUILD_SOURCEVERSION', '0' * 40)]:
            with self.subTest(key=key):
                self.assertNotEqual(subprocess.run([bash, '-c', script], cwd=self.reports, env=dict(env, **{key: value})).returncode, 0)


class UsageTests(unittest.TestCase):
    def test_pre_start_queue_time_is_never_charged_as_executed_wall_time(self):
        job = {'status': 'completed', 'conclusion': 'failure', 'started_at': '2026-11-01T12:00:00Z',
               'completed_at': '2026-11-01T12:01:01Z', 'runner_id': 0, 'steps': []}
        self.assertEqual(usage.job_state(job), ('pre_start_failure', None))
        self.assertEqual(usage.job_state(dict(job, status='queued')), ('pending', None))
        self.assertEqual(usage.job_state(dict(job, conclusion='skipped')), ('skipped', None))
        self.assertEqual(usage.job_state(dict(job, runner_id=7, steps=[{}])), ('executed', 61))

    def test_billing_uses_only_the_repository_actions_rows_and_actual_net_amounts(self):
        row = dict(product='Actions', sku='sample', unitType='minutes', repositoryName='owner/repo', quantity=4, netAmount=0.05)
        rows = [row, dict(row, repositoryName='repo', quantity=3, netAmount=0.03),
                dict(row, repositoryName='other/repo'), dict(row, product='Packages')]
        result = usage.billing_usage(rows, 'owner/repo')
        self.assertEqual(result['net_usd'], '0.08')
        self.assertEqual(result['repository_items'][0]['quantity'], '7')
        self.assertIsNone(usage.billing_usage(rows + [dict(row, repositoryName=None)], 'owner/repo')['net_usd'])

    def test_read_only_report_includes_every_attempt_and_keeps_inaccessible_spend_unknown(self):
        run = {'id': 12, 'head_sha': SHA, 'repository': {'full_name': 'o/r'}, 'run_attempt': 2, 'event':'push',
               'html_url': 'run-url', 'head_branch': 'main', 'path': '.github/workflows/windows-core.yml'}
        job = {'id': 56, 'name': pilot.PROFILE, 'status': 'completed', 'conclusion': 'failure',
               'runner_id': 0, 'steps': [], 'html_url': 'job-url'}

        def read(endpoint, *, paginate=False):
            if '/actions/runs?' in endpoint:
                return [{'total_count': 1, 'workflow_runs': [run]}]
            if '/attempts/' in endpoint:
                return [{'total_count': 1, 'jobs': [job]}]
            if '/annotations?' in endpoint:
                return [[{'message': 'spending limit'}]]
            if endpoint == 'repos/o/r':
                return {'owner': {'type': 'Organization'}}
            self.assertEqual(endpoint, 'organizations/o/settings/billing/usage?year=2026&month=11')
            raise usage.ApiError('HTTP 403')

        with patch.object(usage, 'github', side_effect=read):
            result = usage.report('o/r', SHA, date(2026, 11, 1))
        self.assertEqual(result['jobs_by_pilot_scope']['azure_pilot_eligible'], {'pre_start_failure': 2})
        self.assertTrue(all(r['sample_pre_start_check']['billing_annotation'] for r in result['workflow_attempts']))
        self.assertIsNone(result['repository_month_billing']['net_usd'])
