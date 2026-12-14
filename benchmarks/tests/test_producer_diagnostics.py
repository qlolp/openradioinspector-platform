"""Bounded producer evidence on synthetic SQLite, loopback HTTP and sampler clocks."""
from contextlib import closing
import ctypes
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from benchmarks.ori_bench import ledger as ledger_module, metrics, runner, scheduling
from benchmarks.ori_bench.client import Client
from benchmarks.ori_bench.config import Config
from benchmarks.ori_bench.ledger import Ledger
from benchmarks.ori_bench.source import identifier
from benchmarks.tests.test_benchmarks import http_fixture


class Clock:
    now = 1_000_000_000
    monotonic = staticmethod(time.monotonic)
    time_ns = staticmethod(time.time_ns)
    sleep = staticmethod(time.sleep)

    def monotonic_ns(self):
        return self.now

    def advance(self, ms):
        self.now += ms * 1_000_000


class ProducerDiagnosticsTests(unittest.TestCase):
    def test_slow_http_fills_the_queue_without_faking_database_delays_or_more_requests(self):
        clock = Clock()
        started, release = threading.Event(), threading.Event()
        request = Client.json

        def delayed(client, path, **options):
            result = request(client, path, **options)
            if not started.is_set():
                started.set()
                if not release.wait(5):
                    raise RuntimeError('test producer stalled')
                clock.advance(220)
            return result

        def schedule(config):
            yield 0, 'observation', 0
            self.assertTrue(started.wait(5))
            try:
                for index in range(1, 5):
                    clock.advance(1)
                    yield 0, 'observation', index
            finally:
                release.set()

        with tempfile.TemporaryDirectory() as tmp, http_fixture(Path(tmp)/'peer') as (_, url), \
                closing(Ledger(Path(tmp)/'offers.sqlite')) as ledger:
            config = Config(url, Path(tmp), workers=1, queue_capacity=2)
            histograms = {name: metrics.Histogram() for name in runner.LATENCIES}
            with patch.object(runner, 'time', clock), patch.object(ledger_module, 'time', clock), \
                    patch.object(runner, 'scheduled', schedule), patch.object(Client, 'json', delayed):
                runner.run_load(config, ledger, histograms)
            diag = ledger.producer_diagnostics()
            counts = ledger.counts()['observation']
            self.assertEqual((counts['offered'], counts['acknowledged'], counts['queue_dropped']), (5, 3, 2))
            self.assertNotIn(config.run_id, json.dumps(diag))
        depth = diag['queue']
        self.assertEqual((depth['enqueued'], depth['max_depth'], depth['rejections']), (3, 2, 2))
        self.assertEqual(depth['mean_depth_after_enqueue'], 4/3)
        self.assertEqual(depth['first_full_ns'], 1_002_000_000)
        self.assertEqual(depth['first_rejection_ns'], 1_003_000_000)
        self.assertEqual(depth['last_rejection_ns'], 1_004_000_000)
        self.assertEqual(histograms['request_to_response_ms'].report()['count'], 3)
        self.assertEqual(histograms['request_to_response_ms'].report()['max_ms'], 224)
        self.assertEqual(histograms['producer_queue_wait_ms'].report()['max_ms'], 223)
        for operation in ('offer', 'status'):
            self.assertEqual(diag['ledger'][operation]['commit_ms']['max_ms'], 0)
            self.assertEqual(diag['ledger'][operation]['commit_ms']['count'], 5)

    def test_lock_statement_and_commit_are_separate_and_failures_roll_back(self):
        clock = Clock()

        class DelayedLock:
            def __enter__(self):
                original_lock.acquire()
                clock.advance(3)

            def __exit__(self, *exc):
                original_lock.release()

        def trace(statement):
            if statement.startswith(('INSERT', 'UPDATE')):
                clock.advance(5)
            elif statement == 'COMMIT':
                clock.advance(17)

        with tempfile.TemporaryDirectory() as tmp, closing(Ledger(Path(tmp)/'offers.sqlite')) as ledger:
            config = Config('http://127.0.0.1:1', Path(tmp))
            original_lock = ledger.lock
            ledger.db.set_trace_callback(trace)
            with patch.object(ledger_module, 'time', clock), patch.object(ledger, 'lock', DelayedLock()):
                for i in range(12):
                    ledger.offer(config, 'sweep', i, clock.now)
                    ledger.status(identifier(config, 'sweep', i), 'accepted', 201)
                with self.assertRaises(sqlite3.IntegrityError):
                    ledger.offer_many(config, 'sweep', [12, 0])
                ledger.offer_many(config, 'sweep', [12, 13])
            self.assertFalse(ledger.db.in_transaction)
            self.assertEqual(ledger.counts()['sweep']['offered'], 14)
            self.assertEqual(ledger.db.execute('PRAGMA synchronous').fetchone()[0], 2)
            self.assertEqual(ledger.db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            timings = ledger.producer_diagnostics()['ledger']
        for operation in ('offer', 'status'):
            stats = timings[operation]
            self.assertEqual(stats['lock_wait_ms']['mean_ms'], 3)
            self.assertEqual(stats['statement_ms']['mean_ms'], 5)
            self.assertEqual(stats['commit_ms']['mean_ms'], 17)
            self.assertEqual(stats['commit_ms']['count'], 12)
            self.assertEqual(len(stats['longest']), 8)
            self.assertEqual(stats['longest'][0]['duration_ns'], 25_000_000)
        self.assertEqual(timings['offer_many']['commit_ms']['count'], 1)
        self.assertEqual(timings['offer_many']['statement_ms']['mean_ms'], 10)

    def test_report_has_independent_aggregates_and_no_new_acceptance_claim(self):
        with tempfile.TemporaryDirectory() as tmp, http_fixture(Path(tmp)/'peer') as (_, url):
            config = Config(url, Path(tmp)/'run', duration_seconds=.1, points=8,
                            audio_segment_seconds=.1, history_repeats=1, sample_interval=.02)
            report, status = runner.run(config)
            self.assertEqual(status, 0, report['errors'])
            self.assertEqual(report['checks']['complete_delivery']['status'], 'passed')
            self.assertFalse(report['hardware_tested'])
            diag = report['producer_diagnostics']
            self.assertEqual(diag['queue']['enqueued'], 3)
            self.assertEqual(diag['ledger']['offer']['commit_ms']['count'], 3)
            self.assertEqual(report['resources']['sampler_clock']['status'], 'measured')

    def test_windows_ticks_are_weighted_and_missing_samples_break_continuity(self):
        config = SimpleNamespace(pids={}, sample_interval=.5)
        times = [(20, 60, 40), (40, 90, 60), (110, 180, 70), None, (190, 200, 85)]
        with patch.object(metrics, 'sys', SimpleNamespace(platform='win32')), \
                patch.object(metrics, 'windows_cpu_ticks', side_effect=times), \
                patch.object(metrics, 'time') as clock:
            clock.monotonic_ns.side_effect = [0, 500_000_000, 2_500_000_000, 3_000_000_000, 3_500_000_000]
            clock.process_time_ns.side_effect = [0, 250_000_000, 500_000_000, 520_000_000, 700_000_000]
            sampler = metrics.Sampler(config)
            for _ in times:
                sampler.sample()
            result = sampler.report()
        self.assertEqual(result['windows_cpu'], dict(status='measured', intervals=2, busy_percent=40))
        self.assertEqual(result['status'], 'unmeasured')  # RSS requires a separate supported collector.
        gaps = result['sampler_clock']
        self.assertNotIn('/proc', result['method'])
        self.assertEqual(gaps['scheduled_samples'], 0)
        self.assertIsNone(gaps['max_wakeup_lag_ns'])
        self.assertEqual(gaps['harness_cpu_core_percent'], 20)
        self.assertEqual(gaps['gap_ms']['max_ms'], 2000)
        self.assertEqual(gaps['longest_gaps'][0]['windows_busy_percent'], 30)
        self.assertEqual(gaps['longest_gaps'][0]['harness_cpu_ns'], 250_000_000)
        self.assertIsNone(gaps['longest_gaps'][-1]['windows_busy_percent'])

    def test_windows_filetime_high_bits_and_failed_poll(self):
        from ctypes.wintypes import FILETIME

        def values(*args):
            for index, pointer in enumerate(args, start=1):
                stamp = ctypes.cast(pointer, ctypes.POINTER(FILETIME)).contents
                stamp.dwHighDateTime = index
                stamp.dwLowDateTime = 42
            return True

        kernel = SimpleNamespace(GetSystemTimes=values)
        with patch.object(ctypes, 'windll', SimpleNamespace(kernel32=kernel), create=True):
            self.assertEqual(scheduling.windows_cpu_ticks(), tuple((i << 32) + 42 for i in (1, 2, 3)))
            kernel.GetSystemTimes = lambda *args: False
            self.assertIsNone(scheduling.windows_cpu_ticks())

    def test_sampler_keeps_bounded_gaps_and_never_claims_regressed_counters(self):
        clock = scheduling.SamplerClock(metrics.Histogram())
        clock.wakeup(.002)
        clock.wakeup(.071)
        for i in range(40):
            clock.sample(i * i * 1_000_000, None, (60 - i, 60 + i, 100 + 2 * i))
        result = clock.report()
        self.assertEqual(result['scheduled_samples'], 2)
        self.assertEqual(result['max_wakeup_lag_ns'], 71_000_000)
        self.assertEqual(result['gap_ms']['count'], 39)
        self.assertEqual(len(result['longest_gaps']), 8)
        self.assertEqual(result['longest_gaps'][0]['gap_ns'], 77_000_000)
        self.assertIsNone(result['harness_cpu_core_percent'])
        self.assertEqual(clock.windows_report()['status'], 'unmeasured')
