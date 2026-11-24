"""Measure closed-day history on a bounded, accelerated multi-day archive."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import tempfile
import time

from radioinspector.archive_history import close_day, find, init_volume, read_original, restore, transfer
from radioinspector.contracts import MonitoringSession, SessionEvent, Sweep, TimeInterval, to_primitive
from radioinspector.recovery_backup import create_backup
from radioinspector.session_store import SQLiteSessionStore


def measure(days=30, sweeps_per_day=8, points=290):
    if not (1 <= days <= 30 and 1 <= sweeps_per_day <= 16 and 1 <= points <= 4096):
        raise ValueError("Use 1–30 days, 1–16 sweeps per day, and 1–4096 points")
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rng = random.Random(42)
    frequencies = tuple(100_000_000 + i * 1000 for i in range(points))
    with tempfile.TemporaryDirectory(prefix="ori-history-days-") as tmp:
        root = Path(tmp)
        live, catalog = root / "live.sqlite", root / "catalog.sqlite"
        volume, cold = root / "online", root / "cold"
        for path in (volume, cold):
            path.mkdir()
            init_volume(path, path.name)
        session = MonitoringSession.from_dict({"id": "history-test", "name": "Synthetic UTC days",
            "created_at": start.isoformat(), "streams": [{"id": "sim", "device": "synthetic",
                "role": "spectrum_analyzer", "level_unit": "dBm"}]})
        session.start(start)
        compressed = uncompressed = provisional = 0
        close_seconds = 0.0

        def seal(index, running):
            stamp = (start + timedelta(days=index)).date().isoformat()
            with tempfile.TemporaryDirectory(dir=root) as scratch:
                bundle = Path(scratch) / "recovery"
                snapshot = create_backup(live, bundle)
                before = time.monotonic()
                result = close_day(catalog, bundle, stamp, volume, node="synthetic-node", as_of_snapshot=running)
                return result, snapshot["archive"]["bytes"], time.monotonic() - before

        with closing(SQLiteSessionStore(str(live), compact_sweep_events=True)) as store:
            store.save_session(session)
            for day in range(days):
                for index in range(sweeps_per_day):
                    stamp = start + timedelta(days=day, minutes=index)
                    sweep = Sweep(session.id, "sim", TimeInterval(stamp, stamp + timedelta(seconds=1)),
                                  frequencies, tuple(round(rng.uniform(-110, -35), 4) for _ in frequencies),
                                  "dBm", id=f"day-{day:02}-source-{index:02}")
                    sequence = day * sweeps_per_day + index + 1
                    event = SessionEvent(sequence, "sweep.received", stamp, session.id, {"sweep": to_primitive(sweep)})
                    store.record_sweep(sweep, event=event)
                if day:
                    result, _, elapsed = seal(day - 1, True)
                    compressed += result["compressed_bytes"]
                    uncompressed += result["sqlite_bytes"]
                    provisional += result["coverage"] == "provisional"
                    close_seconds += elapsed
            session.stop(start + timedelta(days=days))
            store.save_session(session)
            result, final_snapshot_size, elapsed = seal(days - 1, False)
            compressed += result["compressed_bytes"]
            uncompressed += result["sqlite_bytes"]
            close_seconds += elapsed
            if provisional != days - 1 or result["coverage"] != "closed_sessions":
                raise ValueError("UTC-day coverage classification mismatch")
        if len(find(catalog, limit=1000)["records"]) != days * sweeps_per_day:
            raise ValueError("Catalog lost an original measurement")
        last = find(catalog, source_id=sweep.id)["records"][0]
        transfer(catalog, last["segment"], volume, cold, move=True)
        restored = root / "retrieved.sqlite"
        restore(catalog, last["segment"], cold, restored)
        if read_original(restored, "sweep", sweep.id, expected_sha256=last["segment"]) != to_primitive(sweep):
            raise ValueError("Cold original differs from the measured source")
        return {"days": days, "sweeps_per_day": sweeps_per_day, "points_per_sweep": points,
                "sweeps": days * sweeps_per_day, "recovery_sqlite_bytes": final_snapshot_size,
                "provisional_days": provisional, "closed_session_days": 1,
                "day_sqlite_bytes_total": uncompressed, "packed_day_bytes_total": compressed,
                "catalog_bytes": catalog.stat().st_size, "close_seconds": round(close_seconds, 3),
                "transferred_and_restored_original": sweep.id}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--sweeps-per-day", type=int, default=8)
    parser.add_argument("--points", type=int, default=290)
    args = parser.parse_args()
    print(json.dumps(measure(args.days, args.sweeps_per_day, args.points), indent=2))


if __name__ == "__main__":
    main()
