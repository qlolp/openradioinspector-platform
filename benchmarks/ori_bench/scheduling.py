"""Read-only scheduling evidence for the synthetic producer's monotonic clock."""
from collections import Counter
from pathlib import Path
import re


def _cgroup_directory(proc):
    try:
        groups = (proc / 'self/cgroup').read_text().splitlines()
        path = Path(next(line[3:] for line in groups if line.startswith('0::/')))
        if '..' in path.parts:
            return None
        for line in (proc / 'self/mountinfo').read_text().splitlines():
            entry, separator, filesystem = line.partition(' - ')
            if separator and filesystem.startswith('cgroup2 '):
                # mountinfo escapes whitespace and backslashes in path fields.
                root, mount = (Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value))
                               for value in entry.split()[3:5])
                if path.is_relative_to(root):
                    return mount / path.relative_to(root)
    except (OSError, ValueError, StopIteration):
        pass
    return None


class SchedulerSamples:
    """Retain totals and the eight longest measured sample gaps, never process names."""
    def __init__(self, proc=Path('/proc')):
        self.proc = proc
        self.group = _cgroup_directory(proc)
        self.quota = None
        if self.group is not None:
            try:
                self.quota = (self.group / 'cpu.max').read_text().strip()
            except OSError:
                pass
        self.previous = None
        self.total = Counter()
        self.intervals = 0
        self.longest = []

    def sample(self, now_ns):
        current = {}
        try:
            with (self.proc / 'stat').open() as stream:
                label, *fields = stream.readline().split()
            if label == 'cpu' and len(fields) >= 8:
                ticks = [int(value) for value in fields[:8]]  # guest fields 9/10 overlap user/nice
                current.update(guest_total_ticks=sum(ticks), guest_steal_ticks=ticks[7])
        except (OSError, ValueError):
            pass
        if self.group is not None:
            try:
                cpu = dict(line.split() for line in (self.group / 'cpu.stat').read_text().splitlines())
                current.update(cgroup_used_us=int(cpu['usage_usec']), cgroup_periods=int(cpu['nr_periods']),
                               cgroup_throttled_periods=int(cpu['nr_throttled']),
                               cgroup_throttled_us=int(cpu['throttled_usec']))
            except (OSError, ValueError, KeyError):
                pass
        previous, self.previous = self.previous, (now_ns, current)
        if previous is None or now_ns <= previous[0]:
            return
        start_ns, before = previous
        delta = {k: current[k] - before[k] for k in current.keys() & before.keys()}
        if not delta or min(delta.values()) < 0:
            return
        self.intervals += 1
        self.total.update(delta)
        gap = now_ns - start_ns
        if len(self.longest) < 8 or gap > self.longest[-1]['gap_ns']:
            self.longest.append(dict(start_ns=start_ns, end_ns=now_ns, gap_ns=gap, **delta))
            self.longest.sort(key=lambda row: row['gap_ns'], reverse=True)
            del self.longest[8:]

    def report(self):
        return dict(status='measured' if self.intervals else 'unmeasured', cpu_quota=self.quota,
                    intervals=self.intervals, total=dict(self.total), longest_gaps=self.longest)


def windows_cpu_ticks():
    """Read aggregate kernel (including idle), user and idle ticks, without process enumeration."""
    import ctypes
    from ctypes.wintypes import FILETIME

    def ticks(value):
        return value.dwHighDateTime << 32 | value.dwLowDateTime

    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    try:
        if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return ticks(idle), ticks(kernel), ticks(user)
    except (AttributeError, OSError):
        pass
    return None


class SamplerClock:
    """Resource sampler start times on the producer clock, independent of producer locks.

    Intervals also include collection costs. A gap alone cannot identify a scheduler stall.
    The harness process CPU percentage uses 100% per logical core.
    """
    def __init__(self, gaps):
        self.gaps = gaps
        self.previous = None
        self.longest = []
        self.skipped_ticks = self.scheduled_samples = 0
        self.max_wakeup_lag_ns = None
        self.elapsed_ns = self.cpu_ns = 0
        self.windows_intervals = self.windows_total = self.windows_busy = 0

    def wakeup(self, lag_seconds):
        # Ignore the caller's opening and closing snapshots for thread wakeup metrics.
        self.scheduled_samples += 1
        self.max_wakeup_lag_ns = max(self.max_wakeup_lag_ns or 0, round(lag_seconds * 1e9))

    def sample(self, now_ns, cpu_ns, windows=None):
        previous, self.previous = self.previous, (now_ns, cpu_ns, windows)
        if previous is None or now_ns <= previous[0]:
            return
        start, before, previous_windows = previous
        gap = now_ns - start
        self.gaps.add(gap / 1e6)
        cpu = cpu_ns - before if cpu_ns is not None and before is not None and cpu_ns >= before else None
        if cpu is not None:
            self.elapsed_ns += gap
            self.cpu_ns += cpu
        busy_percent = None
        if windows is not None and previous_windows is not None:
            idle, kernel, user = (b - a for a, b in zip(previous_windows, windows))
            # Kernel includes idle. Ignore incomplete, stationary or regressing counters.
            total = kernel + user
            if kernel >= idle >= 0 and user >= 0 and total > 0:
                self.windows_intervals += 1
                self.windows_total += total
                self.windows_busy += total - idle
                busy_percent = 100 * (total - idle) / total
        if len(self.longest) < 8 or gap > self.longest[-1]['gap_ns']:
            self.longest.append(dict(start_ns=start, end_ns=now_ns, gap_ns=gap, harness_cpu_ns=cpu,
                                     windows_busy_percent=busy_percent))
            self.longest.sort(key=lambda row: row['gap_ns'], reverse=True)
            del self.longest[8:]

    def report(self):
        return dict(status='measured' if self.longest else 'unmeasured', gap_ms=self.gaps.report(),
                    scheduled_samples=self.scheduled_samples, max_wakeup_lag_ns=self.max_wakeup_lag_ns,
                    skipped_ticks=self.skipped_ticks, longest_gaps=list(self.longest),
                    harness_cpu_ns=self.cpu_ns if self.elapsed_ns else None,
                    harness_cpu_core_percent=100 * self.cpu_ns / self.elapsed_ns if self.elapsed_ns else None)

    def windows_report(self):
        return dict(status='measured' if self.windows_intervals else 'unmeasured',
                    intervals=self.windows_intervals,
                    busy_percent=100 * self.windows_busy / self.windows_total if self.windows_total else None)
