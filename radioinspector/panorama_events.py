"""Initialize a compact archive or convert between schema 6 and 7 on a verified copy."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from .contracts import parse_time

VERSION = 7
COLUMN = "ori_sweep_ref_v1"
INSTALL = "ALTER TABLE events ADD COLUMN ori_sweep_ref_v1 TEXT REFERENCES sweeps(id)"
INLINE = "SELECT e.* FROM events e"
JOINED = """SELECT e.*, s.session_id AS source_session, s.stream_id AS source_stream,
    s.started_at AS source_start, s.ended_at AS source_end, s.level_unit AS source_unit,
    s.frequencies_json AS source_hz, s.levels_json AS source_levels
    FROM events e LEFT JOIN sweeps s ON s.id=e.ori_sweep_ref_v1"""
# A detached frame is still an array, even after any legal JSON whitespace.
REFERENCES = "(e.ori_sweep_ref_v1 IS NOT NULL OR substr(ltrim(e.payload_json,char(9,10,13,32)),1,1)='[')"


def check_schema(db, version):
    marked = any(row[1] == COLUMN for row in db.execute("PRAGMA table_info(events)"))
    if version > VERSION or marked != (version == VERSION):
        raise ValueError("Unsupported archive schema or missing panorama event version marker")
    if marked and not any(row[2:5] == ("sweeps", COLUMN, "id")
                          for row in db.execute("PRAGMA foreign_key_list(events)")):
        raise ValueError("Invalid panorama event foreign key")
    return marked


def writer_format(db, legacy_max, opt_in):
    """None selects compact for new node archives. True requires compact format."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    compact = check_schema(db, version)
    if version > legacy_max and not compact:
        raise ValueError(f"Неподдерживаемая версия архива сеансов: {version}")
    if opt_in is False or compact:
        return version, compact, False
    empty = version == 0 and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone() is None
    if opt_in and not empty:
        raise ValueError("Compact initialization requires an empty archive")
    return version, compact, empty


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _digest(frequencies, levels):
    digest = hashlib.sha256(frequencies.encode("utf-8"))
    digest.update(b"\0")
    digest.update(levels.encode("utf-8"))
    return digest.hexdigest()


def encode(event, source, hz, levels):
    """The caller has inserted the source and owns the single writer transaction."""
    body = event["payload"]
    sweep = body.get("sweep")
    if not isinstance(sweep, dict) or "levels" not in sweep or "frequencies_hz" not in sweep:
        return None  # Custom full events do not depend on an archive row.
    if (event["session_id"] != source.session_id or sweep.get("id") != source.id
            or sweep.get("session_id") != source.session_id or sweep.get("stream_id") != source.stream_id
            or sweep.get("level_unit") != source.level_unit
            or parse_time(sweep["interval"]["started_at"]) != source.interval.started_at
            or parse_time(sweep["interval"]["ended_at"]) != source.interval.ended_at
            or _json(sweep["frequencies_hz"]) != hz or _json(sweep["levels"]) != levels):
        raise ValueError("Panorama event disagrees with its source sweep")
    residual = {key: value for key, value in sweep.items() if key not in ("frequencies_hz", "levels")}
    return _json([_digest(hz, levels), {**body, "sweep": residual}])


def payload(row):
    value = json.loads(row["payload_json"])
    reference = row[COLUMN] if COLUMN in row.keys() else None
    if reference is None:
        if not isinstance(value, dict):
            raise ValueError("Expected a full durable event payload")
        return value
    if not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], dict):
        raise ValueError("Invalid panorama event frame")
    digest, body = value
    sweep = body.get("sweep")
    if (row["sequence"] < 1 or row["event_type"] != "sweep.received" or row["source_session"] is None
            or row["session_id"] != row["source_session"] or not isinstance(sweep, dict)
            or sweep.get("id") != reference or sweep.get("session_id") != row["source_session"]
            or sweep.get("stream_id") != row["source_stream"] or sweep.get("level_unit") != row["source_unit"]
            or "frequencies_hz" in sweep or "levels" in sweep
            or not isinstance(sweep.get("interval"), dict)
            or parse_time(sweep["interval"].get("started_at")) != parse_time(row["source_start"])
            or parse_time(sweep["interval"].get("ended_at")) != parse_time(row["source_end"])
            or _digest(row["source_hz"], row["source_levels"]) != digest):
        raise ValueError("Invalid panorama event reference or source")
    hz, levels = json.loads(row["source_hz"]), json.loads(row["source_levels"])
    if not isinstance(hz, list) or not hz or not isinstance(levels, list) or len(hz) != len(levels):
        raise ValueError("Invalid panorama vector dimensions")
    sweep["frequencies_hz"], sweep["levels"] = hz, levels
    return body


