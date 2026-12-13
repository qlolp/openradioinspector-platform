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
    if 'finished_monotonic_ns' in receipt:
        start, end = receipt['started_monotonic_ns'], receipt['finished_monotonic_ns']
        clock = 'monotonic'
    else:
        start, end = _wall_ns(receipt['started_at']), _wall_ns(receipt['finished_at'])
        clock = 'unix_wall'
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise ValueError('incomplete window')
    return dict(clock=clock, start_ns=start, end_ns=end)


class _Phase:
    def __init__(self, clients):
        self.offered = self.late = 0
        self.ack = Histogram()
        self.render = Histogram()
        self.clients = {str(i): Histogram() for i in range(clients)}

    def offer(self, offered, ack):
        self.offered += 1
        if ack is not None:
            self.ack.add((ack - offered) / 1e6)

    def rendered(self, client, elapsed):
        self.clients[client].add(elapsed)
        self.render.add(elapsed)
        self.late += int(elapsed > 250)

    def report(self):
        return dict(sweep_offers=self.offered, accepted_acks=self.ack.count,
                    offer_to_ack_p95_upper_ms=self.ack.report()['p95_upper_ms'],
                    observed_renders=self.render.count, missing_renders=self.offered * len(self.clients) - self.render.count,
                    renders_over_250_ms=self.late, offer_to_render_p95_upper_ms=self.render.report()['p95_upper_ms'],
                    clients={k: dict(observed=v.count, p95_upper_ms=v.report()['p95_upper_ms'])
                             for k, v in self.clients.items()})


def phase_latency(ledger, background, render):
    """Correlate the original verified render pairs without changing the producer's result."""
    try:
        clients = render['clients']
        if type(clients) is not int or not 1 <= clients <= 8 or render['target_ms'] != 250:
            raise ValueError('unexpected observer')
        windows = dict(background=_window(background))
        untimed = []
        for name in ('backup', 'live_export', 'history'):
            receipt = background.get(name)
            if receipt and ('started_at' in receipt or 'started_monotonic_ns' in receipt):
                windows[name] = _window(receipt)
            elif receipt:
                untimed.append(name)
        phases = {key: _Phase(clients) for key in ('all', 'before', 'during', 'after')}
        concurrent = {}
        with closing(sqlite3.connect(ledger.resolve(strict=True).as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            if db.execute('PRAGMA application_id').fetchone() != (0x4f524942,):
                raise ValueError('unexpected ledger')
            rows = db.execute("""SELECT o.id, o.offered_ns, o.offered_wall_ns,
                                     CASE WHEN o.status='accepted' THEN o.acknowledged_ns END,
                                     r.client, r.rendered_wall_ns
                                 FROM offers o LEFT JOIN rendered r ON r.id=o.id
                                 WHERE o.kind='sweep' ORDER BY o.idx, o.id, r.client""")
            previous = None
            for source, offered, wall, ack, client, rendered in rows:
                if not isinstance(source, str) or type(offered) is not int or type(wall) is not int:
                    raise ValueError('invalid sweep timing')
                if source != previous:
                    previous = source
                    times = dict(monotonic=offered, unix_wall=wall)
                    outer = windows['background']
                    instant = times[outer['clock']]
                    slot = 'before' if instant < outer['start_ns'] else 'after' if instant >= outer['end_ns'] else 'during'
                    bins = [phases['all'], phases[slot]]
                    if slot == 'during':
                        active = '+'.join(k for k, v in windows.items() if k != 'background'
                                          and v['start_ns'] <= times[v['clock']] < v['end_ns']) or 'other'
                        if active not in concurrent:
                            concurrent[active] = _Phase(clients)
                        bins.append(concurrent[active])
                    for phase in bins:
                        phase.offer(offered, ack)
                if client is not None:
                    for phase in bins:
                        phase.rendered(client, (rendered - wall) / 1e6)
        total = phases['all'].report()
        if (total['observed_renders'] != render['observed_unique_renders']
                or total['sweep_offers'] * clients != render['expected_renders']
                or total['offer_to_render_p95_upper_ms'] != render['p95_upper_ms']):
            raise ValueError('observer and ledger differ')
        return dict(status='measured', windows=windows, untimed_operations=untimed,
                    phases={k: v.report() for k, v in phases.items()},
                    during_by_window={k: v.report() for k, v in concurrent.items()})
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, OverflowError):
        return dict(status='unmeasured', reason='missing_or_inconsistent_timing_evidence')
