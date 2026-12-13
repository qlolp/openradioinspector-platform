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
        self.assertEqual(phases['during']['renders_over_250_ms'], 2)
        self.assertEqual(phases['during']['clients']['1']['observed'], 2)
        self.assertIsNone(phases['after']['offer_to_render_p95_upper_ms'])
        self.assertEqual(set(result['during_by_window']), {'backup', 'backup+live_export+history', 'history'})
        self.assertEqual(result['during_by_window']['backup']['missing_renders'], 1)
        self.assertEqual(self.render['status'], 'failed')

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