def verify(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if check_schema(db, version):
        cursor = db.cursor()
        cursor.row_factory = sqlite3.Row
        for row in cursor.execute(f"{JOINED} WHERE {REFERENCES}"):
            payload(row)


def materialize_copy(db):
    """Rebuild events only in a private snapshot under the caller's transaction."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not check_schema(db, version):
        return
    if db.execute("SELECT 1 FROM events WHERE sequence <= 0 LIMIT 1").fetchone():
        raise ValueError("Invalid durable event sequence")
    after = 0
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    query = f"{JOINED} WHERE e.sequence>? AND {REFERENCES} ORDER BY e.sequence LIMIT 1"
    while (row := cursor.execute(query, (after,)).fetchone()) is not None:
        after = row["sequence"]
        db.execute("UPDATE events SET payload_json=?,ori_sweep_ref_v1=NULL WHERE sequence=?",
                   (_json(payload(row)), after))
    db.execute("ALTER TABLE events DROP COLUMN ori_sweep_ref_v1")
    db.execute("PRAGMA user_version=6")


def _compact_utc(value):
    try:
        return parse_time(value).isoformat(timespec="microseconds")
    except (TypeError, ValueError, OverflowError):
        return None


def _compact_copy(db):
    """Only the two verified vectors are replaced. Event IDs and cursors stay in place."""
    if db.execute("SELECT 1 FROM events WHERE sequence <= 0 LIMIT 1").fetchone():
        raise ValueError("Invalid durable event sequence")
    db.create_function("ori_sweep_vector_digest", 2, _digest, deterministic=True)
    db.create_function("ori_compact_utc", 1, _compact_utc, deterministic=True)
    sql = files(__package__).joinpath("compact_sweep_history.sql").read_text(encoding="utf-8")
    db.execute(INSTALL)
    after = 0
    while True:
        last = db.execute("""SELECT max(sequence) FROM (
            SELECT sequence FROM events WHERE sequence>? AND event_type='sweep.received'
            ORDER BY sequence LIMIT 16)""", (after,)).fetchone()[0]
        if last is None:
            break
        db.execute(sql, (after + 1, last))
        after = last
    db.execute(f"PRAGMA user_version={VERSION}")


def _cursor_fingerprint(db):
    # The legacy detector resumes by sweep ROWID. Stream and monitoring record
    # order are observable too. VACUUM may change implicit rowids.
    result = hashlib.sha256()
    for table, key in (("sweeps", "id"), ("streams", "id"), ("monitoring_records", "json_array(kind,id)")):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is None:
            continue
        result.update(table.encode())
        for rowid, identifier in db.execute(f"SELECT rowid,{key} FROM {table} ORDER BY rowid"):
            data = identifier.encode("utf-8")
            result.update(rowid.to_bytes(8, "big", signed=True) + len(data).to_bytes(8, "big"))
            result.update(data)
    return result.digest()


def _fresh(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        entry = Path(str(path) + suffix)
        if entry.exists() or entry.is_symlink():
            raise FileExistsError(entry)


def _publish(staged, destination):
    from .recovery_backup import _sync_directory

    staged.chmod(0o600)
    with staged.open("r+b") as file:
        os.fsync(file.fileno())
    _fresh(destination)
    os.link(staged, destination)
    _sync_directory(destination.parent)


def initialize(destination):
    from .session_store import SQLiteSessionStore

    destination = Path(destination).absolute()
    _fresh(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".ori-compact-") as stage:
        path = Path(stage) / "archive.sqlite"
        with closing(SQLiteSessionStore(str(path), compact_sweep_events=True)):
            pass
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            verify(db)
        _publish(path, destination)


def _convert(source, destination, *, compact_output, stopped):
    from .recovery_backup import _integrity

    destination = Path(destination).absolute()
    _fresh(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".ori-convert-") as stage:
        path = Path(stage) / "archive.sqlite"
        source = Path(source).resolve(strict=True)
        uri = source.as_uri() + ("?mode=rw" if stopped else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=0 if stopped else 5)) as original, closing(sqlite3.connect(path)) as db:
            if stopped:
                # Attach the normal WAL index before requesting exclusive ownership.
                original.execute("PRAGMA schema_version").fetchone()
                original.execute("PRAGMA locking_mode=EXCLUSIVE")
                original.execute("BEGIN EXCLUSIVE")
                original.commit()
            original.execute("BEGIN")
            version = original.execute("PRAGMA user_version").fetchone()[0]
            if compact_output and version != 6:
                raise ValueError("Compact conversion requires archive schema 6")
            if version not in (6, VERSION):
                raise ValueError("Materialization requires archive schema 6 or 7")
            original.backup(db, pages=128)
            original.rollback()
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            _integrity(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if compact_output:
                    _compact_copy(db)
                else:
                    materialize_copy(db)
            if compact_output:
                original_cursors = _cursor_fingerprint(db)
                db.execute("VACUUM")
                if _cursor_fingerprint(db) != original_cursors:
                    raise ValueError("Archive cursors changed during compaction")
            _integrity(db)
            if stopped:
                checkpoint = original.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if checkpoint not in ((0, 0, 0), (0, -1, -1)):
                    raise ValueError("Could not checkpoint stopped archive")
        if stopped:
            for suffix in ("-wal", "-shm", "-journal"):
                entry = Path(str(source) + suffix)
                if entry.exists() or entry.is_symlink():
                    raise ValueError("Stopped archive still has a SQLite sidecar")
        _publish(path, destination)


def materialize(source, destination, *, stopped=False):
    _convert(source, destination, compact_output=False, stopped=stopped)


def compact(source, destination, *, stopped=False):
    _convert(source, destination, compact_output=True, stopped=stopped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("init").add_argument("destination")
    for name in ("materialize", "compact"):
        convert = sub.add_parser(name)
        convert.add_argument("--stopped", action="store_true", help="Acquire exclusive source ownership and checkpoint before publication")
        convert.add_argument("source")
        convert.add_argument("destination")
    args = parser.parse_args()
    if args.action == "init":
        initialize(args.destination)
    elif args.action == "compact":
        compact(args.source, args.destination, stopped=args.stopped)
    else:
        materialize(args.source, args.destination, stopped=args.stopped)


if __name__ == "__main__":
    main()
