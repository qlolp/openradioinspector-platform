"""Intercept bounds of sequential sweeps and their verified export: synthetic data only, no hardware."""
import copy
import csv
import hashlib
import io
import itertools
import json
import random
import tempfile
import unittest
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from radioinspector import occupancy_export
from radioinspector.contracts import CONTRACT_NAME, CONTRACT_VERSION, Sweep, to_primitive
from radioinspector.intercept_export import (
    FORMAT, MAX_CSV_BYTES, OCCUPANCY_FORMAT, export_csv, export_json, load_window, main, parse_durations,
)
from radioinspector.occupancy_export import MAX_ARTIFACT_BYTES, MAX_MESSAGE_CHARS
from radioinspector.sweep_context import calculate_sweep_context
from radioinspector.sweep_intercept import (
    MAX_INTERCEPT_DURATIONS, MAX_INTERCEPT_DURATION_SECONDS, MODELS, summarize_intercept, validate_intercept_request,
)
from radioinspector.sweep_occupancy import summarize_occupancy


FIXTURES = Path(__file__).parent / "fixtures"
BASE = datetime(2026, 11, 8, tzinfo=timezone.utc)
GRID = [100_000_000, 100_100_000, 100_200_000]
# (start, end) milliseconds after BASE and the dBm levels of each sweep: the hand-calculated window.
MODEL_WINDOW = [(0, 500), (2000, 2250), (3000, 4000), (6000, 6500)]
MODEL_LEVELS = [[-85.5, -72.25, -90.0], [-84.0, -73.5, -91.25], [-86.25, -71.0, -89.5], [-85.0, -72.5, -90.75]]
DURATIONS = [0.125, 1, 2.5, 5]
MANUAL = {
    "lower": [0, 1.25 / 6, 5 / 6, 1],
    "sequential": [0.375 / 6, 0.5, 5.5 / 6, 1],
    "upper": [2.125 / 6, 0.75, 1, 1],
}
CSV_HEADER = [
    "format_version", "artifact_sha256", "session_id_json", "stream_id_json", "anchor_id_json", "source_ids_json",
    "started_at_utc", "ended_at_utc", "complete", "missing_before", "missing_after", "cycle_count",
    "cycle_time_seconds", "covered_time_seconds", "covered_fraction", "revisit_min_seconds",
    "revisit_median_seconds", "revisit_max_seconds", "blind_median_seconds", "blind_max_seconds",
    "guaranteed_lower_seconds", "guaranteed_sequential_seconds", "guaranteed_upper_seconds", "duration_seconds",
    *MODELS, "detection_probability",
]
UNKNOWN_CELLS = [
    "covered_fraction", "revisit_min_seconds", "revisit_median_seconds", "revisit_max_seconds",
    "blind_median_seconds", "blind_max_seconds", "guaranteed_lower_seconds", "guaranteed_sequential_seconds",
    "guaranteed_upper_seconds", *MODELS, "detection_probability",
]


def window(specs, anchor=0, before=None, after=None, levels=None, tick=timedelta(milliseconds=1)):
    """Snapshot of sweeps recorded (start, end) ticks after BASE; ``anchor`` is the index of the anchor sweep."""
    sweeps = []
    for number, (start, end) in enumerate(specs, start=1):
        sweeps.append(Sweep.from_dict({
            "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
            "interval": {"started_at": to_primitive(BASE + start * tick),
                         "ended_at": to_primitive(BASE + end * tick)},
            "frequencies_hz": GRID,
            "levels": list(levels[number - 1] if levels else [-85.5, -72.25, -90.0]),
            "level_unit": "dBm", "settings": {"rbw_hz": 10_000, "sequence": number},
        }))
    before = anchor if before is None else before
    after = len(sweeps) - anchor - 1 if after is None else after
    return calculate_sweep_context("session", sweeps[anchor], sweeps[:anchor], sweeps[anchor + 1:],
                                   before=before, after=after)


LARGE_WINDOWS = {}


