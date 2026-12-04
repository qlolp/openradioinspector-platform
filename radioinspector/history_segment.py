"""Immutable UTC-day measurement files derived from verified recovery snapshots."""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
from importlib.resources import files
from pathlib import Path
import re
import sqlite3
import struct

from .contracts import parse_time
from .observation_precision import decode_level
from .recovery_backup import _artifacts, _digest, verify_backup

APPLICATION_ID = 0x4F524948  # ORIH
FORMAT_VERSION = 1001  # Canonical writers reject this version before opening for writes.
HASH = re.compile(r"[a-f0-9]{64}\Z")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MICROSECOND = timedelta(microseconds=1)
KINDS = {"sweep": "sweeps", "observation": "observations", "artifact": "instrument_artifacts"}

def day_value(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("Use an ISO UTC date (YYYY-MM-DD)")
    return day


def utc_us(value: str) -> int:
    return (parse_time(value) - EPOCH) // MICROSECOND


def iso_utc(micros: int) -> str:
    return (EPOCH + micros * MICROSECOND).isoformat(timespec="microseconds").replace("+00:00", "Z")


def source_intervals(db):
    """Stream just the original identities and times, without loading spectra or audio."""
    for kind, table in KINDS.items():
        times = "created_at,created_at" if kind == "artifact" else "started_at,ended_at"
        for source_id, session, stream, start, end in db.execute(
                f"SELECT id,session_id,stream_id,{times} FROM {table}"):
            yield kind, source_id, session, stream, utc_us(start), utc_us(end)


def indexed_sources(db):
    """Fingerprint complete original fields to detect ID reuse across snapshots of the same node."""
    queries = {
        "sweep": "SELECT r.*,i.sequence FROM sweeps r JOIN sweep_ingestion i ON i.sweep_id=r.id",
        "observation": "SELECT r.*,p.level_bits_le FROM observations r LEFT JOIN ori_observation_level_bits p "
                       "ON p.observation_id=r.id",
        # verify_segment independently reads the BLOB and compares its SHA-256.
        "artifact": "SELECT id,session_id,stream_id,schema_version,kind,mime_type,filename,sha256,created_at,"
                    "length(payload),metadata_json FROM instrument_artifacts",
    }
    for kind, query in queries.items():
        cursor = db.cursor()
        cursor.row_factory = sqlite3.Row
        for row in cursor.execute(query):
            digest = hashlib.sha256()
            for value in row:
                if value is None:
                    tag, data = b"n", b""
                elif isinstance(value, int):
                    tag, data = b"i", value.to_bytes(8, "big", signed=True)
                elif isinstance(value, float):
                    tag, data = b"f", struct.pack(">d", value)
                elif isinstance(value, bytes):
                    tag, data = b"b", value
                else:
                    tag, data = b"t", value.encode("utf-8")
                digest.update(tag + len(data).to_bytes(8, "big"))
                digest.update(data)
            first = row["created_at"] if kind == "artifact" else row["started_at"]
            last = first if kind == "artifact" else row["ended_at"]
            yield kind, row["id"], row["session_id"], row["stream_id"], utc_us(first), utc_us(last), digest.digest()


def _node_name(name):
    if not isinstance(name, str) or not name.strip() or name.strip() != name or len(name.encode("utf-8")) > 256:
        raise ValueError("Use a stable node name of 1 to 256 UTF-8 bytes")
    return name


def snapshot_node(manifest, node):
    if node is None:
        return "snapshot:" + manifest["archive"]["sha256"]
    node = _node_name(node)
    if node.startswith("snapshot:"):
        raise ValueError("The snapshot: namespace is reserved for unnamed archives")
    return node


def _coverage(db, now=None):
    coverage = "closed_sessions"
    for state, started, ended in db.execute("SELECT state,started_at,ended_at FROM sessions"):
        if state in ("stopped", "failed") and ended:
            at = parse_time(ended)
        elif state == "running" and started and ended is None:
            coverage = "provisional"
            at = parse_time(started)
        else:
            raise ValueError("Day closure requires a recorded session start or end")
        if now is not None and at > now:
            raise ValueError("Contributing session lifecycle is in the future")
    return coverage


def segment_info(db):
    if (db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID or
            db.execute("PRAGMA user_version").fetchone()[0] != FORMAT_VERSION):
        raise ValueError("Unsupported measurement-day file")
    cursor = db.execute("SELECT day,node,coverage,snapshot_sha256,canonical_version,event_watermark,"
                        "ingestion_watermark,sweep_count,observation_count,artifact_count FROM segment_info")
    rows = cursor.fetchmany(2)
    if len(rows) != 1:
        raise ValueError("Expected exactly one day in the measurement file")
    return dict(zip((col[0] for col in cursor.description), rows[0]))


def verify_segment(db, *, now=None):
    info = segment_info(db)
    day = day_value(info["day"])
    start = (datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - EPOCH) // MICROSECOND
    _node_name(info["node"])
    if (not HASH.fullmatch(info["snapshot_sha256"]) or info["canonical_version"] not in (6, 7)
            or min(info["event_watermark"], info["ingestion_watermark"]) < 0):
        raise ValueError("Invalid measurement-day provenance")
    if db.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok" or db.execute(
            "PRAGMA foreign_key_check").fetchone():
        raise ValueError("Measurement-day SQLite integrity check failed")
    counts = {}
    for kind, table in KINDS.items():
        counts[kind] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        if counts[kind] != info[kind + "_count"]:
            raise ValueError("Measurement-day source count mismatch")
    if not any(counts.values()):
        raise ValueError("No original measurements for this UTC day")
    if info["coverage"] != _coverage(db, now):
        raise ValueError("Day coverage disagrees with original session lifecycle")
    cutoff = (now - EPOCH) // MICROSECOND if now is not None else None
    for _, identifier, _, _, first, last in source_intervals(db):
        if not identifier or first < start or first >= start + 86_400_000_000 or last < first:
            raise ValueError("Invalid measurement identity or UTC interval for this day")
        if cutoff is not None and last > cutoff:
            raise ValueError("Measurement UTC interval ends in the future")
    count, cursor = db.execute("SELECT count(*),coalesce(max(sequence),0) FROM sweep_ingestion").fetchone()
    if count != counts["sweep"] or cursor > info["ingestion_watermark"]:
        raise ValueError("Measurement-day ingestion cursor mismatch")
    for stored, bits in db.execute("SELECT o.level,p.level_bits_le FROM ori_observation_level_bits p "
                                   "JOIN observations o ON o.id=p.observation_id"):
        decode_level(stored, bits)
    for _ in _artifacts(db, {"instrument_artifacts"}):
        pass
    return info


