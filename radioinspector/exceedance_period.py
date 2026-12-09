"""What a period of a session archive shows above a line every sweep is read against; never a name for a source.

Two calculations read the sweeps of a period against a line: the relative
threshold, where the line of every sweep is the rolling median of its own
neighbours with a margin, and the mask by table, where the line of every sweep
is the mask of the operator. Over the period both count the same things, and
this module holds that count: the runs of a constant grid, the samples above
the line per bin with the time of the first and the last and the greatest
rise, the regions of neighbouring bins that rose together in one sweep, and
the greatest rise of the period. It also lays the text of a period: the words
that name the line, the rise and what a level stands under are given by the
calculation that uses the module, and so are what the line is and what no
conclusion over it establishes. Who is on the air is not among the things an
archive of levels says.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import heapq

from .archive_baseline import IN_BINS, RUNS, VARIANTS, _check_owner, _settings
from .archive_reader import _UtcClock
from .period_conclusion import _conditions
from .report_text import BINS, SAMPLES, SWEEPS, decimal_text, frequency_text, is_one, plural, shown
from .sweep_settings import SettingsKeyCache

MAX_KEPT_REGIONS = 1000
ORDER = 'Свипы периода должны идти в порядке времени начала'
# The regions lie inside one sweep: what is not followed from sweep to sweep is said by every such period.
TRACK_TEXT = ('От свипа к свипу сигнал не прослеживается: время на частоте и скачки частоты не моделировались, '
              'область превышения собирается внутри одного свипа.')
REGION = ('область', 'области', 'областей')


def _exact(value: float) -> float:
    """A derived level to six decimal places: interpolation in floating point gives 1.2000000000000028 for 1.2."""
    return round(value, 6)


class Run:
    """One run of a constant grid: every bin against the line of its own sweep."""

    def __init__(self, item: dict, started_us: int) -> None:
        self.grid = list(item['frequencies_hz'])
        self.started_at = item['interval']['started_at']
        self.started_us = started_us
        self.first_id = item['id']
        self.sweeps = 0
        self.ended_at = ''
        self.ended_us = 0
        self.last_id = ''
        self.settings: set = set()
        # The least and the greatest level of the line in the run: the line is not one number for the whole grid.
        self.low: float | None = None
        self.high: float | None = None
        points = len(self.grid)
        self.counts = [0] * points
        self.excess: list = [None] * points
        self.sweep_ids = [''] * points
        self.first_at: list = [None] * points
        self.last_at: list = [None] * points
        self.exceeding = 0
        self.regions = 0

    def add(self, item: dict, ended_us: int, result: dict, settings_cache: SettingsKeyCache) -> None:
        """Count one sweep against the line of its own sweep."""
        started, identifier = item['interval']['started_at'], item['id']
        bounds = result.get('_threshold_bounds')
        if bounds is not None:
            low, high = bounds
        else:
            low, high = _exact(min(result['threshold_levels'])), _exact(max(result['threshold_levels']))
        self.low = low if self.low is None else min(self.low, low)
        self.high = high if self.high is None else max(self.high, high)
        if result['exceedance_points']:
            excess_levels = result['excess_levels']
            counts = self.counts
            excess_arr = self.excess
            sweep_ids = self.sweep_ids
            first_at = self.first_at
            last_at = self.last_at
            if bounds is not None:
                for region in result['regions']:
                    for offset in range(region['start_index'], region['end_index'] + 1):
                        excess = _exact(excess_levels[offset])
                        counts[offset] += 1
                        if excess_arr[offset] is None or excess > excess_arr[offset]:
                            excess_arr[offset], sweep_ids[offset] = excess, identifier
                        if first_at[offset] is None:
                            first_at[offset] = started
                        last_at[offset] = started
            else:
                for offset, raw in enumerate(excess_levels):
                    # Whether a level is above the line is decided by the core; only the stored rise is rounded.
                    if raw <= 0:
                        continue
                    excess = _exact(raw)
                    counts[offset] += 1
                    # The first sweep of the record among equals keeps the greatest excess.
                    if excess_arr[offset] is None or excess > excess_arr[offset]:
                        excess_arr[offset], sweep_ids[offset] = excess, identifier
                    if first_at[offset] is None:
                        first_at[offset] = started
                    last_at[offset] = started
        self.exceeding += result['exceedance_points']
        self.regions += result['region_count']
        settings_key = result.get('_settings_key')
        if settings_key is None:
            settings_key = _settings(item, settings_cache)
        self.settings.add(settings_key)
        self.sweeps += 1
        if self.sweeps == 1 or ended_us >= self.ended_us:
            self.ended_us = ended_us
            self.ended_at = item['interval']['ended_at']
        self.last_id = identifier

    def result(self) -> dict:
        ranked = sorted((offset for offset in range(len(self.grid)) if self.counts[offset]),
                        key=lambda offset: (-self.counts[offset], offset))
        return {
            'started_at': self.started_at, 'ended_at': self.ended_at,
            'duration_seconds': (self.ended_us - self.started_us) / 1_000_000,
            'first_sweep_id': self.first_id, 'last_sweep_id': self.last_id,
            'min_hz': self.grid[0], 'max_hz': self.grid[-1], 'points': len(self.grid), 'sweeps': self.sweeps,
            'settings_variants': len(self.settings),
            'threshold': {'min_dbm': self.low, 'max_dbm': self.high},
            'registered': {'exceeding_samples': self.exceeding, 'samples': self.sweeps * len(self.grid),
                           'bins_with_exceedance': len(ranked), 'regions': self.regions},
            'bins': [{
                'offset': offset, 'frequency_hz': self.grid[offset], 'exceeding': self.counts[offset],
                'samples': self.sweeps, 'max_excess_db': self.excess[offset], 'sweep_id': self.sweep_ids[offset],
                'first_at': self.first_at[offset], 'last_at': self.last_at[offset],
            } for offset in ranked],
        }


class Builder:
    """Consumes the period sweep by sweep and keeps of every run and of the widest regions what the result needs."""

    def __init__(self, calculate, kept: int = MAX_KEPT_REGIONS) -> None:
        """``calculate`` is the calculation of the core over one sweep of the archive, called as a sweep comes."""
        self.calculate = calculate
        self.kept = kept
        self.clock = _UtcClock()
        self.settings_cache = SettingsKeyCache()
        self.first = None
        self.last = None
        self.max_ended_us = 0
        self.max_ended_at = ''
        self.total = 0
        self.record = hashlib.sha256()
        self.runs: list = []
        self.run = None
        # The widest ``kept`` regions of the period as a heap of (points, minus the ordinal, region, ordinal).
        self.widest: list = []
        self.count = 0
        self.points = 0
        self.peak = None
        self._order = None

    def close(self) -> None:
        if self.run is not None:
            self.runs.append(self.run)
            self.run = None

    def keep(self, result: dict, item: dict, run: int) -> None:
        """Keep the regions of one sweep: the widest of the period, and the first of the record with the greatest rise."""
        for region in result['regions']:
            entry = {'sweep_id': item['id'], 'started_at': item['interval']['started_at'],
                     'from_hz': region['start_frequency_hz'], 'to_hz': region['end_frequency_hz'],
                     'offset_from': region['start_index'], 'offset_to': region['end_index'],
                     'points': region['points'], 'peak_hz': region['peak_frequency_hz'],
                     'peak_excess_db': _exact(region['peak_excess_db']), 'run': run}
            self.count += 1
            self.points += entry['points']
            if self.peak is None or entry['peak_excess_db'] > self.peak['peak_excess_db']:
                self.peak = entry
            # The heap gives up the narrowest first and, among equally narrow, the later by the record.
            heapq.heappush(self.widest, (entry['points'], -self.count, entry))
            if len(self.widest) > self.kept:
                heapq.heappop(self.widest)

    def add(self, item: dict) -> None:
        interval = item['interval']
        started_us, _ = self.clock.parse(interval['started_at'])
        ended_us, _ = self.clock.parse(interval['ended_at'])
        order = (started_us, item['id'].encode('utf-8'))
        if self._order is not None and order <= self._order:
            raise ValueError(ORDER)
        if self.first is None:
            self.first = item
            self.max_ended_us = ended_us
            self.max_ended_at = interval['ended_at']
        else:
            _check_owner(item, self.first)
            if ended_us >= self.max_ended_us:
                self.max_ended_us = ended_us
                self.max_ended_at = interval['ended_at']
        # A run lasts as long as the grid stays the same.
        if self.run is None or item['frequencies_hz'] != self.run.grid:
            self.close()
            self.run = Run(item, started_us)
        result = self.calculate(item)
        self.run.add(item, ended_us, result, self.settings_cache)
        if result['region_count']:
            self.keep(result, item, len(self.runs) + 1)
        self._order, self.last = order, item
        self.record.update(item['sha256'])
        self.total += 1

    def found(self, start, until, boundary, no_sweeps: str) -> dict:
        """Return what the period registered: the conditions, the runs, the totals, the regions and the peak.

        ``no_sweeps`` is the refusal of the calculation for a period without sweeps.
        """
        self.close()
        if self.first is None:
            raise ValueError(no_sweeps)
        conditions = _conditions(self.first, self.last, self.total, self.runs, start, until, boundary,
                                 ended_at=self.max_ended_at)
        runs = [run.result() for run in self.runs]
        registered = {
            'exceeding_samples': sum(run['registered']['exceeding_samples'] for run in runs),
            'samples': sum(run['registered']['samples'] for run in runs),
            'bins_with_exceedance': sum(run['registered']['bins_with_exceedance'] for run in runs),
            'regions': self.count, 'region_points': self.points,
        }
        # The widest first; among equals the earlier by the record.
        kept = sorted(self.widest, key=lambda kept: (-kept[0], -kept[1]))
        return {
            'conditions': conditions, 'runs': runs, 'registered': registered,
            'regions': {'count': self.count, 'kept': len(kept), 'list': [entry for _, _, entry in kept]},
            'peak': None if self.peak is None else dict(self.peak),
            'record_sha256': self.record.hexdigest(),
        }


@dataclass(frozen=True)
class Voice:
    """The words by which the text of a calculation names its line, its rise and what a level stands under."""

    line: str          # how the head of a run names the line: «Порог по свипам участка», «Линия маски в участке»
    phrase: str        # how a count of the text opens: «По относительному порогу», «Выше маски»
    under: str         # what a level stands under: «порога своего свипа», «линии маски»
    rise: str          # the rise of one region: «запас», «превышение»
    most: str          # the greatest rise in a bin or a region: «наибольший запас», «наибольшее превышение»
    most_period: str   # the greatest rise of the period: «Наибольший запас за период», «Наибольшее превышение за период»
    regions: str       # the title of the list of regions: «Области превышения», «Области выше маски»
    lost: str          # what a period without a rise could not show, after «Это не означает отсутствия устройств: »


def bin_text(entry: dict, voice: Voice) -> str:
    """A bin of a run by frequency: how many of its samples rose above the line, and the greatest rise."""
    return (f"{frequency_text(entry['frequency_hz'])} — {entry['exceeding']} из {entry['samples']} ({voice.most} "
            f"{decimal_text(entry['max_excess_db'])} dB)")


def span(entry: dict) -> str:
    """A region by frequency: its band, or its one frequency."""
    return (f"с {frequency_text(entry['from_hz'])} по {frequency_text(entry['to_hz'])}" if entry['points'] > 1
            else frequency_text(entry['from_hz']))


def region_text(entry: dict, voice: Voice) -> str:
    """A region of one sweep: its band, its bins and its rise."""
    if entry['points'] == 1:
        return (f"- свип {shown(entry['sweep_id'])}, участок {entry['run']}: {span(entry)}, 1 частотный отсчёт, "
                f"{voice.rise} {decimal_text(entry['peak_excess_db'])} dB.")
    return (f"- свип {shown(entry['sweep_id'])}, участок {entry['run']}: {span(entry)}, "
            f"{plural(entry['points'], *BINS)}, {voice.most} {decimal_text(entry['peak_excess_db'])} dB на "
            f"частоте {frequency_text(entry['peak_hz'])}.")


def run_lines(number: int, run: dict, voice: Voice, bins_shown: int) -> list:
    """The lines of one run: its head with the line of its sweeps, and what was registered against it."""
    variants = run['settings_variants']
    settings = 'одинаковы в участке' if variants == 1 else f'различаются: {plural(variants, *VARIANTS)}'
    low, high = run['threshold']['min_dbm'], run['threshold']['max_dbm']
    # The line of a run is a line; where it never moved, it is one number.
    line = f'{decimal_text(low)} dBm' if low == high else f'от {decimal_text(low)} до {decimal_text(high)} dBm'
    head = (f"Участок {number}: с {run['started_at']} по {run['ended_at']}, "
            f"{decimal_text(run['duration_seconds'])} с; диапазон {frequency_text(run['min_hz'])}–"
            f"{frequency_text(run['max_hz'])}, {plural(run['points'], *BINS)}, {plural(run['sweeps'], *SWEEPS)}; "
            f"настройки свипа {settings}. {voice.line} — {line}.")
    registered = run['registered']
    exceeding, total = registered['exceeding_samples'], registered['samples']
    scale = f"{plural(run['sweeps'], *SWEEPS)} × {plural(run['points'], *BINS)}"
    if not exceeding:
        return [head, f"{voice.phrase} превышений не зарегистрировано: все {plural(total, *SAMPLES)} ({scale}) "
                      f'не выше {voice.under}. Это не означает отсутствия устройств.']
    listed = '; '.join(bin_text(entry, voice) for entry in run['bins'][:bins_shown])
    more = '; полный список — в артефакте (--json)' if registered['bins_with_exceedance'] > bins_shown else ''
    return [head, f"{voice.phrase} {'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} "
                  f"{plural(exceeding, *SAMPLES)} из {total} ({scale}) — в "
                  f"{plural(registered['bins_with_exceedance'], *IN_BINS)} из {run['points']}, "
                  f"{plural(registered['regions'], *REGION)}: {listed}{more}."]


def regions_lines(relative: dict, voice: Voice, regions_shown: int) -> list:
    """The title of the list of regions with the widest of them, and a line about those not listed."""
    regions = relative['regions']
    if not regions['count']:
        return []
    listed = regions['list'][:regions_shown]
    lines = [f"{voice.regions} ({plural(regions['count'], *REGION)}, "
             f"{plural(relative['registered']['region_points'], *SAMPLES)}), широкими первыми.",
             *(region_text(entry, voice) for entry in listed)]
    if regions['count'] > len(listed):
        lines.append(f"Ещё {plural(regions['count'] - len(listed), *REGION)} не показаны; в артефакте (--json) — "
                     f"{plural(regions['kept'], *REGION)} широких.")
    return [*lines, '']


def total_text(relative: dict, voice: Voice) -> str:
    """The line of totals: what the period registered against the line, and the greatest rise of it."""
    registered = relative['registered']
    exceeding, total = registered['exceeding_samples'], registered['samples']
    places = sum(run['points'] for run in relative['runs'])
    if not exceeding:
        return (f"Зарегистрированное за период. {voice.phrase} превышений не зарегистрировано: все "
                f"{plural(total, *SAMPLES)} не выше {voice.under}. Это не означает отсутствия устройств: "
                f"{voice.lost}.")
    peak = relative['peak']
    band = f" ({span(peak)})" if peak['points'] > 1 else ''
    return (f"Зарегистрированное за период. {voice.phrase} "
            f"{'зарегистрирован' if is_one(exceeding) else 'зарегистрировано'} {plural(exceeding, *SAMPLES)} из "
            f"{total} — в {plural(registered['bins_with_exceedance'], *IN_BINS)} из {places}, "
            f"{plural(registered['regions'], *REGION)}. {voice.most_period}: "
            f"{decimal_text(peak['peak_excess_db'])} dB в свипе {shown(peak['sweep_id'])} на частоте "
            f"{frequency_text(peak['peak_hz'])}{band}, участок {peak['run']}.")


def render(relative: dict, voice: Voice, title: str, description: str, conditions: str, shown: tuple) -> str:
    """Return the period as Russian text for a report; ``shown`` is how many runs, bins and regions are described.

    Every number of the text is in the result. What the period does not
    establish is the last part.
    """
    runs = relative['runs']
    runs_shown, bins_shown, regions_shown = shown
    hidden = len(runs) - runs_shown
    return '\n'.join([
        title,
        '',
        description,
        '',
        conditions,
        '',
        *(line for number, run in enumerate(runs[:runs_shown], start=1)
          for line in (*run_lines(number, run, voice, bins_shown), '')),
        *((f"Ещё {plural(hidden, *RUNS)} не показаны; их данные — в артефакте (--json).", '') if hidden > 0 else ()),
        *regions_lines(relative, voice, regions_shown),
        total_text(relative, voice),
        '',
        'Что этим не доказано.',
        *(f"- {entry['text']}" for entry in relative['not_established']),
        '',
    ])
