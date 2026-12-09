"""Timing-only intercept bounds for sequential sweeps; never a detection claim.

A stream visits the same band sweep after sweep, and between two visits the
band is not observed by that stream, so a short transmission can start and end
unseen. The recorded UTC intervals alone give three estimates for a
transmission of a known duration that starts at an unpredictable moment:

* lower — the bin is sampled at one instant per sweep, wherever that instant
  may fall inside the sweep. Holds for any sampling order.
* sequential — the bin is sampled after the same delay from the sweep start in
  every sweep, as in a uniform one-way pass over the band. The delay is not
  recorded: the estimate holds for every delay that keeps the sample inside
  every sweep and is exact for the longest one, which sees least.
* upper — the whole sweep duration counts as listening to that bin.

The per-bin dwell time, the signal level and the detector are unknown here.
The true probability lies between the lower and the upper estimate and is
reported as unknown.
"""

from __future__ import annotations

from fractions import Fraction
from itertools import accumulate
import math
import statistics
from datetime import timedelta
from typing import Any

from .contracts import parse_time
from .sweep_context import validate_context_request

MAX_INTERCEPT_DURATIONS = 16
MAX_INTERCEPT_DURATION_SECONDS = 86_400.0
MODELS = ("lower", "sequential", "upper")
MICROSECOND = timedelta(microseconds=1)
# Relative distance up to which a float duration is taken as a whole number of microseconds.
WHOLE_MICROSECOND_TOLERANCE = Fraction(1, 10 ** 12)


def validate_intercept_request(payload: Any) -> tuple[dict, list[float]]:
    """Return the context request and the sorted, validated transmission durations."""
    if not isinstance(payload, dict) or set(payload) != {"sweep_id", "before", "after", "durations_seconds"}:
        raise ValueError("Нужны только sweep_id, before, after и durations_seconds")
    context_request = {key: payload[key] for key in ("sweep_id", "before", "after")}
    validate_context_request(context_request)
    durations = payload["durations_seconds"]
    if not isinstance(durations, list) or not 1 <= len(durations) <= MAX_INTERCEPT_DURATIONS:
        raise ValueError(f"durations_seconds должен быть списком из 1–{MAX_INTERCEPT_DURATIONS} длительностей")
    values = []
    for value in durations:
        try:
            valid = (type(value) in (int, float) and math.isfinite(value)
                     and 0 < value <= MAX_INTERCEPT_DURATION_SECONDS)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("Каждая длительность должна быть конечным числом секунд больше 0 и не больше 86400")
        values.append(float(value))
    if len(set(values)) != len(values):
        raise ValueError("Длительности должны быть различными")
    return context_request, sorted(values)


def _length(duration: float) -> int | Fraction:
    """Length of a transmission in microseconds, exactly.

    A float carries the rounding of the number the user meant. A duration that is a whole number
    of microseconds to within a relative 1e-12 is taken as that whole number, so a guarantee
    passed back as it was printed reaches exactly 1.0.
    """
    length = Fraction(duration) * 1_000_000
    whole = round(length)
    return whole if abs(length - whole) <= abs(whole) * WHOLE_MICROSECOND_TOLERANCE else length


def _seconds(length: int | float) -> float:
    return length / 1_000_000


def _share(seen: int | Fraction, cycle_time: int) -> float:
    """Exact part of the whole, rounded to a float once."""
    return float(Fraction(seen, cycle_time))


def _spread(lengths: list[int]) -> dict[str, Any]:
    if not lengths:
        return {"min": None, "median": None, "max": None}
    return {"min": _seconds(min(lengths)), "median": _seconds(statistics.median(lengths)),
            "max": _seconds(max(lengths))}


def _covered(points: list[int], length: int | Fraction, begin: int, end: int) -> int | Fraction:
    """Length of [begin, end) inside the union of (point − length, point] over sorted ``points``."""
    seen = 0
    start = stop = begin
    for point in points:
        left, right = max(point - length, begin), min(point, end)
        if left < right:
            if left > stop:
                seen += stop - start
                start = left
            stop = right
    return seen + stop - start