def _copy_table(db, table, selection, parameters=()):
    # Check all columns before copying exact original values into the day schema.
    columns = [r[1] for r in db.execute(f"PRAGMA main.table_info({table})")]
    original = [r[1] for r in db.execute(f"PRAGMA original.table_info({table})")]
    if set(columns) != set(original):
        raise ValueError(f"Unsupported source columns in {table}")
    names = ",".join(columns)  # All names come from this module's fixed destination schema.
    db.execute(f"INSERT INTO main.{table}({names}) SELECT {names} FROM original.{table} AS src "
               + selection, parameters)


def build_segment(bundle: Path, day: str, destination: Path, *, node=None, as_of_snapshot=False, manifest=None):
    """Create only a private staged day; publication belongs to the volume/catalog transaction."""
    selected = day_value(day)
    now = datetime.now(timezone.utc)
    if selected >= now.date():
        raise ValueError("Only completed UTC days may be sealed")
    if as_of_snapshot and node is None:
        raise ValueError("An ongoing session requires an explicit stable --node for provisional coverage")
    bundle = bundle.expanduser().resolve(strict=True)
    manifest = verify_backup(bundle) if manifest is None else manifest
    if manifest["archive_schema"] not in (6, 7):
        raise ValueError("Day closure requires a schema-6 or schema-7 recovery snapshot")
    node = snapshot_node(manifest, node)
    source = bundle / "archive.sqlite"
    source_uri = source.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(source_uri, uri=True)) as original:
        encoding = original.execute("PRAGMA encoding").fetchone()[0]
    if encoding not in ("UTF-8", "UTF-16le", "UTF-16be"):
        raise ValueError("Unsupported SQLite text encoding")
    # The stage is exclusively owned by close_day. A future format guard also
    # prevents canonical service startup on an independently restored day.
    with destination.open("xb"):
        pass
    with closing(sqlite3.connect(destination.as_uri(), uri=True)) as db:
        # SQLite requires equal encodings for attached databases. Set the
        # actual source encoding before a header or table fixes the default.
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA application_id={APPLICATION_ID}")
        db.execute(f"PRAGMA user_version={FORMAT_VERSION}")
        db.executescript(files(__package__).joinpath("history_day.sql").read_text(encoding="utf-8"))
        db.execute("ATTACH DATABASE ? AS original", (source_uri,))
        db.create_function("ori_day", 1, lambda value: parse_time(value).date().isoformat(), deterministic=True)
        tables = {r[0] for r in db.execute("SELECT name FROM original.sqlite_master WHERE type='table'")}
        with db:
            db.execute("BEGIN")
            db.execute("PRAGMA defer_foreign_keys=ON")
            for kind, table in KINDS.items():
                if kind == "artifact" and table not in tables:
                    continue
                stamp = "created_at" if kind == "artifact" else "started_at"
                _copy_table(db, table, f"WHERE ori_day(src.{stamp})=? ORDER BY src.id", (day,))
            _copy_table(db, "sessions", """WHERE src.id IN (
                SELECT session_id FROM main.sweeps UNION SELECT session_id FROM main.observations
                UNION SELECT session_id FROM main.instrument_artifacts) ORDER BY src.id""")
            _copy_table(db, "streams", "WHERE src.session_id IN (SELECT id FROM main.sessions) ORDER BY src.id")
            _copy_table(db, "sweep_ingestion", "WHERE src.sweep_id IN (SELECT id FROM main.sweeps) "
                                               "ORDER BY src.sequence")
            if "ori_observation_level_bits" in tables:
                _copy_table(db, "ori_observation_level_bits", "WHERE src.observation_id IN "
                            "(SELECT id FROM main.observations) ORDER BY src.observation_id")
            coverage = _coverage(db, now)
            if coverage == "provisional" and not as_of_snapshot:
                raise ValueError("Day closure requires all contributing sessions to have ended; "
                                 "select --as-of-snapshot with --node for provisional coverage")
            db.execute("""INSERT INTO segment_info SELECT ?,?,?,?,?,?,
                       (SELECT coalesce(max(sequence),0) FROM original.sweep_ingestion),
                       (SELECT count(*) FROM main.sweeps),(SELECT count(*) FROM main.observations),
                       (SELECT count(*) FROM main.instrument_artifacts)""",
                       (day, node, coverage, manifest["archive"]["sha256"],
                        manifest["archive_schema"], manifest["event_watermark"]))
        info = verify_segment(db, now=now)
    # The recovery bundle is an offline input. Detect a substituted or edited
    # archive between manifest verification and the attached read transaction.
    if _digest(source) != manifest["archive"]["sha256"]:
        raise ValueError("Recovery source changed while preparing the UTC day")
    return info
