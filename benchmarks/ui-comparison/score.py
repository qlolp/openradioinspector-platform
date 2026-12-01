"""Score decisions observed on screen against independent synthetic source labels."""
import json
from pathlib import Path
import sys
from operator_study import percentile95, score_shift

fixture, result = (json.loads(Path(arg).read_text()) for arg in sys.argv[1:])
rows = result["pilot"]["visits"]
expected = {(at, hz) for at in fixture["visits_ms"] for hz in fixture["grid"]}
if len(rows) != len(expected) or {(r["at_ms"], r["hz"]) for r in rows} != expected:
    raise ValueError("incomplete or duplicated visit")
packet = dict(fixture["packet"], rows=rows)
score = score_shift(packet)
mode = score["modes"]["corroborated"]
# Exact first eligible detections alone enter the latency distribution.
matched = {e["truth_id"]: e for e in reversed(score["episodes"])
           if e["mode"] == "corroborated" and e["bucket"] == "detected"}
timings = {(r["at_ms"], r["hz"]): r["present_ms"] for r in rows}
latencies = [timings[e["at_ms"], e["hz"]] for e in matched.values()]
print(json.dumps(dict(covered_ms=score["covered_ms"], eligible=score["eligible_interference"],
                      decision=mode, eligible_cursor_to_visible_p95_ms=percentile95(latencies),
                      eligible_cursor_to_visible_n=len(latencies),
                      eligible_cursor_to_visible_samples_ms=latencies), indent=2))