def summarize_intercept(context: dict, durations_seconds: list[float]) -> dict:
    """Consume a validated, detached sweep-context snapshot from the core.

    A cycle runs from the start of one sweep to the start of the next one.
    Every estimate is time-weighted over the cycles, so each is exact for a
    transmission that starts at a uniformly random moment inside the window.
    Intervals are whole microseconds: the estimates are computed exactly in them
    and rounded to floats once, at the end.
    """
    items = context["items"]
    # An empty window has no cycles, like a single sweep: there is no first start to relate to.
    first = parse_time(items[0]["interval"]["started_at"]) if items else None
    starts = [(parse_time(item["interval"]["started_at"]) - first) // MICROSECOND for item in items]
    ends = [(parse_time(item["interval"]["ended_at"]) - first) // MICROSECOND for item in items]
    return summarize_intercept_micros(starts, ends, durations_seconds)


def summarize_intercept_micros(starts: list[int], ends: list[int], durations_seconds: list[float]) -> dict:
    """Exact microsecond timing-only intercept bounds from relative start/end arrays."""
    revisits = [later - earlier for earlier, later in zip(starts, starts[1:])]
    lengths = [end - start for start, end in zip(starts, ends)]
    if min(revisits, default=0) < 0 or min(lengths, default=0) < 0:
        raise ValueError("Свипы окна должны быть упорядочены по времени начала с корректными интервалами")
    # Listening that reaches into the next sweep is counted by that next cycle: a sweep still
    # running after the following one has started keeps covering that cycle until it ends.
    reach = [latest - start for start, latest in zip(starts, accumulate(ends, max))]
    heard = [min(revisit, span) for revisit, span in zip(revisits, reach)]
    blind = [revisit - portion for revisit, portion in zip(revisits, heard)]
    # A sweep that starts after a cycle samples no later than its own end: the earliest end among
    # those sweeps bounds how late the first sample that can still see the cycle may fall.
    latest_ends = list(accumulate(ends[:0:-1], min))
    latest_ends.reverse()
    slack = [end - start for end, start in zip(latest_ends, starts[1:])]
    cycle_time = sum(revisits)
    resolved = cycle_time > 0
    # The same delay in every sweep keeps the sample inside every sweep up to the length of the
    # shortest one. That longest delay sees least, so it is the delay the estimate stands for.
    delay = min(lengths, default=0)
    window = (starts[0] - delay, starts[-1] - delay) if starts else (0, 0)
    durations_seconds = sorted(float(value) for value in durations_seconds)

    def estimates(duration: float) -> dict[str, Any]:
        length = _length(duration)
        row = {"seconds": duration}
        for model in MODELS:
            row[model] = None
        if resolved:
            row["lower"] = _share(sum(min(revisit, max(0, length - margin))
                                      for revisit, margin in zip(revisits, slack)), cycle_time)
            row["sequential"] = _share(_covered(starts, length, *window), cycle_time)
            # The listening time of the cycle is added to the transmission: once it no longer fits
            # into the blind time, the min returns the whole cycle.
            row["upper"] = _share(sum(min(revisit, length + portion)
                                      for revisit, portion in zip(revisits, heard)), cycle_time)
        return row

    return {
        "method": "periodic_scan_bounds",
        "durations_seconds": durations_seconds,
        "cycle_count": len(revisits),
        "cycle_time_seconds": _seconds(cycle_time) if revisits else 0,
        "covered_time_seconds": _seconds(sum(heard)) if revisits else 0,
        "covered_fraction": _share(sum(heard), cycle_time) if resolved else None,
        "revisit_seconds": _spread(revisits),
        # Time under a sweep inside each cycle, not the length of the sweeps.
        "covered_cycle_seconds": _spread(heard),
        "blind_seconds": _spread(blind),
        # Shortest transmission seen from every start moment of every cycle under the assumption of each model.
        # A cycle of zero length has no start moment to hide and is left out of the lower guarantee.
        # sequential: the start moments before the first sample need the transmission to span the
        # delay, those between two samples the revisit in between.
        "guaranteed_seconds": {
            "lower": _seconds(max(revisit + margin for revisit, margin in zip(revisits, slack) if revisit > 0))
            if resolved else None,
            "sequential": _seconds(max([delay, *revisits])) if resolved else None,
            "upper": _seconds(max(blind)) if resolved else None,
        },
        "intercept": [estimates(duration) for duration in durations_seconds],
        "detection_probability": None,
    }
