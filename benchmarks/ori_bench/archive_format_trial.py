"""Compare offline encodings against one sealed native v7 archive on the same mixed workload."""
import argparse
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time

from radioinspector import panorama_events
from radioinspector.archive_snapshot import _observation, _sweep
from radioinspector.contracts import to_primitive
from radioinspector.sweep_occupancy import summarize_occupancy
from .archive_format_sources import SESSION, batches


TRIALS = {
    "v7": (), "observation_reference": ("observations",), "shared_grid": ("grids",),
    "binary64": ("levels",), "observation_and_grid": ("observations", "grids"),
    "combined": ("observations", "grids", "levels"),
}
SWEEP_FIELDS = "id,session_id,stream_id,started_at,ended_at,level_unit,settings_json"


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def pack_levels(raw):
    values = json.loads(raw)
    packed = struct.pack(f"<{len(values)}d", *values)
    # v7 hashes the original vector text. Distinct integer/float representations
    # and large integers that binary64 cannot represent must remain readable.
    return packed if unpack_levels(packed) == raw else raw


def unpack_levels(value):
    if value is None or isinstance(value, str):
        return value
    return canonical(struct.unpack(f"<{len(value) // 8}d", value))


def create_fixture(native, path, cycles):
    with subprocess.Popen([str(native), str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as process:
        try:
            process.stdin.write(canonical(SESSION) + "\n")
            for batch in batches(cycles):
                process.stdin.write(canonical(batch) + "\n")
        finally:
            process.stdin.close()
        output = process.stdout.read()
        if process.wait():
            raise RuntimeError("Native v7 fixture writer failed")
    return json.loads(output)


def reference_observations(db):
    db.execute("ALTER TABLE events ADD COLUMN trial_observation TEXT REFERENCES observations(id)")
    query = """SELECT e.sequence,e.payload_json,o.*,p.level_bits_le
        FROM events e JOIN observations o ON o.id=json_extract(e.payload_json,'$.observation.id')
        AND e.session_id=o.session_id LEFT JOIN ori_observation_level_bits p ON p.observation_id=o.id
        WHERE e.sequence>? AND e.event_type='observation.received' ORDER BY e.sequence LIMIT 16"""
    after = 0
    while rows := db.execute(query, (after,)).fetchall():
        for row in rows:
            after = row["sequence"]
            body = json.loads(row["payload_json"])
            original = body["observation"]
            source = to_primitive(_observation(row))
            if not source.keys() <= original.keys():
                continue
            residual = {key: value for key, value in original.items()
                        if key not in source or canonical(value) != canonical(source[key])}
            frame = canonical([digest(source), {**body, "observation": residual}])
            db.execute("UPDATE events SET payload_json=?,trial_observation=? WHERE sequence=?",
                       (frame, source["id"], after))


def encode_copy(db, encodings):
    if not encodings:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        # These files are private experimental copies and must fail regular node startup.
        db.execute("PRAGMA user_version=9007")
        if "observations" in encodings:
            reference_observations(db)
        if "grids" in encodings:
            db.execute("CREATE TABLE trial_grids(id INTEGER PRIMARY KEY,hz TEXT NOT NULL UNIQUE)")
            db.execute("ALTER TABLE sweeps ADD COLUMN trial_grid INTEGER REFERENCES trial_grids(id)")
            db.execute("INSERT INTO trial_grids(hz) SELECT DISTINCT frequencies_json FROM sweeps")
            db.execute("""UPDATE sweeps SET trial_grid=(SELECT id FROM trial_grids WHERE hz=frequencies_json),
                          frequencies_json=''""")
        if "levels" in encodings:
            db.create_function("trial_pack", 1, pack_levels)
            db.execute("UPDATE sweeps SET levels_json=trial_pack(levels_json)")


def read_views(db, encodings):
    if "grids" in encodings or "levels" in encodings:
        grid = "g.hz" if "grids" in encodings else "s.frequencies_json"
        join = "JOIN main.trial_grids g ON g.id=s.trial_grid" if "grids" in encodings else ""
        levels = "trial_unpack(s.levels_json)" if "levels" in encodings else "s.levels_json"
        db.create_function("trial_unpack", 1, unpack_levels)
        columns = ",".join("s." + field for field in SWEEP_FIELDS.split(","))
        db.execute(f"""CREATE TEMP VIEW sweeps AS SELECT {columns},{grid} AS frequencies_json,
            {levels} AS levels_json FROM main.sweeps s {join}""")


def sources(db):
    sha = hashlib.sha256()
    queries = [
        f"SELECT {SWEEP_FIELDS},frequencies_json,levels_json FROM sweeps ORDER BY id",
        "SELECT o.*,hex(p.level_bits_le) FROM observations o LEFT JOIN ori_observation_level_bits p "
        "ON p.observation_id=o.id ORDER BY o.id",
    ]
    for query in queries:
        for row in db.execute(query):
            sha.update(canonical(list(row)).encode() + b"\n")
    return sha.hexdigest()


def _expand_observation(row):
    checksum, body = json.loads(row["payload_json"])
    source = to_primitive(_observation(row))
    if checksum != digest(source):
        raise ValueError("Observation reference failed verification")
    body["observation"] = {**source, **body["observation"]}
    return body


def rehearse_v7_rollback(db, baseline):
    """Materialize only the disposable observation/grid trial. Fail closed before marking it v7."""
    if db.in_transaction or db.execute("PRAGMA user_version").fetchone()[0] != 9007:
        raise ValueError("Expected a sealed experimental copy")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE sweeps SET frequencies_json=(
                    SELECT hz FROM trial_grids WHERE id=sweeps.trial_grid)""")
        db.execute("ALTER TABLE sweeps DROP COLUMN trial_grid")
        db.execute("DROP TABLE trial_grids")
        query = """SELECT e.sequence,e.payload_json,o.*,p.level_bits_le
            FROM events e JOIN observations o ON o.id=e.trial_observation AND e.session_id=o.session_id
            LEFT JOIN ori_observation_level_bits p ON p.observation_id=o.id
            WHERE e.sequence>? AND e.event_type='observation.received' ORDER BY e.sequence LIMIT 16"""
        after = 0
        while rows := db.execute(query, (after,)).fetchall():
            for row in rows:
                after = row["sequence"]
                db.execute("UPDATE events SET payload_json=?,trial_observation=NULL WHERE sequence=?",
                           (canonical(_expand_observation(row)), after))
        if db.execute("SELECT 1 FROM events WHERE trial_observation IS NOT NULL LIMIT 1").fetchone():
            raise ValueError("Unresolved observation in rollback copy")
        db.execute("ALTER TABLE events DROP COLUMN trial_observation")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Materialized v7 failed SQLite integrity")
        replay_hash, count, _ = replay(db, ())
        checks = {"source_sha256": sources(db), "events": count, "replay_sha256": replay_hash,
                  "occupancy_sha256": occupancy(db)[0]}
        for key, actual in checks.items():
            if actual != baseline[key]:
                raise ValueError(f"Restored v7 differs from baseline: {key}")
        db.execute("PRAGMA user_version=7")
    return checks


def replay(db, encodings):
    sha = hashlib.sha256()
    grid = "g.hz" if "grids" in encodings else "s.frequencies_json"
    levels = "trial_unpack(s.levels_json)" if "levels" in encodings else "s.levels_json"
    columns = f"""e.*,s.session_id AS source_session,s.stream_id AS source_stream,
        s.started_at AS source_start,s.ended_at AS source_end,s.level_unit AS source_unit,
        {grid} AS source_hz,{levels} AS source_levels"""
    joins = "FROM events e LEFT JOIN main.sweeps s ON s.id=e.ori_sweep_ref_v1"
    if "grids" in encodings:
        joins += " LEFT JOIN main.trial_grids g ON g.id=s.trial_grid"
    if "observations" in encodings:
        columns += ",o.*,p.level_bits_le"
        joins += """ LEFT JOIN observations o ON o.id=e.trial_observation
            LEFT JOIN ori_observation_level_bits p ON p.observation_id=o.id"""
    select = f"SELECT {columns} {joins}"
    after, count, elapsed = 0, 0, []
    while True:
        started = time.perf_counter()
        rows = db.execute(select + " WHERE e.sequence>? ORDER BY e.sequence LIMIT 32", (after,)).fetchall()
        if not rows:
            break
        for row in rows:
            if "observations" in encodings and row["trial_observation"] is not None:
                body = _expand_observation(row)
            else:
                body = panorama_events.payload(row)
            after = row["sequence"]
            sha.update(canonical([after, row["event_type"], row["occurred_at"], row["session_id"], body]).encode() + b"\n")
            count += 1
        elapsed.append(time.perf_counter() - started)
    return sha.hexdigest(), count, p95_ms(elapsed)


def p95_ms(durations):
    return round(sorted(durations)[math.ceil(len(durations) * .95) - 1] * 1000, 3)


def occupancy(db):
    timings, results = [], []
    for stream in ("tiny", "rf"):
        for _ in range(15):
            started = time.perf_counter()
            rows = db.execute("SELECT * FROM sweeps WHERE session_id=? AND stream_id=? "
                              "ORDER BY started_at DESC,id DESC LIMIT 16", (SESSION["id"], stream))
            items = [to_primitive(_sweep(row)) for row in rows]
            summary = summarize_occupancy({"points": len(items[0]["levels"]), "items": items}, -80.)
            timings.append(time.perf_counter() - started)
        results.append(summary)
    return digest(results), p95_ms(timings)


def measure(path, encodings, baseline):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        started = time.perf_counter()
        encode_copy(db, encodings)
        db.execute("VACUUM")
        encode_seconds = time.perf_counter() - started
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Experimental copy failed SQLite integrity")
        read_views(db, encodings)
        replay_hash, events, replay_p95 = replay(db, encodings)
        occupancy_hash, occupancy_p95 = occupancy(db)
        return {
            "whole_file_bytes": path.stat().st_size, "whole_growth_bytes": path.stat().st_size - baseline,
            "events": events, "source_sha256": sources(db), "replay_sha256": replay_hash,
            "occupancy_sha256": occupancy_hash, "replay_page_32_p95_ms": replay_p95,
            "occupancy_16_sweeps_p95_ms": occupancy_p95, "offline_encode_vacuum_seconds": round(encode_seconds, 3),
            "packed_sweeps": db.execute("SELECT count(*) FROM main.sweeps WHERE typeof(levels_json)='blob'").fetchone()[0],
            "observation_refs": db.execute("SELECT count(trial_observation) FROM events").fetchone()[0]
            if "observations" in encodings else 0,
        }


def compare(native, cycles):
    if cycles < 2:
        raise ValueError("At least two cycles are needed")
    with tempfile.TemporaryDirectory(prefix="ori-format-trial-") as directory:
        root = Path(directory)
        source = root / "native.sqlite"
        writer = create_fixture(native, source, cycles)
        with closing(sqlite3.connect(source)) as db:
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise RuntimeError("Could not seal native archive")
            indexed = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                       for table in ("ori_ardv1_points_v1", "ori_rfe_tiles_v2")}
        if tuple(indexed.values()) != (cycles * 8, cycles):
            raise ValueError(f"Native instrument index coverage differs from the fixture: {indexed}")
        results = {}
        for name, encodings in TRIALS.items():
            path = root / f"{name}.sqlite"
            shutil.copyfile(source, path)
            results[name] = measure(path, encodings, writer["baseline_bytes"])
            if name == "observation_and_grid":
                # Close the measurement connection first to discard its TEMP views.
                # Only the temporary copy changes. The native fixture stays sealed.
                with closing(sqlite3.connect(path)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA foreign_keys=ON")
                    results[name]["rollback_v7"] = rehearse_v7_rollback(db, results["v7"])
            path.unlink()
        base = results["v7"]
        for result in results.values():
            for key in ("source_sha256", "replay_sha256", "occupancy_sha256", "events"):
                if result[key] != base[key] or result["events"] != cycles * 10 + 1:
                    raise ValueError(f"Source, replay or occupancy mismatch: {key}")
            result["growth_savings_percent"] = round((1 - result["whole_growth_bytes"] / base["whole_growth_bytes"]) * 100, 2)
            result["saves_30_percent_whole_growth"] = result["whole_growth_bytes"] * 10 <= base["whole_growth_bytes"] * 7
        return {"writer": "native v7", "cycles": cycles, "seed": 42, "indexed_sources": indexed,
                "native_writer": writer, "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", type=Path, required=True, help="Built ori-archive archive_format_fixture example")
    parser.add_argument("--cycles", type=int, default=128)
    args = parser.parse_args()
    print(json.dumps(compare(args.native.resolve(), args.cycles), indent=2))


if __name__ == "__main__":
    main()
