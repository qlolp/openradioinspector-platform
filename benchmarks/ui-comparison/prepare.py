"""Freeze the existing held-out synthetic shift for the portable browser comparison."""
from hashlib import sha256
import json
from pathlib import Path
import sys

from tools.operator_study import score_shift
from tools.operator_study_replay import build_shift, BURN_IN, STOP, FRAME_PERIOD

fixture = build_shift("eval-crosscheck-a")
data = {key: fixture[key] for key in ("session", "archive", "packet", "grid", "primary")}
labels = score_shift(data["packet"])["truth_by_id"]
data["eligible_ids"] = [key for key, item in labels.items() if item["kind"] == "interference" and item["eligible"]]
data["visits_ms"] = list(range(BURN_IN + 2700, STOP, FRAME_PERIOD))
data["archive_sha256"] = sha256(json.dumps(data["archive"], sort_keys=True).encode()).hexdigest()
Path(sys.argv[1]).write_text(json.dumps(data, separators=(",", ":")))
