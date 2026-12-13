"""Release-fixture contract and original-Job cleanup checks."""
import copy
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from benchmarks.ori_bench.concurrent import BackgroundCandidate, run_concurrent
from benchmarks.ori_bench.config import BenchmarkError, Config
from benchmarks.ori_bench.endurance_node import ROOT
from benchmarks.ori_bench.paged_history import PagedHistoryWork, active, verify_page
from benchmarks.ori_bench.ledger import Ledger
from benchmarks.ori_bench.metrics import Histogram
from benchmarks.ori_bench.phase_latency import phase_latency
from benchmarks.ori_bench.source import sweep
from benchmarks.ori_bench.windows_owner import WindowsOwnedCommand


class PagedHistoryTests(unittest.TestCase):
    def setUp(self):
        self.config = Config('http://127.0.0.1:1', Path('/unused'), run_id='paged', points=16)
        rows = []
        for index in (5, 4):
            value = sweep(self.config, index)
            peak = max(value['levels'])
            row = {name: value[name] for name in ('id', 'session_id', 'stream_id', 'interval', 'level_unit')}
            row.update(point_count=16, peak_level=peak, peak_frequency_hz=value['frequencies_hz'][value['levels'].index(peak)],
                       min_frequency_hz=value['frequencies_hz'][0], max_frequency_hz=value['frequencies_hz'][-1])
            rows.append(row)
        self.page = dict(items=rows, next_cursor='cursor')

    def test_cursor_order_source_precision_and_matching_stream_are_required(self):
        self.assertEqual(verify_page(self.config, self.page, 6), ([5, 4], 'cursor'))
        for key, value in (('id', 'another-sweep-000000005'), ('stream_id', 'foreign'),
                           ('peak_frequency_hz', 42), ('peak_level', 0.0), ('levels', [])):
            page = copy.deepcopy(self.page)
            page['items'][0][key] = value
            with self.subTest(key=key), self.assertRaises(BenchmarkError):
                verify_page(self.config, page, 6)
        with self.assertRaises(BenchmarkError):
            verify_page(self.config, self.page, 5)
        with self.assertRaises(BenchmarkError):
            verify_page(self.config, dict(items=[], next_cursor=None))

    def test_real_backup_export_and_qos_evidence_is_required_for_both_page_boundaries(self):
        sample = dict(backup=dict(phase='running'), export=dict(phase='streaming', verified_records=2),
                      qos=dict(registered_work=2, cleanup_failed=False, acquisition_pressure=False,
                               cross_process_logical_io=False))
        self.assertTrue(active(sample))
        for changed in (dict(backup=dict(phase='requested')), dict(backup=dict(phase='completed')),
                        dict(export=dict(phase='streaming', verified_records=0)),
                        dict(qos=dict(sample['qos'], registered_work=1)),
                        dict(qos=dict(sample['qos'], cleanup_failed=True))):
            self.assertFalse(active(sample | changed))

    def test_page_must_be_inside_actual_verified_producer_offers(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'offers.sqlite'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE offers (kind, offered_ns, verified, status)')
            db.executemany('INSERT INTO offers VALUES (?, ?, ?, ?)', [
                ('sweep', 100, 1, 'accepted'), ('sweep', 300, 1, 'accepted'), ('sweep', 400, 0, 'accepted')])
            db.commit()
            db.close()
            work = PagedHistoryWork(self.config, None, 0)
            work.report['overlap'] = dict(started_monotonic_ns=101, finished_monotonic_ns=299)
            work.check_production_overlap(path)
            self.assertEqual(work.report['overlap']['verified_offers_bracket_ns'], [100, 300])
            work.report['overlap']['finished_monotonic_ns'] = 301
            with self.assertRaises(BenchmarkError):
                work.check_production_overlap(path)

    def test_paged_history_needs_explicit_selection_and_excludes_worker_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            binary = Path(sys.executable).resolve()
            with self.assertRaises(BenchmarkError):
                BackgroundCandidate(binary, root, None)
            with self.assertRaises(BenchmarkError):
                BackgroundCandidate(binary, root, binary, workload_profile='paged-history')
            with self.assertRaises(BenchmarkError):
                BackgroundCandidate(binary, root, None, best_effort=True, workload_profile='paged-history')
            self.assertIsNone(BackgroundCandidate(binary, root, None, workload_profile='paged-history').python)

    def test_isolation_requires_explicit_paged_history_and_60_seconds(self):
        for profile, duration in [('paged-history', None), ('paged-history', 10), ('research', 60)]:
            with self.subTest(profile=profile, duration=duration), tempfile.TemporaryDirectory() as temp:
                report, code = run_concurrent(Path(temp) / 'new', Path(sys.executable).resolve(), None,
                                              history_profile=profile, smoke_seconds=duration, diagnostic_only='backup')
                self.assertEqual(code, 1)
                self.assertFalse(report['successful'])
                self.assertEqual(report['errors'][0]['code'], 'invalid_config')

    def test_only_combined_profile_can_certify_reference_and_backup_requires_restore(self):
        for operation in (None, 'backup', 'live-export', 'history'):
            node, work = Mock(), Mock()
            node.start.return_value = self.config.base_url
            node.owner.status.return_value = dict(child_pid=123)
            node.owner.core_memory.return_value = {}
            node.sha256, node.records = 'test', []
            work.node.backup_requested = False
            work.report = dict(status='passed')
            caps = dict(candidate=dict(history_worker_configured=False), features=dict(sweep_summaries=True))
            producer = dict(checks=dict(complete_delivery=dict(status='passed'), render_latency={}))
            with (self.subTest(mode=operation), tempfile.TemporaryDirectory() as temp,
                  patch('benchmarks.ori_bench.concurrent.BackgroundCandidate', return_value=node),
                  patch('benchmarks.ori_bench.concurrent.Client.json', return_value=caps),
                  patch('benchmarks.ori_bench.concurrent.candidate_identity'),
                  patch('benchmarks.ori_bench.concurrent.phase_latency', return_value=dict(status='measured')),
                  patch('benchmarks.ori_bench.paged_history.PagedHistoryWork', return_value=work),
                  patch('benchmarks.ori_bench.concurrent.restore', return_value=dict(status='passed')) as restore,
                  patch('benchmarks.ori_bench.concurrent.run', return_value=(producer, 0))):
                report, code = run_concurrent(Path(temp) / 'new', Path(sys.executable).resolve(), None,
                                              history_profile='paged-history', smoke_seconds=60, diagnostic_only=operation)
                self.assertEqual(code, 0, report['errors'])
                self.assertFalse(report['actual_30_minute_run_observed'])
                self.assertIs(report['successful'], operation is None)
                self.assertEqual(report['run_status'], 'passed' if operation is None else 'diagnostic_passed')
                self.assertEqual(work.check_production_overlap.call_count, int(operation is None))
                self.assertEqual(restore.call_count, int(operation in (None, 'backup')))

    def test_isolated_operations_keep_receipts_and_never_claim_overlap(self):
        for operation in ('backup', 'live-export', 'history'):
            with self.subTest(operation=operation):
                node = Mock()
                node.backup_state.return_value = dict(phase='completed' if operation == 'backup' else 'not_requested')
                work = PagedHistoryWork(self.config, node, 30, diagnostic_only=operation)
                work.client.json = Mock(return_value={})
                if operation == 'history':
                    first = dict(items=self.page['items'][:1], next_cursor='cursor')
                    second = dict(items=self.page['items'][1:], next_cursor=None)
                    work.client.json.side_effect = [first, second, {}]
                    work.snapshot = Mock(return_value=dict(backup=dict(phase='not_requested'),
                                                           export=dict(phase='not_started'), qos={}))
                with patch.object(work, '_export', side_effect=lambda: work.raw.update(phase='completed')) as export, \
                        patch('benchmarks.ori_bench.paged_history.time') as clock:
                    clock.monotonic.side_effect = [0, 1, 2, 3, 31]
                    clock.monotonic_ns.side_effect = range(1, 8)
                    work._workload(100)
                self.assertEqual(work.report['status'], 'passed')
                self.assertIsNone(work.report['overlap'])
                self.assertEqual(export.call_count, int(operation == 'live-export'))
                self.assertEqual(node.request_backup.call_count, int(operation == 'backup'))
                if operation == 'history':
                    self.assertIn('after=cursor', work.client.json.call_args_list[1].args[0])
                    self.assertEqual(work.report['history']['cursor_pages'], 1)
                    self.assertEqual(work.report['history']['started_monotonic_ns'], 1)
                    self.assertEqual(work.report['history']['finished_monotonic_ns'], 4)

    def test_history_error_retains_actual_request_and_controller_exit_separately(self):
        work = PagedHistoryWork(self.config, Mock(), 30)
        work.snapshot = Mock(return_value={})
        work.client.json = Mock(side_effect=BenchmarkError('transport_error', 'page timeout'))
        work._operations = lambda: work._history_work(time.monotonic() + 30)
        work._run()
        self.assertEqual(work.report['status'], 'failed')
        self.assertNotIn('finished_monotonic_ns', work.report)
        history = work.report['history']
        self.assertLessEqual(history['started_monotonic_ns'], history['finished_monotonic_ns'])
        self.assertLessEqual(history['finished_monotonic_ns'], work.report['controller_finished_monotonic_ns'])
        self.assertNotIn('last_verified_monotonic_ns', history)
        self.assertEqual(history['pages'], 0)

    def test_export_failure_before_response_headers_preserves_request_interval(self):
        work = PagedHistoryWork(self.config, Mock(), 30)
        work.client.open = Mock(side_effect=BenchmarkError('transport_error', 'timeout'))
        work._export()
        self.assertEqual(work.raw['phase'], 'failed')
        self.assertLessEqual(work.raw['started_monotonic_ns'], work.raw['finished_monotonic_ns'])
        self.assertEqual(work.raw['verified_records'], 0)


class StartupDiagnosticTests(unittest.TestCase):
    def test_invalid_durations_and_non_paged_profile_are_rejected(self):
        for profile, seconds, mode in [('research', 150, 'startup'), ('paged-history', 60, 'startup'),
                                        ('paged-history', 150, None), ('paged-history', 150, 'history')]:
            with self.subTest(mode=mode, seconds=seconds), tempfile.TemporaryDirectory() as temp:
                report, code = run_concurrent(Path(temp) / 'new', Path(sys.executable).resolve(), None,
                                              history_profile=profile, smoke_seconds=seconds, diagnostic_only=mode)
                self.assertEqual(code, 1)
                self.assertFalse(report['successful'])
                self.assertEqual(report['errors'][0]['code'], 'invalid_config')

    def test_startup_keeps_full_source_and_browser_checks_without_midpoint_work(self):
        checks = dict(complete_delivery=dict(status='passed'), archive_integrity=dict(status='passed'),
                      offered_accounting=dict(status='passed'), render_latency=dict(status='passed', clients=3,
                      expected_renders=4500, observed_unique_renders=4500))
        cases = [(None, None), (150, None), (150, 'complete_delivery'), (150, 'archive_integrity'),
                 (150, 'render_latency'), (150, 'missing_pair'), (150, 'timing'), (150, 'pcm')]
        for seconds, fault in cases:
            node = Mock()
            node.start.return_value = 'http://127.0.0.1:1'
            node.owner.status.return_value = dict(child_pid=123)
            node.owner.core_memory.return_value = {}
            node.sha256, node.records = 'test', []
            caps = dict(candidate=dict(history_worker_configured=False), features=dict(sweep_summaries=True))
            producer = dict(checks=copy.deepcopy(checks),
                            audio=dict(verified_frames=7_200_000, all_offered_pcm_preserved=fault != 'pcm'))
            if fault in checks:
                producer['checks'][fault]['status'] = 'failed'
            if fault == 'missing_pair':
                producer['checks']['render_latency']['observed_unique_renders'] -= 1
            evidence = dict(status='partial' if fault == 'timing' else 'measured')
            with (self.subTest(seconds=seconds, fault=fault), tempfile.TemporaryDirectory() as temp,
                  patch('benchmarks.ori_bench.concurrent.BackgroundCandidate', return_value=node),
                  patch('benchmarks.ori_bench.concurrent.Client.json', return_value=caps),
                  patch('benchmarks.ori_bench.concurrent.candidate_identity'),
                  patch('benchmarks.ori_bench.concurrent.phase_latency', return_value=evidence),
                  patch('benchmarks.ori_bench.paged_history.PagedHistoryWork') as controller,
                  patch('benchmarks.ori_bench.concurrent.restore') as restore,
                  patch('benchmarks.ori_bench.concurrent.run', return_value=(producer, 0)) as run):
                report, code = run_concurrent(Path(temp) / 'new', Path(sys.executable).resolve(), None,
                                              history_profile='paged-history', smoke_seconds=seconds,
                                              diagnostic_only='startup')
                config = run.call_args.args[0]
                self.assertEqual(config.planned_counts(), dict(sweep=1500, observation=1500, audio=15))
                self.assertEqual((config.duration_seconds, config.speed, config.points), (150, 1, 4096))
                self.assertEqual((config.observer_clients, config.observe_render, config.queue_capacity), (3, True, 64))
                controller.assert_not_called()
                restore.assert_not_called()
                node.request_backup.assert_not_called()
                self.assertEqual(code, int(fault is not None), report['errors'])
                self.assertEqual(report['run_status'], 'failed' if fault else 'diagnostic_passed')
                self.assertFalse(report['successful'])
                self.assertFalse(report['full_30_minute_reference'])
                self.assertFalse(report['actual_30_minute_run_observed'])
                self.assertEqual(report['background']['status'], 'not_requested')
                self.assertEqual(report['restore']['status'], 'not_run')


class PhaseLatencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'offers.sqlite'
        ledger = Ledger(self.path)
        wall = 1_700_000_000_000_000_000
        histogram = Histogram()
        try:
            with ledger.db:
                for idx, offered in enumerate([99, 100, 150, 200, 250]):
                    status = 'accepted' if idx != 4 else 'queue_full'
                    ledger.db.execute("INSERT INTO offers(id,kind,idx,offered_ns,offered_wall_ns,status,acknowledged_ns) "
                                      "VALUES (?, 'sweep', ?, ?, ?, ?, ?)",
                                      (str(idx), idx, offered, wall + offered, status, offered + 9_000_000))
                    if idx == 4:
                        continue
                    for client, latency in [('0', 250), ('1', 251)]:
                        if idx == 1 and client == '1':
                            continue
                        histogram.add(latency)
                        ledger.db.execute("INSERT INTO rendered VALUES (?, ?, ?)",
                                          (str(idx), client, wall + offered + latency * 10**6))
        finally:
            ledger.close()
        self.background = dict(started_monotonic_ns=100, finished_monotonic_ns=250,
                               backup=dict(started_at='2023-11-14T22:13:20.000000100+00:00',
                                           finished_at='2023-11-14T22:13:20.000000200+00:00'),
                               live_export=dict(started_monotonic_ns=150, finished_monotonic_ns=200),
                               history=dict(started_monotonic_ns=150, finished_monotonic_ns=250))
        self.render = dict(status='failed', clients=2, target_ms=250, expected_renders=10,
                           observed_unique_renders=7, p95_upper_ms=histogram.report()['p95_upper_ms'])

    def test_offer_boundaries_ack_population_and_missing_renders_are_preserved(self):
        before = self.path.read_bytes()
        result = phase_latency(self.path, self.background, self.render)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(result['status'], 'measured')
        phases = result['phases']
        self.assertEqual([phases[k]['sweep_offers'] for k in ('before', 'during', 'after')], [1, 3, 1])
        self.assertEqual(phases['all']['accepted_acks'], 4)
        self.assertEqual(phases['all']['missing_renders'], 3)
        self.assertEqual(phases['all']['queue_dropped_sweeps'], 1)
        self.assertEqual(phases['all']['missing_renders_for_queue_drops'], 2)
        self.assertEqual(phases['all']['other_missing_renders'], 1)
        self.assertEqual(phases['after']['unacknowledged_sweeps'], 1)
        self.assertEqual(phases['during']['renders_over_250_ms'], 2)
        self.assertEqual(phases['during']['clients']['1']['observed'], 2)
        self.assertIsNone(phases['after']['offer_to_render_p95_upper_ms'])
        self.assertEqual(set(result['during_by_window']), {'backup', 'backup+live_export+history', 'history'})
        self.assertEqual(result['during_by_window']['backup']['missing_renders'], 1)
        self.assertEqual(self.render['status'], 'failed')

    def test_startup_measures_all_pairs_without_inventing_background_windows(self):
        background = dict(status='not_requested', reason='startup_diagnostic')
        result = phase_latency(self.path, background, self.render)
        self.assertEqual(result['status'], 'measured')
        self.assertEqual(set(result['phases']), {'all'})
        self.assertEqual(result['phases']['all']['observed_renders'], 7)
        self.assertEqual(result['windows'], {})
        self.assertEqual(result['during_by_window'], {})

    def test_partial_timing_preserves_known_intervals_without_inferring_a_finish(self):
        del self.background['finished_monotonic_ns']
        self.background['controller_finished_monotonic_ns'] = 120
        del self.background['history']['finished_monotonic_ns']
        result = phase_latency(self.path, self.background, self.render)
        self.assertEqual(result['status'], 'partial')
        self.assertIsNone(result['windows']['background']['end_ns'])
        self.assertEqual(result['untimed_operations'], ['history'])
        self.assertEqual(set(result['during_by_window']), {'backup', 'backup+live_export'})
        phases = result['phases']
        self.assertNotIn('after', phases)
        self.assertEqual([phases[k]['sweep_offers'] for k in ('before', 'during', 'unattributed')], [1, 2, 2])
        for key in ('observed_renders', 'missing_renders', 'renders_over_250_ms', 'accepted_acks'):
            self.assertEqual(phases['all'][key], sum(phases[k][key] for k in ('before', 'during', 'unattributed')))

    def test_legacy_wall_clock_pairs_and_absent_midpoint_are_distinguished(self):
        older = dict(started_monotonic_ns=9, **self.background['backup'])
        result = phase_latency(self.path, older, self.render)
        self.assertEqual(result['status'], 'measured')
        self.assertEqual(result['windows']['background']['clock'], 'unix_wall')
        self.assertEqual(result['phases']['during']['sweep_offers'], 2)
        result = phase_latency(self.path, dict(status='failed'), self.render)
        self.assertEqual(result['status'], 'partial')
        self.assertNotIn('before', result['phases'])
        self.assertNotIn('after', result['phases'])
        self.assertEqual(result['phases']['all'], result['phases']['unattributed'])

    def test_failed_shutdown_keeps_terminal_backup_and_original_draw_evidence(self):
        node, work = Mock(), Mock()
        node.start.return_value = 'http://127.0.0.1:1'
        node.owner.status.return_value = dict(child_pid=123)
        node.owner.core_memory.return_value = {}
        node.sha256, node.records = 'test', []
        node.close.side_effect = [BenchmarkError('candidate_close_failed', 'original close failed'), None]
        node.backup_requested = True
        node.backup_state.return_value = dict(self.background['backup'], phase='failed', error='timeout',
                                              diagnostics=dict(phase='verify'))
        work.node = node
        work.report = dict(status='failed', started_monotonic_ns=100, controller_finished_monotonic_ns=120)
        caps = dict(candidate=dict(history_worker_configured=False), features=dict(sweep_summaries=True))

        def run(config):
            config.output_dir.mkdir()
            (config.output_dir / 'offers.sqlite').write_bytes(self.path.read_bytes())
            return dict(checks=dict(complete_delivery=dict(status='failed'), render_latency=self.render)), 1

        with (patch('benchmarks.ori_bench.concurrent.BackgroundCandidate', return_value=node),
              patch('benchmarks.ori_bench.concurrent.Client.json', return_value=caps),
              patch('benchmarks.ori_bench.concurrent.candidate_identity'),
              patch('benchmarks.ori_bench.paged_history.PagedHistoryWork', return_value=work),
              patch('benchmarks.ori_bench.concurrent.run', side_effect=run)):
            report, code = run_concurrent(self.path.parent / 'failed', Path(sys.executable).resolve(), None,
                                          history_profile='paged-history')
        self.assertEqual(code, 1)
        self.assertFalse(report['successful'])
        self.assertEqual(report['restore']['reason'], 'backup_failed')
        self.assertEqual(report['background']['backup']['diagnostics']['phase'], 'verify')
        self.assertEqual([e['code'] for e in report['errors']], ['backup_failed', 'candidate_close_failed'])
        self.assertEqual(report['phase_latency']['status'], 'partial')
        self.assertEqual(report['phase_latency']['during_by_window']['backup']['sweep_offers'], 2)
        self.assertEqual(report['phase_latency']['phases']['all']['observed_renders'], 7)

    def test_incomplete_or_inconsistent_evidence_cannot_generate_timings(self):
        for background, render in [
                (self.background, {}),
                (self.background, dict(self.render, p95_upper_ms=1)),
                (self.background, dict(self.render, expected_renders=8)),
                (dict(self.background, finished_monotonic_ns=90), self.render),
                (dict(self.background, backup=dict(started_at='invalid')), self.render)]:
            with self.subTest(background=background, render=render):
                result = phase_latency(self.path, background, render)
                self.assertEqual(result['status'], 'unmeasured')


@unittest.skipUnless(sys.platform == 'win32', 'native Windows Job accounting')
class WindowsJobFixtureTests(unittest.TestCase):
    def test_guard_join_and_lingering_descendant_are_distinguished(self):
        from tests.run_release_checks import WindowsJob

        with tempfile.TemporaryDirectory() as temp:
            log_path = Path(temp) / 'child.log'
            with log_path.open('wb') as log:
                def launch(code):
                    return WindowsOwnedCommand.start([sys.executable, '-c', code], environment=dict(os.environ),
                                                     root=ROOT, log=log, shutdown_timeout=5)
                command = launch('pass')
                self.assertEqual(command.wait(10), 0)
                command.release(5)
                self.assertIsNone(command.job.handle)
                command = launch("import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])")
                try:
                    self.assertEqual(command.wait(10), 0)
                    with self.assertRaises(BenchmarkError):
                        command.release(.15)
                    self.assertGreater(command.job.active(), 0)
                finally:
                    command.stop(5)
                self.assertIsNone(command.job.handle)
            # Inherited stdout writers can outlive process.wait; prove they closed
            # before TemporaryDirectory deletes the log on Windows.
            WindowsJob.wait_for_log_writers(log_path, time.monotonic() + 5)
