"""Read-only post-run attribution by sweep offer time. This never decides acceptance."""
from __future__ import annotations

import calendar
from contextlib import closing
from datetime import datetime
import re
import sqlite3

from .metrics import Histogram


def _wall_ns(value):
    # Rust backup receipts contain up to nine fractional digits. A float
    # timestamp can silently move an offer across a window boundary.
    match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(?:Z|\+00:00)', value)
    if not match:
        raise ValueError('invalid UTC receipt')
    seconds = calendar.timegm(datetime.fromisoformat(match[1]).timetuple())
    return seconds * 10**9 + int((match[2] or '').ljust(9, '0'))


def _window(receipt):
    # Earlier receipts can contain a monotonic start but only a UTC pair.
    # An incomplete interval must never borrow a finish from a different clock.
    if receipt.get('finished_monotonic_ns') is not None:
        start, end = receipt['started_monotonic_ns'], receipt['finished_monotonic_ns']
        clock = 'monotonic'
    elif 'started_at' in receipt and receipt.get('finished_at') is not None:
        start, end = _wall_ns(receipt['started_at']), _wall_ns(receipt['finished_at'])
        clock = 'unix_wall'
    elif 'started_monotonic_ns' in receipt:
        start, end, clock = receipt['started_monotonic_ns'], None, 'monotonic'
    elif 'started_at' in receipt:
        start, end, clock = _wall_ns(receipt['started_at']), None, 'unix_wall'
    else:
        return None
    if type(start) is not int or start < 0 or (end is not None and (type(end) is not int or end <= start)):
        raise ValueError('invalid window')
    return dict(clock=clock, start_ns=start, end_ns=end)


def _intervals(background):
    if background.get('status') == 'not_requested' and background.get('reason') == 'startup_diagnostic':
        return {}, [], ('all',)
    outer = _window(background)
    windows = {'background': outer} if outer else {}
    untimed = []
    for name in ('backup', 'live_export', 'history'):
        receipt = background.get(name)
        if receipt and not isinstance(receipt, dict):
            raise ValueError('invalid operation receipt')
        if receipt:
            interval = _window(receipt)
            if interval and interval['end_ns'] is not None:
                windows[name] = interval
            else:
                untimed.append(name)
    if outer and outer['end_ns'] is not None:
        keys = ('all', 'before', 'during', 'after')
    elif outer:
        keys = ('all', 'before', 'during', 'unattributed')
    else:
        keys = ('all', 'during', 'unattributed')
    return windows, untimed, keys


def _slot(windows, times):
    outer = windows.get('background')
    if outer:
        instant = times[outer['clock']]
        if instant < outer['start_ns']:
            return 'before', None
        if outer['end_ns'] is not None and instant >= outer['end_ns']:
            return 'after', None
    active = '+'.join(name for name, window in windows.items() if name != 'background'
                      and window['start_ns'] <= times[window['clock']] < window['end_ns'])
    # A controller can time out while the Core is still draining backup work.
    # Between known operations we cannot prove whether anything was running.
    if not active and (not outer or outer['end_ns'] is None):
        return 'unattributed', None
    return 'during', active or 'other'


class _Phase:
    def __init__(self, clients):
        self.offered = self.late = self.queue_drops = 0
        self.ack = Histogram()
        self.render = Histogram()
        self.clients = {str(i): Histogram() for i in range(clients)}

    def offer(self, offered, ack, status):
        self.offered += 1
        self.queue_drops += int(status == 'queue_full')
        if ack is not None:
            self.ack.add((ack - offered) / 1e6)

    def rendered(self, client, elapsed):
        self.clients[client].add(elapsed)
        self.render.add(elapsed)
        self.late += int(elapsed > 250)

    def report(self):
        missing = self.offered * len(self.clients) - self.render.count
        not_sent = self.queue_drops * len(self.clients)
        return dict(sweep_offers=self.offered, accepted_acks=self.ack.count,
                    unacknowledged_sweeps=self.offered - self.ack.count, queue_dropped_sweeps=self.queue_drops,
                    offer_to_ack_p95_upper_ms=self.ack.report()['p95_upper_ms'],
                    observed_renders=self.render.count, missing_renders=missing,
                    missing_renders_for_queue_drops=not_sent, other_missing_renders=missing - not_sent,
                    renders_over_250_ms=self.late, offer_to_render_p95_upper_ms=self.render.report()['p95_upper_ms'],
                    clients={k: dict(observed=v.count, p95_upper_ms=v.report()['p95_upper_ms'])
                             for k, v in self.clients.items()})


def phase_latency(ledger, background, render):
    """Correlate the original verified render pairs without changing the producer's result."""
    try:
        clients = render['clients']
        if type(clients) is not int or not 1 <= clients <= 8 or render['target_ms'] != 250:
            raise ValueError('unexpected observer')
        if not isinstance(background, dict):
            raise ValueError('invalid background receipt')
        windows, untimed, keys = _intervals(background)
        phases = {key: _Phase(clients) for key in keys}
        concurrent = {}
        with closing(sqlite3.connect(ledger.resolve(strict=True).as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            if db.execute('PRAGMA application_id').fetchone() != (0x4f524942,):
                raise ValueError('unexpected ledger')
            rows = db.execute("""SELECT o.id, o.offered_ns, o.offered_wall_ns, o.status,
                                     CASE WHEN o.status='accepted' THEN o.acknowledged_ns END,
                                     r.client, r.rendered_wall_ns
                                 FROM offers o LEFT JOIN rendered r ON r.id=o.id
                                 WHERE o.kind='sweep' ORDER BY o.idx, o.id, r.client""")
            previous = None
            for source, offered, wall, source_status, ack, client, rendered in rows:
                if not isinstance(source, str) or type(offered) is not int or type(wall) is not int:
                    raise ValueError('invalid sweep timing')
                if source != previous:
                    previous = source
                    bins = [phases['all']]
                    if 'during' in phases:
                        slot, active = _slot(windows, dict(monotonic=offered, unix_wall=wall))
                        bins.append(phases[slot])
                        if active:
                            if active not in concurrent:
                                concurrent[active] = _Phase(clients)
                            bins.append(concurrent[active])
                    for phase in bins:
                        phase.offer(offered, ack, source_status)
                if client is not None:
                    if source_status == 'queue_full':
                        raise ValueError('unsent sweep has a render marker')
                    for phase in bins:
                        phase.rendered(client, (rendered - wall) / 1e6)
        total = phases['all'].report()
        if (total['observed_renders'] != render['observed_unique_renders']
                or total['sweep_offers'] * clients != render['expected_renders']
                or total['offer_to_render_p95_upper_ms'] != render['p95_upper_ms']):
            raise ValueError('observer and ledger differ')
        status = 'partial' if 'unattributed' in phases else 'measured'
        return dict(status=status, windows=windows, untimed_operations=untimed,
                    phases={k: v.report() for k, v in phases.items()},
                    during_by_window={k: v.report() for k, v in concurrent.items()})
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, OverflowError, RuntimeError):
        return dict(status='unmeasured', reason='missing_or_inconsistent_timing_evidence')
