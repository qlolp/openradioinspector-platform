"""Bounded measurements of the active streams and continuous 30-day storage budget."""

from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from importlib.resources import files
import os
from pathlib import Path
from threading import Lock

from radioinspector import panorama_events
from radioinspector.contracts import parse_time


DAY_MICROS = 86_400_000_000
DAY_NANOS = DAY_MICROS * 1000
TARGET_DAYS = 30


@lru_cache(maxsize=2)
def _query(receiver=False):
    name = 'observation_storage_window.sql' if receiver else 'storage_window.sql'
    return files(__package__).joinpath(name).read_text(encoding='utf-8')


def _u64(value):
    return value if value is not None and 0 <= value < 1 << 64 else None


@dataclass
class StreamWindow:
    count: int = 0
    arrays: int | None = None
    columns: int | None = None
    first: str | None = None
    last: str | None = None
    last_start: str | None = None
    compact_reference_bytes: int | None = None

    def mean_array_bytes(self):
        return self.arrays / self.count if self.arrays is not None and self.count else None

    def span_micros(self):
        if self.count < 2:
            return 0
        return (parse_time(self.last) - parse_time(self.first)) // timedelta(microseconds=1)

    def duty_rate(self):
        span = self.span_micros()
        if span > 0:
            return 2 * (self.columns + 256 * self.count) / (span / 1_000_000)
        return None

    def estimate(self, kind, stream_id, compact):
        daily = None
        span = self.span_micros()
        if span > 0 and self.first != self.last_start:
            modeled = 2 * (self.columns + 256 * self.count)
            if compact and self.arrays is not None:
                modeled += self.compact_reference_bytes - self.arrays
            daily = _u64((modeled * DAY_MICROS + span - 1) // span)
        return dict(kind=kind, stream_id=stream_id, level_unit='dBm' if kind == 'analyzer' else 's_meter_count',
                    sample_count=self.count, sampled_bytes=self.columns or 0, started_at=self.first,
                    ended_at=self.last, bytes_per_day=daily)


def project_storage_sample(store, session_id, analyzer, receiver):
    with store.read_snapshot() as db:
        def window(stream_id, receiver_query=False):
            if stream_id is None:
                return StreamWindow()
            return StreamWindow(*db.execute(_query(receiver_query), (session_id, stream_id)).fetchone())

        sweeps = window(analyzer)
        observations = window(receiver, True)
        compact = db.execute('PRAGMA user_version').fetchone()[0] == panorama_events.VERSION
    try:
        metadata = Path(str(Path(store.path).expanduser().resolve()) + '-wal').stat()
        wal_bytes = metadata.st_size
        blocks = getattr(metadata, 'st_blocks', None)
        allocated = blocks * 512 if blocks is not None else None
    except FileNotFoundError:
        wal_bytes = 0
        allocated = 0 if hasattr(os.stat_result, 'st_blocks') else None
    except OSError:
        wal_bytes = allocated = None
    return sweeps, observations, compact, wal_bytes, allocated


def sweep_storage_sample(store, session_id, stream_id):
    sweeps, _, _, wal_bytes, _ = project_storage_sample(store, session_id, stream_id, None)
    return sweeps.count, sweeps.mean_array_bytes(), sweeps.duty_rate(), wal_bytes


class CapacitySamples:
    def __init__(self):
        self.recent = deque(maxlen=61)
        self.wal_peak = None
        self.wal_allocation_peak = None
        self.lock = Lock()

    def observe(self, at, size, wal, allocated):
        with self.lock:
            if wal is not None:
                self.wal_peak = max(wal, self.wal_peak or 0)
            if allocated is not None:
                self.wal_allocation_peak = max(allocated, self.wal_allocation_peak or 0)
            if not self.recent or at - self.recent[-1][0] >= 1_000_000_000:
                self.recent.append((at, size))
            # Preserve the primary duty forecast's historical 60-observation window.
            start, initial = self.recent[max(0, len(self.recent) - 60)]
            elapsed = at - start
            legacy_rate = None
            if len(self.recent) >= 2 and elapsed >= 5_000_000_000 and size > initial:
                legacy_rate = (size - initial) / (elapsed / 1_000_000_000)
            latest, size = self.recent[-1]
            daily = None
            for when, previous in self.recent:
                span = latest - when
                if 5_000_000_000 <= span <= 60_000_000_000:
                    growth = max(0, size - previous)
                    daily = max(daily or 0, (growth * DAY_NANOS + span - 1) // span)
            return legacy_rate, daily, self.wal_peak, self.wal_allocation_peak


def storage_budget(session_id, sources, capacity, config, *, free, wal, peak, observed_daily, allocated, allocation_peak):
    """Price the future logical image, live-volume growth and selected independent copies."""
    rates = [s['bytes_per_day'] for s in sources]
    daily = _u64(max(sum(rates), observed_daily or 0)) if rates and None not in rates else None
    basis, room = 'unknown', None
    if allocated is not None and allocation_peak is not None:
        basis, room = 'allocated_bytes', allocation_peak - allocated
    elif peak is not None and wal is not None:
        basis, room = 'file_length', peak - wal
    minimum = config['minimum_free_bytes']
    copies = int(config.get('reserve_backup', False)) + int(config.get('reserve_restore', False))
    size = capacity.get('database_bytes')
    quota = capacity.get('max_database_bytes')
    fixed = minimum + room + copies * size if room is not None and size is not None else None
    growth = TARGET_DAYS * daily if daily is not None else None
    snapshot = size + growth if size is not None and growth is not None else None
    required = fixed + growth * (1 + copies) if fixed is not None and growth is not None else None
    disk_short = max(0, required - free) if required is not None and free is not None else None
    quota_short = max(0, snapshot - quota) if snapshot is not None and quota is not None else None
    short = _u64(max(disk_short, quota_short or 0)) if disk_short is not None else None
    days = None
    if daily and fixed is not None and free is not None:
        days = max(0, free - fixed) // ((1 + copies) * daily)
        if quota is not None:
            days = min(days, max(0, quota - size) // daily)
    status = 'unknown'
    if short is not None and _u64(required) is not None:
        status = 'shortfall' if short else 'sufficient'
    return dict(session_id=session_id, target_days=TARGET_DAYS, sources=sources, status=status,
                bytes_per_day=daily, observed_archive_bytes_per_day=_u64(observed_daily),
                wal_peak_bytes=peak, wal_peak_allocated_bytes=allocation_peak,
                wal_reserve_basis=basis, wal_reserve_bytes=room, minimum_free_bytes=minimum,
                backup_reserve_bytes=_u64(snapshot) if config.get('reserve_backup') else 0,
                restore_reserve_bytes=_u64(snapshot) if config.get('reserve_restore') else 0,
                required_free_bytes=_u64(required), filesystem_shortfall_bytes=_u64(disk_short),
                quota_shortfall_bytes=_u64(quota_short), shortfall_bytes=short, available_days=_u64(days))
