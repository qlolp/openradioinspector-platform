"""Linux deadline diagnostics use cumulative counters independently of load gates."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from benchmarks.ori_bench.scheduling import SchedulerSamples


class SchedulerSampleTests(unittest.TestCase):
    def test_real_counter_deltas_and_bounded_longest_intervals(self):
        with TemporaryDirectory() as directory:
            proc = Path(directory) / 'proc'
            cgroup = Path(directory) / 'control group'
            (proc / 'self').mkdir(parents=True)
            group = cgroup / 'job'
            group.mkdir(parents=True)
            (proc / 'self/cgroup').write_text('0::/parent/job\n')
            mount = str(cgroup).replace(' ', r'\040')
            (proc / 'self/mountinfo').write_text(f'34 25 0:31 /parent {mount} rw - cgroup2 none rw\n')
            (group / 'cpu.max').write_text('400000 100000\n')
            samples = SchedulerSamples(proc)
            clock = 0
            for i in range(40):
                (proc / 'stat').write_text(f'cpu  {i*4} 0 0 {i*5} 0 0 0 {i} 0 0\n')
                (group / 'cpu.stat').write_text(f'usage_usec {i*11}\nnr_periods {i*3}\nnr_throttled {i}\nthrottled_usec {i*7}\n')
                clock += i + 1
                samples.sample(clock)
            result = samples.report()
            self.assertEqual(result['cpu_quota'], '400000 100000')
            self.assertEqual(result['intervals'], 39)
            self.assertEqual(result['total']['guest_steal_ticks'], 39)
            self.assertEqual(result['total']['guest_total_ticks'], 390)
            self.assertEqual(result['total']['cgroup_throttled_periods'], 39)
            self.assertEqual(result['total']['cgroup_periods'], 117)
            self.assertEqual(result['total']['cgroup_throttled_us'], 273)
            self.assertLess(len(result['longest_gaps']), result['intervals'])
            worst = result['longest_gaps'][0]
            self.assertEqual((worst['start_ns'], worst['end_ns']), (clock-40, clock))
            self.assertEqual(worst['cgroup_used_us'], 11)

    def test_missing_cgroup_and_reset_counters_are_not_zero_measurements(self):
        with TemporaryDirectory() as directory:
            proc = Path(directory)
            samples = SchedulerSamples(proc)
            samples.sample(100)
            self.assertEqual(samples.report()['status'], 'unmeasured')
            for t, first in [(200, 10), (300, 3), (400, 6)]:
                (proc / 'stat').write_text(f'cpu {first} 0 0 0 0 0 0 0\n')
                samples.sample(t)
            result = samples.report()
            self.assertEqual(result['intervals'], 1)
            self.assertEqual(result['total']['guest_total_ticks'], 3)
            self.assertNotIn('cgroup_used_us', result['total'])
            self.assertIsNone(result['cpu_quota'])
