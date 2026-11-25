"""Read-only Linux scheduling evidence for the synthetic producer's monotonic clock."""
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