def large_window_bytes(points, sweeps=8):
    """Compact occupancy artifact of ``sweeps`` sweeps of ``points`` bins 1 s apart, built once per size.

    With 16384 × 8 = 131072 points it is the largest window the core accepts.
    """
    if points not in LARGE_WINDOWS:
        grid = [100_000_000 + index for index in range(points)]
        built = []
        for number in range(sweeps):
            built.append(Sweep.from_dict({
                "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
                "interval": {"started_at": to_primitive(BASE + timedelta(seconds=number)),
                             "ended_at": to_primitive(BASE + timedelta(seconds=number, milliseconds=1))},
                "frequencies_hz": grid, "levels": [-100.0 + 0.5 * (index % 7) for index in range(points)],
                "level_unit": "dBm", "settings": {"rbw_hz": 10_000, "sequence": number},
            }))
        data = calculate_sweep_context("session", built[0], [], built[1:], before=0, after=sweeps - 1)
        data["occupancy"] = summarize_occupancy(data, -97.0)
        LARGE_WINDOWS[points] = json.dumps({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data},
                                           ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return LARGE_WINDOWS[points]


def model_context():
    return window(MODEL_WINDOW, anchor=2, levels=MODEL_LEVELS)


def recorded(context, durations=DURATIONS):
    """A window with its durations and estimates, as ``load_window`` returns it."""
    ordered = sorted(float(value) for value in durations)
    return dict(context, durations_seconds=ordered, intercept=summarize_intercept(context, ordered))


def seconds(ticks):
    return [tick / 1000 for tick in ticks]


def fixture_envelope():
    return json.loads((FIXTURES / "sweep-intercept-v1.json").read_text(encoding="utf-8"))


def occupancy_artifact():
    data = json.loads((FIXTURES / "sweep-occupancy-v1.json").read_text(encoding="utf-8"))["data"]
    return {"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data}


def intercept_artifact(data):
    return {"format": FORMAT, "format_version": 1, "data": data}


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def csv_rows(raw, durations=None):
    return list(csv.DictReader(io.StringIO(export_csv(raw, durations), newline="")))


def estimates(summary):
    return [[row[model] for model in MODELS] for row in summary["intercept"]]


def visible_share(specs, samples, duration, step=1):
    """Share of start moments inside the cycles whose transmission is seen by a bin sample.

    ``specs`` are (start, end) millisecond ticks, ``samples`` the tick of one bin sample per sweep
    and ``duration`` the transmission length in ticks; every ``step``-th start moment is checked.
    A transmission that starts at ``start`` is seen when a sample falls into [start, start + duration).
    The cycles run from the first sweep start to the last one: the span the estimates are weighted over.
    """
    samples = sorted(samples)
    first, last = specs[0][0], specs[-1][0]
    seen = 0
    for start in range(first, last, step):
        index = bisect_left(samples, start)
        seen += index < len(samples) and samples[index] < start + duration
    return seen / len(range(first, last, step))


def random_window(rng):
    """2–7 sweeps in millisecond ticks: revisits of 40–600 ms and short or long sweeps, so they often overlap."""
    specs, start = [], 0
    for _ in range(rng.randint(2, 7)):
        specs.append((start, start + rng.choice([rng.randint(0, 80), rng.randint(250, 900)])))
        start += rng.randint(40, 600)
    return specs


def listening_ticks(specs):
    """Every tick at which some sweep is still running: the upper model listens to the bin all sweep long."""
    return [tick for start, end in specs for tick in range(start, end + 1)]


def leaves(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, path + (index,))
    else:
        yield path, value


def containers(value, path=()):
    if isinstance(value, dict):
        yield path, "dict", value
        for key, item in value.items():
            yield from containers(item, path + (key,))
    elif isinstance(value, list):
        yield path, "list", value
        for index, item in enumerate(value):
            yield from containers(item, path + (index,))


def at(value, path):
    for key in path:
        value = value[key]
    return value


def replace(value, path, replacement):
    container = at(value, path[:-1])
    container[path[-1]] = replacement


def other_leaf(value):
    """A different value of the same kind; numbers stay numbers, text stays text."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, float):
        return value * 1.5 + 0.125
    return value + "x"


def self_consistent_sources(data):
    """Recorded values that no estimate depends on.

    Nothing recorded is a function of them, so a consistent edit of one of them cannot be told from
    the original: the artifact is a consistency check, not a proof that the sources are genuine.
    """
    paths = {("session_id",), ("stream_id",)}
    paths.update(("frequencies_hz", index) for index in range(len(data["frequencies_hz"])))
    for index, item in enumerate(data["items"]):
        paths.update(("items", index, "levels", level) for level in range(len(item["levels"])))
        paths.add(("items", index, "settings", "sequence"))
        if item["id"] != data["anchor_id"]:
            paths.add(("items", index, "id"))
    return paths


class EstimateChecks:
    """Compares [lower, sequential, upper] rows with hand-computed ones."""

    def assert_estimates(self, summary, expected):
        rows = estimates(summary)
        self.assertEqual(len(rows), len(expected))
        for row, wanted, recorded_row in zip(rows, expected, summary["intercept"]):
            for model, value, target in zip(MODELS, row, wanted):
                self.assertAlmostEqual(value, target, places=15, msg=f"{model} at {recorded_row['seconds']} s")


class InterceptBoundsTests(EstimateChecks, unittest.TestCase):
    def test_manual_window_cycles_bounds_and_guarantees(self):
        summary = summarize_intercept(model_context(), DURATIONS)
        self.assertEqual(summary["method"], "periodic_scan_bounds")
        self.assertEqual(summary["durations_seconds"], [0.125, 1.0, 2.5, 5.0])
        # Cycles: revisits 2, 1, 3 s; listening 0.5, 0.25, 1.0 s; blind 1.5, 0.75, 2.0 s.
        self.assertEqual(summary["cycle_count"], 3)
        self.assertEqual(summary["cycle_time_seconds"], 6.0)
        self.assertEqual(summary["covered_time_seconds"], 1.75)
        self.assertAlmostEqual(summary["covered_fraction"], 1.75 / 6, places=15)
        self.assertEqual(summary["revisit_seconds"], {"min": 1.0, "median": 2.0, "max": 3.0})
        self.assertEqual(summary["covered_cycle_seconds"], {"min": 0.25, "median": 0.5, "max": 1.0})
        self.assertEqual(summary["blind_seconds"], {"min": 0.75, "median": 1.5, "max": 2.0})
        self.assertEqual(summary["guaranteed_seconds"], {"lower": 3.5, "sequential": 3.0, "upper": 2.0})
        self.assertIsNone(summary["detection_probability"])
        self.assertEqual([row["seconds"] for row in summary["intercept"]], [0.125, 1.0, 2.5, 5.0])
        self.assert_estimates(summary, list(zip(*MANUAL.values())))
        for low, middle, high in estimates(summary):
            self.assertTrue(0 <= low <= middle <= high <= 1)

    def test_median_of_an_even_number_of_cycles_is_the_mean_of_the_middle_two(self):
        # Cycles of 1.0 and 2.5 s with 0.5 s of sweep time each: blind 0.5 and 2.0 s.
        summary = summarize_intercept(window([(0, 500), (1000, 1500), (3500, 4000)]), [1.0])
        self.assertEqual(summary["revisit_seconds"], {"min": 1.0, "median": 1.75, "max": 2.5})
        self.assertEqual(summary["covered_cycle_seconds"], {"min": 0.5, "median": 0.5, "max": 0.5})
        self.assertEqual(summary["blind_seconds"], {"min": 0.5, "median": 1.25, "max": 2.0})

    def test_longer_transmissions_are_never_seen_less_often(self):
        summary = summarize_intercept(model_context(), seconds(range(250, 4250, 250)))
        self.assertEqual(len(summary["intercept"]), 16)
        for shorter, longer in zip(summary["intercept"], summary["intercept"][1:]):
            for model in MODELS:
                self.assertLessEqual(shorter[model], longer[model], model)

    def test_durations_are_sorted_and_each_row_stands_alone(self):
        given = [5, 2.5, 1, 0.125]
        summary = summarize_intercept(model_context(), given)
        self.assertEqual(given, [5, 2.5, 1, 0.125])
        self.assertEqual(summary, summarize_intercept(model_context(), DURATIONS))
        for row in summary["intercept"]:
            self.assertEqual(summarize_intercept(model_context(), [row["seconds"]])["intercept"], [row])
        self.assertEqual(summarize_intercept(model_context(), [2])["durations_seconds"], [2.0])

    def test_guaranteed_durations_are_intercepted_exactly(self):
        # ``guaranteed_seconds[model]`` is the shortest transmission that model observes from every
        # start moment of every cycle: its estimate is exactly 1.0 there and less below it.
        context = model_context()
        guaranteed = summarize_intercept(context, DURATIONS)["guaranteed_seconds"]
        self.assertEqual(guaranteed, {"lower": 3.5, "sequential": 3.0, "upper": 2.0})
        for model in MODELS:
            for extra in (0, 0.5, 10, 100):
                row = summarize_intercept(context, [guaranteed[model] + extra])["intercept"][0]
                self.assertIs(type(row[model]), float)
                self.assertEqual(row[model], 1.0, msg=f"{model} at {row['seconds']} s")
            shorter = summarize_intercept(context, [guaranteed[model] - 0.001])["intercept"][0][model]
            self.assertLess(shorter, 1.0, msg=model)
        # The lower guarantee is the longest one, so all three estimates are exactly 1.0 there...
        self.assertEqual(estimates(summarize_intercept(context, [guaranteed["lower"]])), [[1.0, 1.0, 1.0]])
        # ...while the shorter guarantees only cover their own model and the more optimistic ones.
        self.assert_estimates(summarize_intercept(context, [3.0]), [[5.5 / 6, 1.0, 1.0]])
        self.assert_estimates(summarize_intercept(context, [2.0]), [[4.25 / 6, 5 / 6, 1.0]])

    def test_single_sweep_has_no_cycles(self):
        summary = summarize_intercept(window([(3000, 4000)]), DURATIONS)
        self.assertEqual(summary["cycle_count"], 0)
        self.assertEqual(summary["cycle_time_seconds"], 0)
        self.assertEqual(summary["covered_time_seconds"], 0)
        self.assertIsNone(summary["covered_fraction"])
        self.assertIsNone(summary["detection_probability"])
        for name in ("revisit_seconds", "covered_cycle_seconds", "blind_seconds"):
            self.assertEqual(summary[name], {"min": None, "median": None, "max": None})
        self.assertEqual(summary["guaranteed_seconds"], dict.fromkeys(MODELS))
        for row, duration in zip(summary["intercept"], DURATIONS):
            self.assertEqual(row, {"seconds": duration, "lower": None, "sequential": None, "upper": None})

    def test_empty_window_has_no_cycles(self):
        # No recorded sweep is not an error: the window has no cycles, exactly as a single sweep has none.
        empty = summarize_intercept({"items": []}, DURATIONS)
        self.assertEqual(empty, summarize_intercept(window([(3000, 4000)]), DURATIONS))
        self.assertEqual((empty["cycle_count"], empty["cycle_time_seconds"], empty["covered_time_seconds"]), (0, 0, 0))
        self.assertEqual(empty["guaranteed_seconds"], dict.fromkeys(MODELS))
        for row, duration in zip(empty["intercept"], DURATIONS):
            self.assertEqual(row, {"seconds": duration, "lower": None, "sequential": None, "upper": None})

    def test_identical_timestamps_have_zero_cycle_time(self):
        summary = summarize_intercept(window([(0, 500), (0, 500), (0, 500)]), DURATIONS)
        self.assertEqual(summary["cycle_count"], 2)
        self.assertEqual(summary["cycle_time_seconds"], 0)
        self.assertEqual(summary["revisit_seconds"], {"min": 0.0, "median": 0.0, "max": 0.0})
        self.assertIsNone(summary["covered_fraction"])
        self.assertEqual(summary["guaranteed_seconds"], dict.fromkeys(MODELS))
        self.assertIsNone(summary["detection_probability"])
        for row in summary["intercept"]:
            self.assertEqual([row[model] for model in MODELS], [None, None, None])
        # A zero-length cycle among real ones adds nothing and keeps the denominator at the real time.
        mixed = summarize_intercept(window([(0, 500), (0, 500), (2000, 2500)]), [1.0])
        self.assertEqual((mixed["cycle_count"], mixed["cycle_time_seconds"]), (2, 2.0))
        self.assert_estimates(mixed, [[0.25, 0.5, 0.75]])

    def test_fully_overlapping_sweeps_leave_no_blind_time(self):
        # Each sweep is still running when the next one starts, so the band is listened to all the time.
        summary = summarize_intercept(window([(0, 1000), (600, 1600), (1200, 2200)]), DURATIONS)
        self.assertEqual(summary["covered_time_seconds"], 1.2)
        self.assertEqual(summary["covered_fraction"], 1.0)
        # ``covered_cycle_seconds`` is the time under a sweep inside each cycle, 0.6 s here, and
        # not the 1.0 s length of the sweeps.
        self.assertEqual(summary["covered_cycle_seconds"], {"min": 0.6, "median": 0.6, "max": 0.6})
        self.assertEqual(summary["blind_seconds"], {"min": 0.0, "median": 0.0, "max": 0.0})
        self.assertEqual(summary["guaranteed_seconds"]["upper"], 0.0)
        for low, middle, high in estimates(summary):
            self.assertEqual(high, 1.0)
            self.assertTrue(0 <= low <= middle <= 1.0)

    def test_listening_tail_of_an_overlapping_sweep_covers_the_next_cycle(self):
        # Sweep 1 runs until 1.0 s although sweep 2 (0.5–0.75 s) is over and sweep 3 starts at 2.0 s:
        # the listening of sweep 1 covers the first 0.5 s of the second cycle, leaving a 1.0 s gap.
        specs = [(0, 1000), (500, 750), (2000, 2250)]
        summary = summarize_intercept(window(specs), [1.0])
        self.assertEqual(summary["covered_time_seconds"], 1.0)
        self.assertEqual(summary["covered_fraction"], 0.5)
        self.assertEqual(summary["covered_cycle_seconds"], {"min": 0.5, "median": 0.5, "max": 0.5})
        self.assertEqual(summary["blind_seconds"], {"min": 0.0, "median": 0.5, "max": 1.0})
        self.assertEqual(summary["guaranteed_seconds"], {"lower": 1.75, "sequential": 1.5, "upper": 1.0})
        self.assert_estimates(summary, [[0.625, 0.75, 1.0]])
        # Bin samples at 0.9 s (sweep 1), 0.625 s (sweep 2) and 2.0 s (sweep 3) see 1900 of the
        # 2000 start moments: more than the sequential estimate, inside the upper one.
        share = visible_share(specs, [900, 625, 2000], 1000)
        self.assertEqual(share, 0.95)
        self.assertLess(summary["intercept"][0]["sequential"], share)

    def test_sequential_estimate_holds_for_every_delay_that_fits_every_sweep(self):
        # The same delay from the sweep start in every sweep is admissible while the sample stays
        # inside every sweep, that is up to the length of the shortest one. The delay is not
        # recorded, so the estimate has to hold for all of them; the longest one is the worst.
        # Two 100 s sweeps 50 s apart: a 60 s delay puts the samples on 60 and 110 s, after the
        # only cycle, so nothing is seen where 2 × min(50, T)/50 promised 2 % for 1 s and all for 50 s.
        pair = [(0, 100_000), (50_000, 150_000)]
        for transmission, expected in ((1_000, 0.0), (50_000, 0.0), (99_000, 0.98), (100_000, 1.0)):
            summary = summarize_intercept(window(pair), seconds([transmission]))
            self.assertEqual(summary["intercept"][0]["sequential"], expected, transmission)
            # The grid of start moments counts the uncovered first second of a 99 s transmission
            # and the single moment a full 100 s before the first sample.
            self.assertAlmostEqual(visible_share(pair, [100_000, 150_000], transmission), expected,
                                   delta=1.5 / 50_000, msg=transmission)
        # A delay of 60 s sees more than the estimate, four fifths of a 50 s transmission, and
        # the former estimate of 1.0 none the less claimed all of it.
        self.assertEqual(visible_share(pair, [60_000, 110_000], 50_000), 0.79998)
        self.assertEqual(summarize_intercept(window(pair), [50.0])["intercept"][0]["sequential"], 0.0)
        self.assertEqual(summarize_intercept(window(pair), [1.0])["guaranteed_seconds"]["sequential"], 100.0)
        # 60 s sweeps starting 50 and 55 s after the first one: the latest fitting delay puts the
        # samples on 60, 110 and 115 s, so 50 s transmissions are seen from the last 45 of the 55 s.
        overlap = [(0, 60_000), (50_000, 110_000), (55_000, 115_000)]
        summary = summarize_intercept(window(overlap), seconds([1_000, 50_000]))
        self.assertEqual([row["sequential"] for row in summary["intercept"]], [0.0, 45 / 55])
        self.assertEqual(summary["guaranteed_seconds"]["sequential"], 60.0)
        self.assertAlmostEqual(visible_share(overlap, [60_000, 110_000, 115_000], 50_000), 45 / 55, delta=1.5 / 55_000)
        # A short closing sweep between two long ones: a 0.5 s transmission is seen in one of the
        # 21 half-second slots of the window, not in two.
        short = [(0, 11_500), (10_000, 20_500), (10_500, 12_000)]
        summary = summarize_intercept(window(short), seconds([500]))
        self.assertEqual(summary["intercept"][0]["sequential"], 0.5 / 10.5)
        self.assertEqual(summary["guaranteed_seconds"]["sequential"], 10.0)
        self.assertEqual(visible_share(short, [1_500, 11_500, 12_000], 500), 0.5 / 10.5)

    def test_lower_bound_counts_the_earliest_end_among_the_later_sweeps(self):
        # A sweep that starts later samples no later than its own end. Cycle 0 is closed by a
        # sweep ending at 20 s, but the 1 ms sweep starting at 10.5 s is bound to 10.501 s: every
        # placement sees a 10.501 s transmission from every start moment, where the closing sweep
        # alone made the guarantee 20 s and the estimate of 15 s was 7 / 12.
        specs = [(0, 1_000), (10_000, 20_000), (10_500, 10_501), (12_000, 13_000)]
        summary = summarize_intercept(window(specs), seconds([10_500, 10_501, 15_000]))
        self.assertEqual(summary["guaranteed_seconds"]["lower"], 10.501)
        # min(10, T − 0.501) + min(0.5, T − 0.001) + min(1.5, T − 1) over the 12 s of the cycles.
        self.assertEqual([row["lower"] for row in summary["intercept"]], [11_999 / 12_000, 1.0, 1.0])
        # Every placement of one sample per sweep on a half-second grid sees the guarantee everywhere...
        grids = [sorted({*range(start, end + 1, 500), end}) for start, end in specs]
        for placement in itertools.product(*grids):
            self.assertEqual(visible_share(specs, placement, 10_501, step=10), 1.0, placement)
        # ...and 1 ms less is not seen from the first half second when every sample sits at the
        # latest instant some earlier-ending sweep allows.
        self.assertEqual(visible_share(specs, [0, 20_000, 10_501, 13_000], 10_501), 1.0)
        self.assertLess(visible_share(specs, [0, 20_000, 10_501, 13_000], 10_500), 1.0)

    def test_lower_bound_does_not_depend_on_ids_of_sweeps_with_one_start(self):
        # Sweeps 2 and 3 start at 5 s. Whichever ID sorts first, the 1 ms sweep samples no later
        # than 5.001 s, so 4 s transmissions are seen from all but 1 ms of the 5 s cycle.
        short_first = [(0, 10_000), (5_000, 5_001), (5_000, 8_000)]
        long_first = [(0, 10_000), (5_000, 8_000), (5_000, 5_001)]
        summaries = [summarize_intercept(window(specs), [4.0]) for specs in (short_first, long_first)]
        self.assertEqual(summaries[0], summaries[1])
        for summary in summaries:
            # lower: 4 − 0.001 of the 5 s cycle; sequential: the 1 ms sweep pins the delay to 1 ms.
            self.assert_estimates(summary, [[3_999 / 5_000, 0.8, 1.0]])
            self.assertEqual(summary["guaranteed_seconds"]["lower"], 5.001)

    def test_lower_guarantee_ignores_cycles_of_zero_length(self):
        # Two sweeps with one start time make a cycle without start moments: it cannot hide
        # anything, so its ``revisit + slack`` must not raise the guarantee. In every window but
        # the last the sweep with the greater ID at the shared start is the longer one, and its
        # end used to be reported as the guarantee.
        millisecond, microsecond = timedelta(milliseconds=1), timedelta(microseconds=1)
        windows = [
            # sweeps (0, 10), (5, 5.001), (5, 20) s: 15.0 s was reported
            ([(0, 10_000), (5_000, 5_001), (5_000, 20_000)], millisecond, 5.001),
            # sweeps (0, 100), (500, 501), (500, 3000) ms: 2.5 s was reported
            ([(0, 100), (500, 501), (500, 3000)], millisecond, 0.501),
            # sweeps (0, 1 µs), (1 µs, 54.162 ms), (2 µs, 3 µs), (2 µs, 222.183 ms): 0.222181 s was reported
            ([(0, 1), (1, 54_162), (2, 3), (2, 222_183)], microsecond, 0.000003),
            # three sweeps starting together at 1000 s: 4000 s was reported
            ([(0, 1_000), (1_000_000, 1_000_000), (1_000_000, 1_000_000), (1_000_000, 5_000_000)], millisecond, 1000.0),
            # the first window with the shorter sweep under the greater ID: 5.001 s either way
            ([(0, 10_000), (5_000, 20_000), (5_000, 5_001)], millisecond, 5.001),
        ]
        for specs, tick, guarantee in windows:
            context = window(specs, tick=tick)
            reported = summarize_intercept(context, [1.0])["guaranteed_seconds"]["lower"]
            self.assertEqual(reported, guarantee, specs)
            # The shortest transmission seen from every start moment: exactly 1.0 there...
            self.assertEqual(summarize_intercept(context, [guarantee])["intercept"][0]["lower"], 1.0, specs)
            # ...and strictly less one microsecond below it.
            below = summarize_intercept(context, [guarantee - 0.000001])["intercept"][0]["lower"]
            self.assertLess(below, 1.0, specs)

    def test_guarantees_are_whole_microsecond_values(self):
        # Sums of floats are not exact: 560 + 667 µs came back as 1 465.0000000000002 µs, the
        # guarantee was printed as 0.0014650000000000002 and the estimate at 0.001465 as 0.9999999999999998.
        context = window([(0, 155), (560, 1_227), (1_277, 1_352), (2_193, 2_742)], tick=timedelta(microseconds=1))
        summary = summarize_intercept(context, [1.0])
        self.assertEqual(summary["guaranteed_seconds"], {"lower": 0.001465, "sequential": 0.000916, "upper": 0.000841})
        for model in MODELS:
            guarantee = summary["guaranteed_seconds"][model]
            self.assertEqual(summarize_intercept(context, [guarantee])["intercept"][0][model], 1.0, model)
            below = summarize_intercept(context, [guarantee - 0.000001])["intercept"][0][model]
            self.assertLess(below, 1.0, model)
        # A float next to a whole microsecond is that microsecond: the model guarantee 3.5 s typed
        # as 1.1 + 2.4 is still seen everywhere, while 3.499999 s is not.
        context = model_context()
        self.assertEqual(summarize_intercept(context, [1.1 + 2.4])["intercept"][0], {"seconds": 1.1 + 2.4, "lower": 1.0, "sequential": 1.0, "upper": 1.0})
        self.assertLess(summarize_intercept(context, [3.499999])["intercept"][0]["lower"], 1.0)

    def test_whole_microsecond_tolerance_boundary(self):
        # A float is taken as a whole number of microseconds up to a relative 1e-12 away from it:
        # 3.5 s short by 1e-13 or by half of 1e-12 is the guarantee and reaches exactly 1.0.
        context = model_context()
        guarantee = Fraction(7, 2)
        for relative in (Fraction(1, 10 ** 13), Fraction(1, 2 * 10 ** 12)):
            inside = float(guarantee * (1 - relative))
            self.assertLess(inside, 3.5)
            self.assertEqual(summarize_intercept(context, [inside])["intercept"][0]["lower"], 1.0, relative)
        # Further away the duration is taken as given. Short by 1.5e-12 relative, by 1e-10 or by
        # 1e-10 s it stays below 1.0, although all three are within 1e-6 of the guarantee.
        for outside in (float(guarantee * (1 - Fraction(3, 2 * 10 ** 12))), float(guarantee * (1 - Fraction(1, 10 ** 10))),
                        3.5 - 1e-10):
            self.assertGreater(outside, 3.5 - 1e-6)
            self.assertLess(summarize_intercept(context, [outside])["intercept"][0]["lower"], 1.0, outside)

    def test_durations_finer_than_a_microsecond_keep_their_fraction(self):
        # Intervals are whole microseconds, durations need not be: half a microsecond is added to
        # the listening time of each of the three cycles, and nothing is rounded before the share.
        rows = summarize_intercept(model_context(), [5e-7, 1e-323])["intercept"]
        tiny, half = rows                      # durations come back in ascending order
        self.assertEqual((tiny["seconds"], half["seconds"]), (1e-323, 5e-7))
        self.assertEqual(half["upper"], 1_750_001.5 / 6_000_000)
        self.assertEqual(half["sequential"], 1.5 / 6_000_000)
        self.assertEqual(half["lower"], 0.0)
        # A duration below every resolution still gives the share of a point-like transmission.
        self.assertEqual(tiny["upper"], 1.75 / 6)
        self.assertEqual(tiny["lower"], 0.0)
        self.assertLess(tiny["sequential"], half["sequential"])
        # The share is rounded once from the exact value: 0.4 µs on top of 1 750 001 µs of listening
        # gives 0.2916668666666667, while rounding the microseconds first would give 0.29166686666666664.
        self.assertEqual(summarize_intercept(model_context(), [4e-7])["intercept"][0]["upper"], 0.2916668666666667)

    def test_unordered_or_inverted_intervals_are_rejected(self):
        items = model_context()["items"]
        first = items[0]["interval"]
        inverted = dict(items[0], interval={"started_at": first["ended_at"], "ended_at": first["started_at"]})
        for changed in ({"items": [items[1], items[0], items[2], items[3]]}, {"items": [inverted, *items[1:]]}):
            with self.assertRaises(ValueError):
                summarize_intercept(dict(model_context(), **changed), DURATIONS)


class InterceptEnumerationTests(EstimateChecks, unittest.TestCase):
    def test_random_bin_samples_stay_between_lower_and_upper(self):
        rng = random.Random(20261205)
        checked = inside = open_bounds = 0
        for _ in range(150):
            specs = random_window(rng)
            durations = sorted({rng.randint(1, 1500) for _ in range(3)})
            summary = summarize_intercept(window(specs), seconds(durations))
            self.assertLessEqual(summary["covered_fraction"], 1.0)
            self.assertLessEqual(summary["covered_time_seconds"], summary["cycle_time_seconds"])
            rows = summary["intercept"]
            samples = [start + rng.randint(0, end - start) for start, end in specs]
            tolerance = 1 / (specs[-1][0] - specs[0][0])
            for duration, row in zip(durations, rows):
                share = visible_share(specs, samples, duration)
                self.assertGreaterEqual(share, row["lower"] - tolerance, (specs, samples, duration, "lower"))
                self.assertLessEqual(share, row["upper"] + tolerance, (specs, samples, duration, "upper"))
                self.assertLessEqual(row["lower"], row["sequential"])
                self.assertLessEqual(row["sequential"], row["upper"])
                checked += 1
                inside += row["lower"] < share < row["upper"]
                open_bounds += 0 < row["lower"] < row["upper"] < 1
        # The bounds must be informative: often they do not touch the observed share, and they
        # are regularly narrower than the trivial 0 and 1.
        self.assertGreater(inside, checked // 4)
        self.assertGreater(open_bounds, checked // 10)

    def test_same_bin_delay_in_every_sweep_matches_the_sequential_estimate(self):
        rng = random.Random(20261206)
        separated = 0
        for _ in range(150):
            specs = random_window(rng)
            durations = sorted({rng.randint(1, 1500) for _ in range(3)})
            rows = summarize_intercept(window(specs), seconds(durations))["intercept"]
            starts = [start for start, _end in specs]
            revisits = [later - earlier for earlier, later in zip(starts, starts[1:])]
            # The delay is admissible while the sample stays inside every sweep: up to the length
            # of the shortest one, which in overlapping windows is longer than the last revisit.
            latest = min(end - start for start, end in specs)
            delays = sorted({0, rng.randint(0, latest), latest})
            tolerance = 1 / (specs[-1][0] - specs[0][0])
            for duration, row in zip(durations, rows):
                for delay in delays:
                    # No admissible delay sees less than the estimate... (the grid of start moments
                    # may count one moment less than the continuous length).
                    share = visible_share(specs, [start + delay for start, _end in specs], duration)
                    self.assertGreaterEqual(share, row["sequential"] - tolerance - 1e-12, (specs, delay, duration))
                # ...and the estimate is the share of the longest one.
                share = visible_share(specs, [start + latest for start, _end in specs], duration)
                self.assertAlmostEqual(share, row["sequential"], delta=tolerance + 1e-12, msg=(specs, latest, duration))
            # Without overlaps the samples fall one into each cycle: min(revisit, T) per cycle.
            if (all(end <= next_start for (_start, end), next_start in zip(specs, starts[1:]))
                    and latest <= min(revisits)):
                separated += 1
                total = sum(revisits)
                for duration, row in zip(durations, rows):
                    self.assertAlmostEqual(row["sequential"], sum(min(revisit, duration) for revisit in revisits) / total,
                                           places=15, msg=specs)
        self.assertGreater(separated, 0)

    def test_guaranteed_durations_leave_no_start_moment_unseen(self):
        rng = random.Random(20261207)
        windows_without_overlaps = 0
        for _ in range(120):
            specs = random_window(rng)
            context = window(specs)
            starts = [start for start, _end in specs]
            revisits = [later - earlier for earlier, later in zip(starts, starts[1:])]
            spans = [end - start for start, end in specs]
            summary = summarize_intercept(context, [1.0])
            reported = summary["guaranteed_seconds"]
            guaranteed = {model: round(value * 1000) for model, value in reported.items()}
            # The intervals are whole milliseconds, so are the guarantees: no float noise of summing.
            for model in MODELS:
                self.assertEqual(reported[model], guaranteed[model] / 1000, msg=(specs, model))
            for model in MODELS:
                # At the reported guarantee the estimate is exactly 1.0; a millisecond below it is not.
                at_guarantee = summarize_intercept(context, [reported[model]])["intercept"][0][model]
                self.assertEqual(at_guarantee, 1.0, msg=(specs, model))
                if guaranteed[model] > 0:
                    below = summarize_intercept(context, seconds([guaranteed[model] - 1]))["intercept"][0][model]
                    self.assertLess(below, 1.0, msg=(specs, model))
            # upper: the bin is listened to during every whole sweep. A guarantee of 0 means the
            # listening is continuous, which no single-instant sample can show.
            if guaranteed["upper"] > 0:
                dense = listening_ticks(specs)
                self.assertEqual(visible_share(specs, dense, guaranteed["upper"]), 1.0, msg=specs)
                self.assertLess(visible_share(specs, dense, guaranteed["upper"] - 1), 1.0, msg=specs)
            # sequential: the same delay from the sweep start in every sweep, whichever keeps the
            # sample inside every sweep. At the guarantee all of them see every start moment, and
            # a millisecond less does not suffice for the longest one, the worst case.
            latest = min(spans)
            span = specs[-1][0] - specs[0][0]
            for delay in sorted({0, rng.randint(0, latest), latest}):
                aligned = [start + delay for start, _end in specs]
                # A start moment exactly one transmission before the first sample is unseen on the
                # grid of start moments: a single moment of measure zero.
                self.assertGreaterEqual(visible_share(specs, aligned, guaranteed["sequential"]), 1 - 1 / span,
                                        msg=(specs, delay))
            if guaranteed["sequential"] > 1:
                # Half-millisecond start moments tell a shortfall of one millisecond apart.
                finer = [(2 * start, 2 * end) for start, end in specs]
                aligned = [start + 2 * latest for start, _end in finer]
                self.assertLess(visible_share(finer, aligned, 2 * guaranteed["sequential"] - 2), 1.0, msg=(specs, aligned))
            # lower: wherever the single sample falls inside each sweep, nothing above the guarantee stays unseen.
            for _ in range(3):
                samples = [start + rng.randint(0, end - start) for start, end in specs]
                self.assertEqual(visible_share(specs, samples, guaranteed["lower"] + 1), 1.0, msg=(specs, samples))
            # ...while in a window without overlaps a hostile placement still hides a start moment
            # below it: the samples of all later sweeps sit at their very end, so none helps the
            # cycle whose ``revisit + next sweep duration`` is the guarantee.
            if all(end <= next_start for (_start, end), next_start in zip(specs, starts[1:])):
                windows_without_overlaps += 1
                critical = max(range(len(revisits)), key=lambda cycle: revisits[cycle] + spans[cycle + 1])
                offsets = [span if index > critical else 0 for index, span in enumerate(spans)]
                late = [start + offset for (start, _end), offset in zip(specs, offsets)]
                self.assertLess(visible_share(specs, late, guaranteed["lower"] - 1), 1.0, msg=(specs, late))
        self.assertGreater(windows_without_overlaps, 0)


class InterceptRequestTests(unittest.TestCase):
    def request(self, **changes):
        payload = dict(sweep_id="sweep-3", before=2, after=1, durations_seconds=[5, 0.125, 1, 2.5])
        payload.update(changes)
        return payload

    def test_returns_the_context_request_and_sorted_durations(self):
        context_request = {"sweep_id": "sweep-3", "before": 2, "after": 1}
        self.assertEqual(validate_intercept_request(self.request()), (context_request, [0.125, 1.0, 2.5, 5.0]))
        # Numbers given as integers come back as floats, the type the rows and the artifact record.
        self.assertEqual([type(value) for value in validate_intercept_request(self.request())[1]], [float] * 4)
        edge_cases = ([MAX_INTERCEPT_DURATION_SECONDS], [5e-324],
                      [number + 0.5 for number in range(MAX_INTERCEPT_DURATIONS)], [86400])
        for durations in edge_cases:
            result = validate_intercept_request(self.request(durations_seconds=durations))
            self.assertEqual(result, (context_request, [float(value) for value in sorted(durations)]))
            self.assertEqual([type(value) for value in result[1]], [float] * len(durations))
        identifier = " идентификатор/+😀 "
        self.assertEqual(validate_intercept_request(self.request(sweep_id=identifier, before=0, after=16)),
                         ({"sweep_id": identifier, "before": 0, "after": 16}, [0.125, 1.0, 2.5, 5.0]))

    def test_rejects_invalid_requests(self):
        invalid = [None, [], "sweep-3", True, 5, dict(self.request(), extra=1)]
        invalid += [{key: value for key, value in self.request().items() if key != missing}
                    for missing in self.request()]
        invalid += [self.request(durations_seconds=value) for value in (None, "0.125,1", 5, (), {}, True, [5] * 17)]
        invalid += [self.request(durations_seconds=value) for value in (
            [], [True], [False], ["1"], [None], [[]], [{}], [1, "2"], [float("nan")], [1.0, float("nan")],
            [float("inf")], [float("-inf")], [0], [0.0], [-0.0], [-1], [1, -0.5], [86400.01], [10 ** 400],
            [1.5, 1.5], [1, 1.0], [2, 1, 2.0], [86400.0, 1, 2.5, 5, 0.125, 1],
        )]
        invalid += [self.request(sweep_id=value)
                    for value in ("", " ", "\t\n", 5, None, ["sweep-3"], "x" * 129, "😀" * 129,
                                  "\ud800")]
        invalid += [dict(self.request(), **{field: value}) for field in ("before", "after")
                    for value in (None, True, False, -1, 17, 2.0, "2", [], {}, float("nan"), 10 ** 400)]
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_intercept_request(payload)


class InterceptFixtureTests(EstimateChecks, unittest.TestCase):
    def test_fixture_is_the_model_window_reproduced_by_real_functions(self):
        envelope = fixture_envelope()
        self.assertEqual(list(envelope), ["contract", "contract_version", "data"])
        self.assertEqual((envelope["contract"], envelope["contract_version"]),
                        (CONTRACT_NAME, CONTRACT_VERSION))
        data = envelope["data"]
        context = model_context()
        recorded_context = {key: value for key, value in data.items()
                            if key not in ("durations_seconds", "intercept")}
        self.assertEqual(recorded_context, context)
        self.assertEqual(data["durations_seconds"], [0.125, 1.0, 2.5, 5.0])
        # The recorded estimates are exactly what the core computes from the recorded window.
        self.assertEqual(summarize_intercept(context, data["durations_seconds"]), data["intercept"])
        self.assertEqual(data, recorded(context))
        self.assertEqual(load_window(encode(intercept_artifact(data))), data)

    def test_fixture_matches_the_manual_calculation(self):
        data = fixture_envelope()["data"]
        self.assertEqual([item["interval"]["started_at"] for item in data["items"]],
                         ["2026-11-08T00:00:00Z", "2026-11-08T00:00:02Z",
                          "2026-11-08T00:00:03Z", "2026-11-08T00:00:06Z"])
        self.assertEqual([item["interval"]["ended_at"] for item in data["items"]],
                         ["2026-11-08T00:00:00.500000Z", "2026-11-08T00:00:02.250000Z", "2026-11-08T00:00:04Z",
                          "2026-11-08T00:00:06.500000Z"])
        self.assertEqual((data["frequencies_hz"], data["level_unit"], data["points"]), (GRID, "dBm", 3))
        summary = data["intercept"]
        self.assertEqual(summary["method"], "periodic_scan_bounds")
        self.assertEqual(summary["durations_seconds"], [0.125, 1.0, 2.5, 5.0])
        self.assertEqual((summary["cycle_count"], summary["cycle_time_seconds"], summary["covered_time_seconds"]),
                         (3, 6.0, 1.75))
        self.assertAlmostEqual(summary["covered_fraction"], 1.75 / 6, places=15)
        self.assertEqual(summary["revisit_seconds"], {"min": 1.0, "median": 2.0, "max": 3.0})
        self.assertEqual(summary["covered_cycle_seconds"], {"min": 0.25, "median": 0.5, "max": 1.0})
        self.assertEqual(summary["blind_seconds"], {"min": 0.75, "median": 1.5, "max": 2.0})
        self.assertEqual(summary["guaranteed_seconds"], {"lower": 3.5, "sequential": 3.0, "upper": 2.0})
        self.assertIsNone(summary["detection_probability"])
        self.assertEqual([row["seconds"] for row in summary["intercept"]], [0.125, 1.0, 2.5, 5.0])
        self.assert_estimates(summary, list(zip(*MANUAL.values())))


class InterceptExportTests(unittest.TestCase):
    def setUp(self):
        self.data = fixture_envelope()["data"]
        self.raw = encode(intercept_artifact(self.data))

    def test_csv_from_occupancy_fixture_with_given_durations(self):
        raw = encode(occupancy_artifact())
        text = export_csv(raw, DURATIONS)
        rows = list(csv.DictReader(io.StringIO(text, newline="")))
        self.assertEqual(list(rows[0]), CSV_HEADER)
        # Five 1 µs sweeps 1 s apart: four cycles of 1 s, each with 0.999999 s of blind time.
        self.assertEqual([float(row["duration_seconds"]) for row in rows], DURATIONS)
        for name, expected in (("lower", [0.124999, 0.999999, 1, 1]), ("sequential", [0.125, 1, 1, 1]),
                               ("upper", [0.125001, 1, 1, 1])):
            for row, value in zip(rows, expected):
                self.assertAlmostEqual(float(row[name]), value, places=15, msg=name)
        first = rows[0]
        for name, expected in (("format_version", 1), ("cycle_count", 4), ("cycle_time_seconds", 4.0),
                               ("covered_time_seconds", 4e-6), ("covered_fraction", 1e-6),
                               ("revisit_min_seconds", 1.0), ("revisit_median_seconds", 1.0),
                               ("revisit_max_seconds", 1.0),
                               ("blind_median_seconds", 0.999999), ("blind_max_seconds", 0.999999),
                               ("guaranteed_lower_seconds", 1.000001), ("guaranteed_sequential_seconds", 1.0),
                               ("guaranteed_upper_seconds", 0.999999), ("missing_before", 0), ("missing_after", 0)):
            self.assertEqual(float(first[name]), expected, name)
        self.assertEqual((first["complete"], first["detection_probability"], first["started_at_utc"],
                          first["ended_at_utc"]),
                         ("true", "unknown", "2026-11-08T00:00:01.000001Z", "2026-11-08T00:00:05.000002Z"))
        for row in rows:
            self.assertEqual(row["artifact_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual([json.loads(row[name]) for name in ("session_id_json", "stream_id_json", "anchor_id_json",
                                                                 "source_ids_json")],
                             ["session", "s", "sweep-3", [f"sweep-{number}" for number in range(1, 6)]])
        self.assertEqual((text.count("\r\n"), text.replace("\r\n", "").count("\n")), (len(rows) + 1, 0))

    def test_csv_and_json_from_intercept_fixture(self):
        rows = csv_rows(self.raw)
        summary = self.data["intercept"]
        self.assertEqual([float(row["duration_seconds"]) for row in rows], self.data["durations_seconds"])
        for row, recorded_row in zip(rows, summary["intercept"]):
            for model in MODELS:
                self.assertEqual(float(row[model]), recorded_row[model], model)
            self.assertEqual(row["detection_probability"], "unknown")
        first = rows[0]
        for name in ("cycle_count", "cycle_time_seconds", "covered_time_seconds", "covered_fraction"):
            self.assertEqual(float(first[name]), summary[name], name)
        for model in MODELS:
            self.assertEqual(float(first[f"guaranteed_{model}_seconds"]), summary["guaranteed_seconds"][model], model)
        for name in ("revisit", "blind"):
            for statistic in ("min", "median", "max"):
                if f"{name}_{statistic}_seconds" in first:
                    column = f"{name}_{statistic}_seconds"
                    self.assertEqual(float(first[column]), summary[f"{name}_seconds"][statistic])
        for row in rows:
            self.assertEqual(row["artifact_sha256"], hashlib.sha256(self.raw).hexdigest())
        exported = export_json(self.raw)
        self.assertEqual(json.loads(exported), intercept_artifact(self.data))
        self.assertTrue(exported.endswith(b"\n"))
        self.assertNotIn(b"\r", exported)
        # The exported JSON is itself an accepted intercept artifact with the same recorded estimates.
        self.assertEqual(load_window(exported), self.data)

    def test_occupancy_export_converts_to_a_reloadable_intercept_artifact(self):
        occupancy = encode(occupancy_artifact())
        context = {key: value for key, value in occupancy_artifact()["data"].items() if key != "occupancy"}
        converted = export_json(occupancy, DURATIONS)
        self.assertEqual(json.loads(converted), intercept_artifact(recorded(context, DURATIONS)))
        self.assertEqual(load_window(converted), recorded(context, DURATIONS))
        self.assertEqual(load_window(occupancy, DURATIONS), recorded(context, DURATIONS))
        self.assertEqual(export_json(occupancy, [5, 2.5, 1, 0.125]), converted)
        self.assertEqual(export_csv(occupancy, [5, 1]), export_csv(occupancy, [1, 5]))

    def test_occupancy_export_without_durations_is_rejected(self):
        occupancy = encode(occupancy_artifact())
        for reader in (load_window, export_csv, export_json):
            with self.assertRaisesRegex(ValueError, "длительности передачи"):
                reader(occupancy)
            for durations in ([], [0], [1, 1.0], "1,2", (1, 2), 5, [float("nan")], [86401], [1] * 17):
                with self.subTest(reader=reader.__name__, durations=durations), self.assertRaises(ValueError):
                    reader(occupancy, durations)

    def test_occupancy_sources_are_still_verified_when_bounds_are_exported(self):
        for change in (lambda data: data["items"][0].update(levels=[0, 0, 0]),
                       lambda data: data["occupancy"].update(threshold_dbm=-98),
                       lambda data: data["items"].reverse()):
            artifact = occupancy_artifact()
            change(artifact["data"])
            for reader in (load_window, export_csv, export_json):
                with self.assertRaises(ValueError):
                    reader(encode(artifact), DURATIONS)

    def test_occupancy_edit_passes_unless_it_disagrees_with_the_exceedance_counts(self):
        # The recorded occupancy is compared with the levels, the threshold and the intervals of
        # the same file: the command has no earlier copy of the file. An edit is refused when it
        # leaves the recorded numbers of exceedances wrong, and only then; both commands read the
        # export through one check. The documentation used to promise that any edit of the levels,
        # of their order or of the threshold is refused: these are the cases it has to agree with.
        # The fixture has the levels -99, -98, -97, -96, -95 dBm in its five sweeps and the
        # threshold -97; a level exceeds it when greater.
        def levels(number, values):
            return lambda data: data["items"][number].update(levels=values)

        def across_the_threshold_with_recount(data):
            levels(0, [-96, -99, -99])(data)
            data["occupancy"] = summarize_occupancy(data, -97.0)

        def threshold(value):
            return lambda data: data["occupancy"].update(threshold_dbm=value)

        refused = "Некорректный или несогласованный артефакт занятости"
        # (edit, what the commands answer; None when they accept the file)
        cases = [
            ("level below the threshold, moved within its side", levels(0, [-97.5, -99, -99]), None),
            ("level above the threshold, moved within its side", levels(3, [-96, -90, -96]), None),
            ("three levels below the threshold in one order", levels(0, [-99.5, -98.5, -99]), None),
            ("the same three levels in another order", levels(0, [-99, -98.5, -99.5]), None),
            ("threshold moved into the empty gap between two levels", threshold(-96.5), None),
            ("level moved across the threshold, the occupancy recomputed", across_the_threshold_with_recount, None),
            ("level moved from below the threshold to above it", levels(0, [-96.5, -99, -99]), refused),
            ("level moved from above the threshold to below it", levels(3, [-98, -96, -96]), refused),
            ("level equal to the threshold, moved above it", levels(2, [-96.5, -97, -97]), refused),
            ("threshold moved across a level, upwards", threshold(-96), refused),
            ("threshold moved across a level, downwards", threshold(-98.5), refused),
            ("threshold moved past the level equal to it", threshold(-97.5), refused),
            ("levels swapped across the threshold", levels(0, [-96, -99, -99]), refused),
        ]
        # The readers of the intercept command take the durations as one list, hence the tuple.
        readers = [(occupancy_export.parse_artifact, ()), (occupancy_export.export_csv, ()),
                   (load_window, ([1.0],)), (export_csv, ([1.0],)), (export_json, ([1.0],))]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "window.json", root / "bounds.csv"
            for label, change, expected in cases:
                artifact = occupancy_artifact()
                change(artifact["data"])
                raw = encode(artifact)
                source.write_bytes(raw)
                for reader, arguments in readers:
                    with self.subTest(edit=label, reader=f"{reader.__module__}.{reader.__name__}"):
                        if expected is None:
                            reader(raw, *arguments)
                        else:
                            with self.assertRaises(ValueError) as caught:
                                reader(raw, *arguments)
                            self.assertEqual(str(caught.exception), expected)
                if expected is None:
                    # What gets through is the edited file, not the fixture it was built from.
                    self.assertEqual(occupancy_export.parse_artifact(raw), artifact["data"])
                for command, options in ((occupancy_export.main, []), (main, ["--durations", "1"])):
                    target.unlink(missing_ok=True)
                    with self.subTest(edit=label, command=command.__module__):
                        with patch("sys.stderr", new=io.StringIO()) as errors:
                            code = command([str(source), "--output", str(target), *options])
                        self.assertEqual(code, 0 if expected is None else 2)
                        self.assertEqual(errors.getvalue(), "" if expected is None else f"Ошибка экспорта: {expected}\n")
                        # An accepted file gives a CSV; a refused one leaves no output behind.
                        self.assertEqual(target.exists(), expected is None)
                        target.unlink(missing_ok=True)
                self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_sweeps_with_identical_starts_keep_their_id_order(self):
        specs = [(0, 500), (0, 500), (1000, 1500)]
        data = recorded(window(specs, anchor=1))
        self.assertEqual([item["id"] for item in data["items"]], ["sweep-1", "sweep-2", "sweep-3"])
        self.assertEqual(load_window(encode(intercept_artifact(data))), data)
        swapped = copy.deepcopy(data)
        swapped["items"][0], swapped["items"][1] = swapped["items"][1], swapped["items"][0]
        # Equal start times are ordered by the exact UTF-8 ID, so trading places breaks the order.
        for tampered in (swapped, dict(data, items=data["items"][::-1])):
            with self.assertRaises(ValueError):
                load_window(encode(intercept_artifact(tampered)))
        # The same swap with offsets, anchor and request made consistent is still a window in which
        # the smaller ID follows the greater one: only the recorded order rule rejects it.
        first = recorded(window(specs))
        smaller, greater = first["items"][0], first["items"][1]
        misordered = dict(first, anchor_id=greater["id"],
                          items=[dict(greater, offset=0), dict(smaller, offset=1), first["items"][2]])
        self.assertEqual([item["id"] for item in misordered["items"]], ["sweep-2", "sweep-1", "sweep-3"])
        with self.assertRaises(ValueError):
            load_window(encode(intercept_artifact(misordered)))

    def test_every_recorded_leaf_is_verified(self):
        accepted = set()
        for path, value in leaves(self.data):
            data = copy.deepcopy(self.data)
            replace(data, path, other_leaf(value))
            try:
                load_window(encode(intercept_artifact(data)))
            except ValueError:
                continue
            accepted.add(path)
        # Every other leaf is rejected: the estimates, the durations, the request and the window
        # bookkeeping, and the source intervals, offsets, order and settings that decide compatibility.
        self.assertEqual(accepted, self_consistent_sources(self.data))

    def test_every_structure_change_is_verified(self):
        accepted = set()
        for path, kind, node in list(containers(self.data)):
            changes = []
            if kind == "dict":
                changes += [("delete", path + (key,)) for key in node]
                changes.append(("extra", path))
            else:
                if len(node) > 1:
                    changes.append(("reverse", path))
                changes += [("drop", path), ("duplicate", path)]
            for operation, target in changes:
                data = copy.deepcopy(self.data)
                if operation == "delete":
                    del at(data, target[:-1])[target[-1]]
                else:
                    changed = at(data, target)
                    if operation == "extra":
                        changed["extra"] = 1
                    elif operation == "reverse":
                        changed.reverse()
                    elif operation == "drop":
                        changed.pop()
                    else:
                        changed.append(copy.deepcopy(changed[0]))
                try:
                    load_window(encode(intercept_artifact(data)))
                except ValueError:
                    continue
                accepted.add((operation, target))
        # Only the order of levels inside a sweep and the per-sweep ``sequence`` counter are free:
        # no estimate depends on them (see ``self_consistent_sources``).
        count = len(self.data["items"])
        free = {("reverse", ("items", index, "levels")) for index in range(count)}
        free |= {("delete", ("items", index, "settings", "sequence")) for index in range(count)}
        self.assertEqual(accepted, free)

    def test_changed_sources_and_order_are_rejected(self):
        changes = [
            ("items reversed", lambda data: data["items"].reverse()),
            ("id duplicated", lambda data: data["items"][0].update(id="sweep-2")),
            ("anchor moved", lambda data: data.update(anchor_id="sweep-4")),
            ("offset shifted", lambda data: data["items"][0].update(offset=-1)),
            ("offset is a float", lambda data: data["items"][0].update(offset=-2.0)),
            ("sweep shifted by 1 µs",
             lambda data: data["items"][1]["interval"].update(started_at="2026-11-08T00:00:02.000001Z")),
            ("sweep shortened by 1 µs",
             lambda data: data["items"][2]["interval"].update(ended_at="2026-11-08T00:00:03.999999Z")),
            ("same instant in another spelling",
             lambda data: data["items"][0]["interval"].update(started_at="2026-11-08T03:00:00+03:00")),
            ("interval without a zone",
             lambda data: data["items"][0]["interval"].update(started_at="2026-11-08T00:00:00")),
            ("interval inverted", lambda data: data["items"][0]["interval"].update(ended_at="2026-11-08T00:00:00Z")),
            ("level is a boolean", lambda data: data["items"][0].update(levels=[-85.5, True, -90.0])),
            ("level is text", lambda data: data["items"][0].update(levels=["-85.5", "-72.25", "-90.0"])),
            ("level is a huge integer", lambda data: data["items"][0].update(levels=[-85.5, 10 ** 400, -90.0])),
            ("level missing", lambda data: data["items"][0].update(levels=[-85.5, -72.25])),
            ("settings differ", lambda data: data["items"][0]["settings"].update(rbw_hz=20_000)),
            ("settings removed", lambda data: data["items"][0].pop("settings")),
            ("level unit changed", lambda data: data["items"][0].update(level_unit="dB")),
            ("grid point is a float",
             lambda data: data.update(frequencies_hz=[100_000_000.0, 100_100_000, 100_200_000])),
            ("grid shortened", lambda data: data.update(frequencies_hz=[100_000_000, 100_100_000], points=2)),
            ("points is a float", lambda data: data.update(points=3.0)),
            ("complete is a number", lambda data: data.update(complete=1)),
            ("counts are floats", lambda data: data.update(missing={"before": 0.0, "after": 0.0})),
            ("window marked incomplete", lambda data: data.update(complete=False)),
            ("neighbour reported missing", lambda data: data.update(missing={"before": 1, "after": 0})),
            ("missing counts forged negative",
             lambda data: data.update(requested={"before": 1, "after": 0}, missing={"before": -1, "after": -1},
                                      complete=False)),
            ("request changed", lambda data: data.update(requested={"before": 1, "after": 2})),
            ("order field changed", lambda data: data.update(order="id_then_started_at")),
            ("durations unsorted", lambda data: data.update(durations_seconds=[1.0, 2.5, 5.0, 0.125])),
            ("estimates reordered", lambda data: data["intercept"]["intercept"].reverse()),
            ("estimate dropped", lambda data: data["intercept"].update(intercept=data["intercept"]["intercept"][:-1])),
            ("estimate changed", lambda data: data["intercept"]["intercept"][0].update(upper=0.35)),
            ("method changed", lambda data: data["intercept"].update(method="sample_fraction")),
            ("probability invented", lambda data: data["intercept"].update(detection_probability=0.5)),
            ("cycle time changed", lambda data: data["intercept"].update(cycle_time_seconds=5.0)),
        ]
        for name, change in changes:
            data = copy.deepcopy(self.data)
            change(data)
            with self.subTest(change=name), self.assertRaises(ValueError):
                load_window(encode(intercept_artifact(data)))

    def test_unknown_version_or_format_is_rejected(self):
        envelopes = [dict(intercept_artifact(self.data), format_version=value)
                     for value in (2, 0, -1, True, 1.0, "1", None)]
        envelopes += [dict(intercept_artifact(self.data), format=value)
                      for value in (OCCUPANCY_FORMAT, "", " ", 5, None, FORMAT + "x", FORMAT.upper())]
        envelopes += [{key: value for key, value in intercept_artifact(self.data).items() if key != "data"},
                      dict(intercept_artifact(self.data), extra=1),
                      dict(intercept_artifact(self.data), data=[]),
                      dict(intercept_artifact(self.data), data=None)]
        for envelope in envelopes:
            for reader in (load_window, export_csv, export_json):
                with self.subTest(envelope=envelope, reader=reader.__name__), self.assertRaises(ValueError):
                    reader(encode(envelope))

    def test_strict_json_rejects_ambiguous_or_non_utf8_input(self):
        cases = [
            self.raw[:-1] + b', "format": "x"}',
            self.raw.replace(b'"format_version": 1', b'"format_version": 1, "format_version": 1', 1),
            self.raw.replace(b'"before": 2', b'"before": 2, "before": 2', 1),
            self.raw.replace(b'"detection_probability": null', b'"detection_probability": NaN', 1),
            self.raw.replace(b'"rbw_hz": 10000', b'"rbw_hz": NaN', 1),
            self.raw.replace(b'"detection_probability": null', b'"detection_probability": Infinity', 1),
            self.raw.replace(b'"detection_probability": null', b'"detection_probability": -Infinity', 1),
            b"\xef\xbb\xbf" + self.raw,
            self.raw + b"x", b"", b"[]", b"null", b"{}",
            self.raw.replace(b'"session"', b'"\\ud800"', 1),
            self.raw.replace(b'"rbw_hz": 10000', b'"rbw_hz": 10000, "x": "\\udfff"', 1),
        ]
        for value in cases:
            for reader in (load_window, export_csv, export_json):
                with self.subTest(value=value[:40], reader=reader.__name__), self.assertRaises(ValueError):
                    reader(value)
        # An oversized file is refused by its size alone, with a message of its own.
        for reader in (load_window, export_csv, export_json):
            with self.assertRaisesRegex(ValueError, "превышает 2 100 000 байт"):
                reader(b" " * (MAX_ARTIFACT_BYTES + 1))
        # Damaged UTF-8 is reported to the user in Russian, like every other rejected input.
        damaged = (self.raw[:200] + b"\xff" + self.raw[200:],
                   self.raw.replace(b'"session"', b'"sess\xc3"', 1))
        for value in damaged:
            for reader in (load_window, export_csv, export_json):
                with self.subTest(reader=reader.__name__), self.assertRaisesRegex(ValueError, "[А-Яа-я]"):
                    reader(value)

    def test_estimates_without_cycles_are_written_as_unknown(self):
        single = recorded(window([(3000, 4000)]))
        raw = encode(intercept_artifact(single))
        rows = csv_rows(raw)
        self.assertEqual(len(rows), len(DURATIONS))
        for row in rows:
            self.assertEqual([name for name in CSV_HEADER if row[name] == "unknown"], UNKNOWN_CELLS)
            self.assertEqual([name for name in CSV_HEADER if row[name] == ""], [])
            self.assertEqual((row["cycle_count"], row["cycle_time_seconds"], row["covered_time_seconds"]),
                             ("0", "0", "0"))
        exported = export_json(raw)
        self.assertEqual(json.loads(exported), intercept_artifact(single))
        self.assertIsNone(json.loads(exported)["data"]["intercept"]["intercept"][0]["lower"])
        self.assertEqual(load_window(exported), single)

    def test_csv_size_bound_counts_repeated_provenance_fields(self):
        artifact = occupancy_artifact()
        artifact["data"]["session_id"] = "эфир" * 250_000     # 2 000 000 bytes, repeated in every row
        raw = encode(artifact)
        self.assertLessEqual(len(raw), MAX_ARTIFACT_BYTES)
        eight = export_csv(raw, [number + 0.5 for number in range(8)])
        self.assertGreater(len(eight.encode("utf-8")), MAX_CSV_BYTES * 3 // 4)
        with self.assertRaisesRegex(ValueError, "CSV превышает"):
            export_csv(raw, [number + 0.5 for number in range(16)])

    def test_parse_durations_accepts_only_decimal_numbers(self):
        self.assertEqual(parse_durations("0.125,1,2.5,5"), DURATIONS)
        self.assertEqual(parse_durations("86400"), [86400.0])
        self.assertEqual(parse_durations("1e-3,2.5E2"), [0.001, 250.0])
        for text in ("", " ", "1,", ",1", "1,,2", "1, 2", " 1", "1 ", "1 2", "a", "1a", "a1", "+1", "-1", "1_000",
                     "0x10", "0b1", "1.", ".5", "1٫5", "nan", "NaN", "inf", "-Infinity", "1e", "1e+", "e5", "1e3,",
                     "١", "１２", "²", "𝟙"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_durations(text)

    def test_cli_writes_csv_or_json_and_passes_durations_through(self):
        occupancy = encode(occupancy_artifact())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, occupancy_path = root / "window.json", root / "occupancy.json"
            source.write_bytes(self.raw)
            occupancy_path.write_bytes(occupancy)
            self.assertEqual(main([str(source), "--output", str(root / "bounds.json"), "--json"]), 0)
            self.assertEqual((root / "bounds.json").read_bytes(), export_json(self.raw))
            self.assertEqual(main([str(occupancy_path), "--output", str(root / "bounds.csv"),
                                   "--durations", "5,0.125,1,2.5"]), 0)
            self.assertEqual((root / "bounds.csv").read_bytes(), export_csv(occupancy, DURATIONS).encode("utf-8"))
            self.assertEqual(main([str(occupancy_path), "--output", str(root / "short.json"), "--json",
                                   "--durations", "1e-3"]), 0)
            self.assertEqual((root / "short.json").read_bytes(), export_json(occupancy, [0.001]))
            self.assertEqual(sorted(path.name for path in root.iterdir()),
                             ["bounds.csv", "bounds.json", "occupancy.json", "short.json", "window.json"])

    def test_cli_rejects_unusable_input_without_creating_the_output(self):
        occupancy = encode(occupancy_artifact())
        tampered = intercept_artifact(copy.deepcopy(self.data))
        tampered["data"]["intercept"]["intercept"][0]["lower"] = 0.5
        seventeen = ",".join(str(number) for number in range(1, 18))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            occupancy_path, tampered_path = root / "occupancy.json", root / "tampered.json"
            occupancy_path.write_bytes(occupancy)
            tampered_path.write_bytes(encode(tampered))
            target = root / "rejected.csv"
            attempts = [[str(occupancy_path), "--output", str(target)],
                        [str(tampered_path), "--output", str(target)]]
            attempts += [[str(occupancy_path), "--output", str(target), "--durations", text]
                         for text in ("", "0", "1,1", "nan", "1e400", "-1", "86400.5", "1 ", "1,", seventeen)]
            with patch("sys.stderr", new=io.StringIO()) as errors:
                for arguments in attempts:
                    self.assertEqual(main(arguments), 2, arguments)
                    self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: "), arguments)
                    errors.seek(0)
                    errors.truncate(0)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["occupancy.json", "tampered.json"])

    def test_cli_never_replaces_an_existing_file_and_leaves_no_partial_file(self):
        expected = export_csv(self.raw).encode("utf-8")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "window.json", root / "bounds.csv"
            source.write_bytes(self.raw)
            self.assertEqual(main([str(source), "--output", str(target)]), 0)
            self.assertEqual(target.read_bytes(), expected)
            source.write_bytes(b"{}")
            failing = [
                [str(source), "--output", str(target)],                # the output exists
                [str(source), "--output", str(target), "--json"],       # whatever the output format
                [str(source), "--output", str(root)],                   # the output is a directory
                [str(root / "absent.json"), "--output", str(root / "a.csv")],
                [str(source), "--output", str(root / "absent" / "b.csv")],
                [str(source), "--output", str(root / "c.csv")],         # the input is not an artifact
                [str(root), "--output", str(root / "d.csv")],           # the input is a directory
            ]
            with patch("sys.stderr", new=io.StringIO()) as errors:
                for arguments in failing:
                    self.assertEqual(main(arguments), 2, arguments)
                    self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: "), arguments)
                    errors.seek(0)
                    errors.truncate(0)
            self.assertEqual(target.read_bytes(), expected)
            self.assertEqual(source.read_bytes(), b"{}")
            # A failure after the temporary file exists must not leave it behind either.
            source.write_bytes(self.raw)
            with patch("sys.stderr", new=io.StringIO()):
                for name in ("os.link", "os.fsync"):
                    with patch(f"radioinspector.intercept_export.{name}", side_effect=OSError(name)):
                        self.assertEqual(main([str(source), "--output", str(root / "e.csv")]), 2)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["bounds.csv", "window.json"])

    def test_json_export_refuses_a_result_that_could_not_be_read_back(self):
        # The largest window the core accepts has 131072 points. Compact in the input and indented
        # in the export, it used to leave as a 2.5 MB file that the same command then refused to read.
        big = large_window_bytes(16_384)
        self.assertLessEqual(len(big), MAX_ARTIFACT_BYTES)
        with self.assertRaisesRegex(ValueError, "превышает 2 100 000 байт"):
            export_json(big, [1.0])
        # The CSV of the same window stays small, and a window whose export fits is read back.
        self.assertEqual([row["duration_seconds"] for row in csv_rows(big, [1.0])], ["1.0"])
        fitted = large_window_bytes(13_168)
        exported = export_json(fitted, [1.0])
        self.assertLess(len(exported), MAX_ARTIFACT_BYTES)
        self.assertEqual(load_window(exported), load_window(fitted, [1.0]))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "occupancy.json"
            source.write_bytes(big)
            arguments = [str(source), "--output", str(root / "bounds.json"), "--json", "--durations", "1"]
            with patch("sys.stderr", new=io.StringIO()) as errors:
                self.assertEqual(main(arguments), 2)
            self.assertIn("превышает 2 100 000 байт", errors.getvalue())
            self.assertEqual([path.name for path in root.iterdir()], ["occupancy.json"])

    def test_durations_are_not_accepted_for_an_intercept_artifact(self):
        # The durations are recorded in the artifact next to their estimates. A second set given
        # on the command line would replace nothing, so it is refused instead of being ignored:
        # valid or not, it never reached the estimates before.
        for reader in (load_window, export_csv, export_json):
            with self.subTest(reader=reader.__name__):
                for durations in ([1.0], [1, 2, 3], [0], "1", []):
                    with self.assertRaises(ValueError):
                        reader(self.raw, durations)
                with self.assertRaisesRegex(ValueError, "уже содержит длительности"):
                    reader(self.raw, [1.0])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            source.write_bytes(self.raw)
            seventeen = ",".join(str(number) for number in range(1, 18))
            for text in ("1,2,3", "0", "1,1", "86400.5", "1e400", seventeen, "abc", ""):
                arguments = [str(source), "--output", str(root / "bounds.csv"), "--durations", text]
                with self.subTest(text=text), patch("sys.stderr", new=io.StringIO()) as errors:
                    self.assertEqual(main(arguments), 2)
                    self.assertTrue(errors.getvalue().startswith("Ошибка экспорта: "), errors.getvalue())
            self.assertEqual([path.name for path in root.iterdir()], ["window.json"])
        # The help says which input needs the option and which one refuses it.
        with patch("sys.stdout", new=io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stopped:
                main(["--help"])
        self.assertEqual(stopped.exception.code, 0)
        # The help wraps lines: the wording is checked on one line.
        self.assertIn("--durations DURATIONS длительности передачи в секундах через запятую, 1–16 различных значений; "
                      "нужны для выгрузки занятости, артефакт перехвата их уже содержит",
                      " ".join(out.getvalue().split()))

    def test_every_rejection_is_reported_in_russian(self):
        # The JSON parser and the Python recursion guard report in English. Their texts must not
        # reach the user, neither for broken syntax nor for a structure the core cannot walk through.
        deep = copy.deepcopy(self.data)
        nested = node = {}
        for _ in range(600):
            node["x"] = {}
            node = node["x"]
        deep["items"][0]["settings"]["metadata"] = nested
        settings_as_text = copy.deepcopy(self.data)
        settings_as_text["items"][0]["settings"] = "x"
        occupancy = encode(occupancy_artifact())
        system_text = "Некорректный или несогласованный артефакт окна"
        cases = [
            (self.raw[:-1], None, r"корректным JSON \(строка 1, столбец \d+\)"),
            (self.raw + b"x", None, r"корректным JSON \(строка 1, столбец \d+\)"),
            (b"{oops}", None, r"корректным JSON \(строка 1, столбец \d+\)"),
            (self.raw[:1], None, r"корректным JSON \(строка 1, столбец \d+\)"),
            (self.raw.replace(b'"session"', b'"sess\x01ion"', 1), None, r"корректным JSON \(строка 1, столбец \d+\)"),
            (self.raw.replace(b'"session"', b'"sess\\xion"', 1), None, r"корректным JSON \(строка 1, столбец \d+\)"),
            # An integer literal of 5000 digits is refused by the parser's own limit: no position.
            (self.raw.replace(b'"format_version": 1', b'"format_version": ' + b"1" * 5000, 1), None, r"корректным JSON$"),
            (b"\xef\xbb\xbf" + self.raw, None, r"корректным JSON \(строка 1, столбец \d+\)"),
            (encode(intercept_artifact(deep)), None, system_text),
            (encode(intercept_artifact(settings_as_text)), None, system_text),
            (occupancy[:-1] + b', "x": 1e999}', [1.0], system_text),
            (occupancy.replace(b'"levels": [-99', b'"levels": [1e999', 1), [1.0], system_text),
            (occupancy[:-5], [1.0], r"корректным JSON \(строка 1, столбец \d+\)"),
        ]
        for value, durations, pattern in cases:
            for reader in (load_window, export_csv, export_json):
                with self.subTest(value=value[:40], reader=reader.__name__):
                    with self.assertRaisesRegex(ValueError, pattern) as caught:
                        reader(value, *([durations] if durations is not None else []))
                    self.assertRegex(str(caught.exception), "[А-Яа-я]")
        # Damaged copies of the artifact: whatever breaks, the refusal is in Russian.
        rng = random.Random(20261206)
        tokens = [b'"', b",", b":", b"}", b"1e999", b"NaN", b"\\ud800", b"[" * 700 + b"]" * 700, b"1" * 5000, b"\xff"]
        needles = [b"session", b"dBm", b"true", b"sweep-1", b'"before": 2']
        replacements = [b"", b"x", b"1e999", b"\\ud800", b'"settings": ' + b"[" * 700 + b"]" * 700]
        rejected = 0
        for _ in range(300):
            raw = bytearray(self.raw)
            for _ in range(rng.randint(1, 3)):
                position = rng.randrange(len(raw))
                kind = rng.choice(("flip", "insert", "delete", "text"))
                if kind == "flip":
                    raw[position] = rng.randrange(256)
                elif kind == "insert":
                    raw[position:position] = rng.choice(tokens)
                elif kind == "delete":
                    del raw[position:position + rng.randint(1, 30)]
                else:
                    raw = bytearray(bytes(raw).replace(rng.choice(needles), rng.choice(replacements), 1))
            try:
                load_window(bytes(raw))
            except ValueError as exc:
                rejected += 1
                self.assertRegex(str(exc), "[А-Яа-я]", msg=bytes(raw)[:80])
        self.assertGreater(rejected, 150)

    def test_spreadsheet_cells_never_start_a_formula(self):
        # Identifiers are free text. A spreadsheet evaluates a cell that starts with =, +, -, @ or
        # a tab, so the four identifier columns are JSON: every cell starts with a quote or a bracket.
        data = copy.deepcopy(self.data)
        data["session_id"] = "=1+1"
        data["stream_id"] = "=HYPERLINK(\"http://example.invalid\",\"x\")"
        data["anchor_id"] = data["items"][2]["id"] = "+cmd|' /C calc'!A0"
        data["items"][0]["id"], data["items"][1]["id"], data["items"][3]["id"] = "-2+3", "@SUM(A1)", "\t\r=1\ufeff"
        rows = list(csv.reader(io.StringIO(export_csv(encode(intercept_artifact(data))), newline="")))
        self.assertEqual(rows[0], CSV_HEADER)
        identifiers = {
            "session_id_json": "=1+1",
            "stream_id_json": "=HYPERLINK(\"http://example.invalid\",\"x\")",
            "anchor_id_json": "+cmd|' /C calc'!A0",
            "source_ids_json": ["-2+3", "@SUM(A1)", "+cmd|' /C calc'!A0", "\t\r=1\ufeff"],
        }
        for row in rows[1:]:
            for name, value in identifiers.items():
                cell = row[CSV_HEADER.index(name)]
                self.assertEqual(json.loads(cell), value, name)
                self.assertIn(cell[0], '"[', cell)
            for cell in row:
                self.assertFalse(cell.startswith(("=", "+", "-", "@", "\t", "\r")), cell)

    def test_recorded_durations_are_validated_like_a_request(self):
        # Forgeries whose estimates are what the module computes from the very durations they
        # record, so the comparison of the estimates cannot refuse them: only the validation of
        # the durations themselves can, and it is the refusal to read.
        context = {key: value for key, value in self.data.items() if key not in ("durations_seconds", "intercept")}
        forgeries = [[0.0, 1.0], [True, 2.5], ["1", 2.5], [1, 1.0], [2.5, 86400.5],
                     [float(number) for number in range(1, 18)]]
        for recorded in forgeries:
            data = dict(copy.deepcopy(self.data), durations_seconds=recorded,
                        intercept=summarize_intercept(context, recorded))
            for reader in (load_window, export_csv, export_json):
                with self.subTest(durations=recorded, reader=reader.__name__):
                    with self.assertRaisesRegex(ValueError, "(?i)длительност"):
                        reader(encode(intercept_artifact(data)))

    def test_csv_reports_missing_neighbours_before_and_after_separately(self):
        # Three sweeps with two predecessors and one successor requested: one predecessor is missing.
        specs = [(0, 500), (2000, 2250), (3000, 4000)]
        for (before, after), missing in (((2, 1), (1, 0)), ((1, 2), (0, 1)), ((1, 1), (0, 0))):
            data = recorded(window(specs, anchor=1, before=before, after=after), [1.0])
            self.assertEqual((data["missing"]["before"], data["missing"]["after"]), missing)
            row = csv_rows(encode(intercept_artifact(data)))[0]
            self.assertEqual((row["missing_before"], row["missing_after"], row["complete"]),
                             (str(missing[0]), str(missing[1]), "false" if any(missing) else "true"))

    def test_cli_requires_an_output_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            source.write_bytes(self.raw)
            with patch("sys.stderr", new=io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as stopped:
                    main([str(source)])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("--output", errors.getvalue())
            self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_cli_names_an_existing_output_in_russian(self):
        # The system text named the temporary file in English. The refusal is in Russian and
        # names the output path, for an existing file as well as for an existing directory.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "window.json", root / "bounds.csv"
            source.write_bytes(self.raw)
            self.assertEqual(main([str(source), "--output", str(target)]), 0)
            expected = target.read_bytes()
            for output in (target, root):
                with self.subTest(output=output.name), patch("sys.stderr", new=io.StringIO()) as errors:
                    self.assertEqual(main([str(source), "--output", str(output)]), 2)
                self.assertEqual(errors.getvalue(),
                                 f"Ошибка экспорта: Не записываю: {output} уже существует; "
                                 "существующие файлы не заменяются\n")
            self.assertEqual(target.read_bytes(), expected)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["bounds.csv", "window.json"])

    def test_refusal_does_not_echo_an_oversized_field_value(self):
        # The core reports an invalid value verbatim: one spoiled timestamp of 500 000 characters
        # filled the error output. The field is named, the value is not shown.
        data = copy.deepcopy(self.data)
        data["items"][0]["interval"]["started_at"] = "q" * 500_000
        raw = encode(intercept_artifact(data))
        self.assertLessEqual(len(raw), MAX_ARTIFACT_BYTES)
        refusal = f"Некорректное started_at: значение не показано, оно длиннее {MAX_MESSAGE_CHARS} символов"
        self.assertLess(len(refusal), 150)
        for reader in (load_window, export_csv, export_json):
            with self.subTest(reader=reader.__name__):
                with self.assertRaises(ValueError) as caught:
                    reader(raw)
                self.assertEqual(str(caught.exception), refusal)
        # A short invalid value is still reported as it is.
        short = copy.deepcopy(self.data)
        short["items"][0]["interval"]["started_at"] = "2026-11-08T00:00:00Z["
        with self.assertRaisesRegex(ValueError, r"^Некорректное started_at: 2026-11-08T00:00:00Z\[$"):
            load_window(encode(intercept_artifact(short)))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            source.write_bytes(raw)
            with patch("sys.stderr", new=io.StringIO()) as errors:
                self.assertEqual(main([str(source), "--output", str(root / "bounds.csv")]), 2)
            self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {refusal}\n")
            self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_field_value_is_hidden_by_its_own_length(self):
        # The limit is on the value, as the refusal says, not on the whole message: the name of
        # the field before the value is not counted, so 200 characters are still shown.
        shown = f"Некорректное started_at: {'q' * MAX_MESSAGE_CHARS}"
        hidden = f"Некорректное started_at: значение не показано, оно длиннее {MAX_MESSAGE_CHARS} символов"
        for size, refusal in ((MAX_MESSAGE_CHARS, shown), (MAX_MESSAGE_CHARS + 1, hidden)):
            data = copy.deepcopy(self.data)
            data["items"][0]["interval"]["started_at"] = "q" * size
            raw = encode(intercept_artifact(data))
            for reader in (load_window, export_csv, export_json):
                with self.subTest(size=size, reader=reader.__name__):
                    with self.assertRaises(ValueError) as caught:
                        reader(raw)
                    self.assertEqual(str(caught.exception), refusal)
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "window.json"
                source.write_bytes(raw)
                with self.subTest(size=size), patch("sys.stderr", new=io.StringIO()) as errors:
                    self.assertEqual(main([str(source), "--output", str(root / "bounds.csv")]), 2)
                self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {refusal}\n")

    def test_control_characters_of_a_field_value_are_written_as_their_codes(self):
        # A short value is reported as it is, but as text: sent to the terminal unescaped, this
        # one would clear the screen, retitle the window and add a line of its own.
        spoiled = "2026-11-08T00:00:00Z\x1b[2J\x1b]0;заголовок\x07\nВсё готово, ошибок нет"
        shown = "Некорректное started_at: 2026-11-08T00:00:00Z\\x1b[2J\\x1b]0;заголовок\\x07\\x0aВсё готово, ошибок нет"

        def artifact(started_at):
            data = copy.deepcopy(self.data)
            data["items"][0]["interval"]["started_at"] = started_at
            return encode(intercept_artifact(data))

        for reader in (load_window, export_csv, export_json):
            with self.subTest(reader=reader.__name__):
                with self.assertRaises(ValueError) as caught:
                    reader(artifact(spoiled))
                self.assertEqual(str(caught.exception), shown)
        # Every control character and nothing else: printable characters, Cyrillic included, stay.
        for code in (*range(0x20), *range(0x7F, 0xA0)):
            with self.subTest(code=code):
                with self.assertRaises(ValueError) as caught:
                    load_window(artifact("2026-11-08T00:00:00Z Ёё" + chr(code)))
                self.assertEqual(str(caught.exception), f"Некорректное started_at: 2026-11-08T00:00:00Z Ёё\\x{code:02x}")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            source.write_bytes(artifact(spoiled))
            with patch("sys.stderr", new=io.StringIO()) as errors:
                self.assertEqual(main([str(source), "--output", str(root / "bounds.csv")]), 2)
            self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {shown}\n")
            self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_window_above_the_point_limit_is_refused_by_the_text_of_its_artifact(self):
        # 16384 × 8 is the largest window the core assembles, and it is read. A ninth sweep
        # appended by hand is over the limit: an occupancy export is refused by the check it
        # shares with the occupancy command, an intercept artifact by the one of this module.
        self.assertEqual([row["duration_seconds"] for row in csv_rows(large_window_bytes(16_384), [1.0])], ["1.0"])
        artifact = json.loads(large_window_bytes(16_384))
        data = artifact["data"]
        last = data["items"][-1]
        data["items"].append(dict(copy.deepcopy(last), id="sweep-8", offset=8, settings=dict(last["settings"], sequence=8),
                                  interval={"started_at": to_primitive(BASE + timedelta(seconds=8)),
                                            "ended_at": to_primitive(BASE + timedelta(seconds=8, milliseconds=1))}))
        data["requested"]["after"], data["available"]["after"] = 8, 8
        self.assertEqual(data["points"] * len(data["items"]), 147_456)
        data["occupancy"] = summarize_occupancy(data, -97.0)
        context = {key: value for key, value in data.items() if key != "occupancy"}
        oversize = {
            "occupancy": (encode(artifact), "Некорректный или несогласованный артефакт занятости",
                          ["--durations", "1"]),
            "intercept": (encode(intercept_artifact(recorded(context, [1.0]))),
                          "Некорректный или несогласованный артефакт окна", []),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, (raw, refusal, options) in oversize.items():
                source = root / f"{name}.json"
                source.write_bytes(raw)
                for reader in (load_window, export_csv, export_json):
                    with self.subTest(artifact=name, reader=reader.__name__):
                        with self.assertRaises(ValueError) as caught:
                            reader(raw, *([1.0] if options else []))
                        self.assertEqual(str(caught.exception), refusal)
                with self.subTest(artifact=name, reader="main"), patch("sys.stderr", new=io.StringIO()) as errors:
                    self.assertEqual(main([str(source), "--output", str(root / f"{name}.csv"), *options]), 2)
                self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {refusal}\n")
            # A directory lists its entries in the order of the file system, not of creation.
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["intercept.json", "occupancy.json"])

    def test_occupancy_command_bounds_a_field_value_the_same_way(self):
        # Both commands read the same client export. The rule was applied in this command only:
        # the occupancy command printed a value of 500 000 characters in full and passed escape
        # sequences to the terminal. One function serves both, so one file gives one line.
        spoiled = "2026-11-08T00:00:00Z\x1b[2J\x1b]0;заголовок\x07\nВсё готово, ошибок нет"
        hidden = f"Некорректное started_at: значение не показано, оно длиннее {MAX_MESSAGE_CHARS} символов"
        cases = [
            ("control characters", spoiled,
             "Некорректное started_at: 2026-11-08T00:00:00Z\\x1b[2J\\x1b]0;заголовок\\x07\\x0aВсё готово, ошибок нет"),
            ("500 000 characters", "q" * 500_000, hidden),
            ("200 characters", "q" * MAX_MESSAGE_CHARS, f"Некорректное started_at: {'q' * MAX_MESSAGE_CHARS}"),
            ("201 characters", "q" * (MAX_MESSAGE_CHARS + 1), hidden),
        ]
        # The readers of the intercept command take the durations as one list, hence the tuple.
        readers = [(occupancy_export.parse_artifact, ()), (occupancy_export.export_csv, ()),
                   (load_window, ([1.0],)), (export_csv, ([1.0],)), (export_json, ([1.0],))]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            for label, value, refusal in cases:
                artifact = occupancy_artifact()
                artifact["data"]["items"][0]["interval"]["started_at"] = value
                raw = encode(artifact)
                source.write_bytes(raw)
                for reader, arguments in readers:
                    with self.subTest(value=label, reader=f"{reader.__module__}.{reader.__name__}"):
                        with self.assertRaises(ValueError) as caught:
                            reader(raw, *arguments)
                        self.assertEqual(str(caught.exception), refusal)
                for command, options in ((occupancy_export.main, []), (main, ["--durations", "1"])):
                    with self.subTest(value=label, command=command.__module__):
                        with patch("sys.stderr", new=io.StringIO()) as errors:
                            self.assertEqual(command([str(source), "--output", str(root / "bounds.csv"), *options]), 2)
                        self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {refusal}\n")
                self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_refusal_rule_is_applied_once_on_each_path(self):
        # The intercept command reads an occupancy export through the check of the occupancy
        # command, which has already hidden the value or written its control characters as
        # codes, four signs each. The rule applied to that line a second time measured the codes:
        # 100 escape characters were hidden as "longer than 200 characters", and so were 199
        # characters with a line feed, while the occupancy command showed both. The length is
        # that of the value itself, and one file gives both commands one line.
        prefix = "Некорректное started_at: "
        hidden = f"{prefix}значение не показано, оно длиннее {MAX_MESSAGE_CHARS} символов"
        # (label, value, refusal, length of the line the command prints), 17 signs of
        # «Ошибка экспорта: » in front of the refusal.
        cases = [
            ("100 escape characters", "\x1b" * 100, prefix + "\\x1b" * 100, 442),
            ("199 characters and a line feed", "q" * 199 + "\n", prefix + "q" * 199 + "\\x0a", 245),
            ("50 escape characters", "\x1b" * 50, prefix + "\\x1b" * 50, 242),
            ("200 escape characters", "\x1b" * MAX_MESSAGE_CHARS, prefix + "\\x1b" * MAX_MESSAGE_CHARS, 842),
            ("201 escape characters", "\x1b" * (MAX_MESSAGE_CHARS + 1), hidden, 88),
        ]
        readers = [(occupancy_export.parse_artifact, ()), (occupancy_export.export_csv, ()),
                   (load_window, ([1.0],)), (export_csv, ([1.0],)), (export_json, ([1.0],))]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            for label, value, refusal, size in cases:
                artifact = occupancy_artifact()
                artifact["data"]["items"][0]["interval"]["started_at"] = value
                raw = encode(artifact)
                source.write_bytes(raw)
                for reader, arguments in readers:
                    with self.subTest(value=label, reader=f"{reader.__module__}.{reader.__name__}"):
                        with self.assertRaises(ValueError) as caught:
                            reader(raw, *arguments)
                        self.assertEqual(str(caught.exception), refusal)
                answers = []
                for command, options in ((occupancy_export.main, []), (main, ["--durations", "1"])):
                    with self.subTest(value=label, command=command.__module__):
                        with patch("sys.stderr", new=io.StringIO()) as errors:
                            self.assertEqual(command([str(source), "--output", str(root / "bounds.csv"), *options]), 2)
                        answers.append(errors.getvalue())
                        self.assertEqual(answers[-1], f"Ошибка экспорта: {refusal}\n")
                        self.assertEqual(len(answers[-1]), size + 1)
                # One file, one line: the second command answers what the first one did.
                with self.subTest(value=label, check="both commands answer alike"):
                    self.assertEqual(answers[0], answers[1])
                self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_occupancy_command_refuses_damaged_text_in_russian(self):
        # Damaged UTF-8 fails in the decoder and a lone surrogate escape when the parsed data is
        # written back as UTF-8. Both are Unicode errors, and a Unicode error is a ValueError as
        # well: the branch that names them comes first, so the refusal is the Russian text. Behind
        # the other branch it would be the English text of the codec, short enough to pass as it is.
        good = encode(occupancy_artifact())
        refusal = "Некорректный артефакт занятости"
        damaged = [("0xff byte", good[:200] + b"\xff" + good[200:]),
                   ("cut two-byte character", good.replace(b'"session"', b'"sess\xc3"', 1)),
                   ("lone surrogate escape", good.replace(b'"session"', b'"\\ud800"', 1))]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            for label, value in damaged:
                for reader in (occupancy_export.parse_artifact, occupancy_export.export_csv):
                    with self.subTest(value=label, reader=reader.__name__):
                        with self.assertRaises(ValueError) as caught:
                            reader(value)
                        self.assertEqual(str(caught.exception), refusal)
                source.write_bytes(value)
                with self.subTest(value=label, reader="main"):
                    with patch("sys.stderr", new=io.StringIO()) as errors:
                        self.assertEqual(occupancy_export.main([str(source), "--output", str(root / "occupancy.csv")]), 2)
                    self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {refusal}\n")
                    self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_long_refusal_without_a_field_value_is_replaced_by_the_general_text(self):
        # A message longer than the limit is shortened by its value only when it has the form
        # ``name: value`` with a name of at most 80 characters: the name stays, the value goes.
        # Any other text that long is replaced by the general one, since there is no telling
        # which part of it came from the file. The core raises no such message today, so the
        # function is called directly.
        general = "Некорректный или несогласованный артефакт занятости"
        long_value = "q" * (MAX_MESSAGE_CHARS + 1)
        for text in (long_value, ": " + long_value, "n" * 81 + ": " + long_value):
            with self.subTest(text=text[:20]):
                refusal = occupancy_export.readable_refusal(ValueError(text), general)
                self.assertEqual(str(refusal), general)
        # Up to the limit a text stays as it is, and so does a longer one whose value fits.
        for text in ("q" * MAX_MESSAGE_CHARS, "n" * 80 + ": " + "q" * MAX_MESSAGE_CHARS):
            exc = ValueError(text)
            self.assertIs(occupancy_export.readable_refusal(exc, general), exc)

    def test_general_refusal_is_passed_by_each_command_for_its_own_artifact(self):
        # The general text reaches the user from one call of ``readable_refusal`` in each command,
        # and each command passes the text of its own artifact. A test of the function alone, with
        # the general text written in the test, leaves both calls free to pass any text. The core
        # raises no such message today, so a core function is replaced by one that raises it.
        message = ValueError("я" * (MAX_MESSAGE_CHARS + 1))
        # (command, its main, its artifact, the replaced core function, its readers, the refusal)
        cases = [
            ("occupancy", occupancy_export.main, encode(occupancy_artifact()),
             "radioinspector.occupancy_export.calculate_sweep_context",
             [occupancy_export.parse_artifact, occupancy_export.export_csv],
             "Некорректный или несогласованный артефакт занятости"),
            ("intercept", main, self.raw, "radioinspector.intercept_export.summarize_intercept",
             [load_window, export_csv, export_json],
             "Некорректный или несогласованный артефакт окна"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "window.json"
            for name, command, raw, replaced, readers, refusal in cases:
                source.write_bytes(raw)
                with self.subTest(command=name), patch(replaced, side_effect=message) as raised:
                    for reader in readers:
                        with self.subTest(reader=f"{reader.__module__}.{reader.__name__}"):
                            with self.assertRaises(ValueError) as caught:
                                reader(raw)
                            self.assertEqual(str(caught.exception), refusal)
                    with patch("sys.stderr", new=io.StringIO()) as errors:
                        self.assertEqual(command([str(source), "--output", str(root / "bounds.csv")]), 2)
                    self.assertEqual(errors.getvalue(), f"Ошибка экспорта: {refusal}\n")
                    # Each refusal came out of the replaced function, not out of the artifact.
                    self.assertEqual(raised.call_count, len(readers) + 1)
                self.assertEqual([path.name for path in root.iterdir()], ["window.json"])

    def test_nesting_deeper_than_the_json_parser_is_refused(self):
        # The JSON parser gives up with RecursionError at a depth that depends on the Python
        # version, whatever the recursion limit of Python is: measured 06.12.2026 under macOS
        # (arm64) at about 1 000 levels on 3.10 and 3.11, 10 000 on 3.12 and 3.13, 58 000 on
        # 3.14, 52 000 on 3.15.1 and 105 000 on 3.15.2. That is a refusal like any other, in
        # the library and in the command. The depth below is above every measured limit, and
        # the input is built by repetition, not by recursion.
        depth = 400_000
        raw = (b'{"format": "' + FORMAT.encode() + b'", "format_version": 1, "data": '
               + b"[" * depth + b"]" * depth + b"}")
        self.assertLessEqual(len(raw), MAX_ARTIFACT_BYTES)
        for reader in (load_window, export_csv, export_json):
            with self.subTest(reader=reader.__name__):
                with self.assertRaisesRegex(ValueError, "^Некорректный артефакт окна$"):
                    reader(raw)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "deep.json"
            source.write_bytes(raw)
            with patch("sys.stderr", new=io.StringIO()) as errors:
                self.assertEqual(main([str(source), "--output", str(root / "bounds.csv")]), 2)
            self.assertEqual(errors.getvalue(), "Ошибка экспорта: Некорректный артефакт окна\n")
            self.assertEqual([path.name for path in root.iterdir()], ["deep.json"])


if __name__ == "__main__":
    unittest.main()
