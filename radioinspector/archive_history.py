"""Seal completed UTC measurement days and locate their originals across offline volumes."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import errno
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import uuid

from ._archive_retirement import retire_checked_file as _retire_checked_file
from ._sealed_archive_source import sealed_source
from .contracts import parse_time
from .history_segment import (
    HASH, KINDS, build_segment, day_value, indexed_sources, iso_utc, segment_info, snapshot_node, utc_us, verify_segment,
)
from .recovery_backup import CHUNK_BYTES, _digest, _readonly, _sync_directory, _write_json, verify_backup

CATALOG_ID = 0x4F524943  # ORIC
CATALOG_VERSION = 1001
STORE = "ori-history-v1"
OBJECT = "day.sqlite.zst"


def _hash_argument(value):
    if not isinstance(value, str) or not HASH.fullmatch(value):
        raise ValueError("Expected a lowercase SHA-256")
    return value


def _directory(value):
    path = Path(value).expanduser().resolve(strict=True)
    if not path.is_dir():
        raise NotADirectoryError(path)
    return path


def _regular(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or linked history file: {path}")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _volume(root):
    root = _directory(root)
    store = root / STORE
    marker = store / "volume.json"
    if store.is_symlink() or _regular(marker)[2] > 4096:
        raise ValueError("Invalid history volume marker")
    data = json.loads(marker.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("id"), str)
            or str(uuid.UUID(data["id"])) != data["id"]
            or not isinstance(data["label"], str) or not data["label"].strip()):
        raise ValueError("Unsupported history volume marker")
    return {"id": data["id"], "label": data["label"], "mount": str(root)}


def _publish_directory(staging, destination):
    """Racing publishers may adopt only an existing, independently verifiable object."""
    try:
        os.rename(staging, destination)
    except OSError as error:
        if error.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.EACCES) or not destination.is_dir():
            raise
    _sync_directory(destination.parent)


def init_volume(root, label):
    root = _directory(root)
    if not label.strip() or len(label.encode("utf-8")) > 256:
        raise ValueError("Use a volume name of 1 to 256 UTF-8 bytes")
    store = root / STORE
    if not store.exists() and not store.is_symlink():
        with tempfile.TemporaryDirectory(prefix=".ori-volume-", dir=root) as tmp:
            stage = Path(tmp) / STORE
            stage.mkdir(mode=0o700)
            _write_json(stage / "volume.json", {"version": 1, "id": str(uuid.uuid4()), "label": label})
            _sync_directory(stage)
            _publish_directory(stage, store)
    volume = _volume(root)
    if volume["label"] != label:
        raise ValueError(f"Volume already initialized as {volume['label']}")
    return volume


def _catalog_path(value):
    path = Path(value).expanduser().absolute()
    return _directory(path.parent) / path.name


@contextmanager
def _catalog(path, *, write=False, create=False):
    path = _catalog_path(path)
    if create and not path.exists() and not path.is_symlink():
        # A catalog appears initialized or absent, including across process death.
        with tempfile.TemporaryDirectory(prefix=".ori-catalog-", dir=path.parent) as tmp:
            staged = Path(tmp) / "catalog.sqlite"
            with closing(sqlite3.connect(staged)) as new:
                new.execute("PRAGMA synchronous=FULL")
                new.execute(f"PRAGMA application_id={CATALOG_ID}")
                new.execute(f"PRAGMA user_version={CATALOG_VERSION}")
                new.executescript(files(__package__).joinpath("history_catalog.sql").read_text(encoding="utf-8"))
            staged.chmod(0o600)
            with staged.open("r+b") as handle:
                os.fsync(handle.fileno())
            try:
                os.link(staged, path)
            except FileExistsError:
                pass
            _sync_directory(path.parent)
    _regular(path)
    # Consult SQLite itself before requesting writable access. Closing a raw
    # file descriptor here could release another local connection's POSIX locks.
    uri = path.as_uri()
    # Ordinary mode=ro can create WAL/SHM for an unrelated closed WAL database.
    # These two immutable format markers reside in page one of every catalog.
    # Actual schema and records are read only on the following locking connection.
    with closing(sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)) as identity:
        _check_catalog_identity(identity)
    with closing(sqlite3.connect(uri + "?mode=ro", uri=True, timeout=5)) as reader:
        _check_catalog(reader)
        if not write:
            reader.row_factory = sqlite3.Row
            yield reader
            return
    with closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=5)) as db:
        _check_catalog(db)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        yield db


def _check_catalog_identity(db):
    if (db.execute("PRAGMA application_id").fetchone()[0] != CATALOG_ID or
            db.execute("PRAGMA user_version").fetchone()[0] != CATALOG_VERSION):
        raise ValueError("Expected an OpenRadioInspector history catalog")


def _check_catalog(db):
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("BEGIN")
    try:
        _check_catalog_identity(db)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"nodes", "segments", "sources", "source_segments", "volumes", "copies"} <= tables:
            raise ValueError("Incomplete history catalog schema")
    finally:
        db.rollback()


def _object(volume, digest):
    return Path(volume["mount"]) / STORE / _hash_argument(digest) / OBJECT


def _check_volume(volume):
    if _volume(volume["mount"])["id"] != volume["id"]:
        raise ValueError("Mounted history volume changed")


def _verified_file(volume, digest):
    _check_volume(volume)
    path = _object(volume, digest)
    if path.parent.is_symlink():
        raise ValueError("Linked history object directory")
    return path, _regular(path)


def _install(volume, digest, packed, *, packed_sha=None):
    """Publish complete compressed bytes. Catalog publication follows independent restore."""
    _check_volume(volume)
    target = _object(volume, digest)
    if target.parent.is_dir() and not target.parent.is_symlink() and not os.path.lexists(target):
        try:
            target.parent.rmdir()  # Succeeds only for an empty digest directory.
        except FileNotFoundError:
            pass
        except OSError:
            if not os.path.lexists(target):
                raise ValueError("Unexpected contents in the incomplete history object directory")
    if not target.parent.exists() and not target.parent.is_symlink():
        store = target.parent.parent
        with tempfile.TemporaryDirectory(prefix=".ori-copy-", dir=store) as tmp:
            staged = Path(tmp) / "object"
            staged.mkdir(mode=0o700)
            checksum = hashlib.sha256()
            with packed.open("rb") as source, (staged / OBJECT).open("xb") as output:
                for block in iter(lambda: source.read(CHUNK_BYTES), b""):
                    output.write(block)
                    checksum.update(block)
                output.flush()
                os.fsync(output.fileno())
            staged_sha = checksum.hexdigest()
            if (packed_sha is not None and staged_sha != packed_sha) or _digest(staged / OBJECT) != staged_sha:
                raise ValueError("Compressed copy checksum mismatch before publication")
            (staged / OBJECT).chmod(0o600)
            _sync_directory(staged)
            _check_volume(volume)
            _publish_directory(staged, target.parent)
    _verified_file(volume, digest)


def _record_copy(db, volume, digest, restored, packed_sha, packed_bytes):
    with closing(_readonly(restored)) as day:
        info = segment_info(day)
        db.execute("INSERT INTO nodes(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (info["node"],))
        node = db.execute("SELECT id FROM nodes WHERE name=?", (info["node"],)).fetchone()[0]
        existing = db.execute("SELECT sha256 FROM segments WHERE node=? AND snapshot_sha256=? AND day=?",
                              (node, info["snapshot_sha256"], info["day"])).fetchone()
        if existing and existing["sha256"] != digest:
            raise ValueError("This source snapshot and day already have a different segment")
        if not existing:
            row = db.execute("INSERT INTO segments(sha256,node,day,snapshot_sha256,coverage,event_watermark,"
                             "ingestion_watermark,sqlite_bytes,sweep_count,observation_count,artifact_count) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (digest, node, info["day"], info["snapshot_sha256"], info["coverage"],
                              info["event_watermark"], info["ingestion_watermark"], restored.stat().st_size,
                              info["sweep_count"], info["observation_count"], info["artifact_count"]))
            segment_id = row.lastrowid
            for kind, identifier, session, stream, start, end, fingerprint in indexed_sources(day):
                inserted = db.execute("INSERT INTO sources(node,kind,source_id,session_id,stream_id,start_us,end_us,"
                                      "fingerprint) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(source_id,kind,node) "
                                      "DO NOTHING", (node, kind, identifier, session, stream, start, end, fingerprint))
                if inserted.rowcount:
                    source_key = inserted.lastrowid
                else:
                    source_key, previous = db.execute("SELECT id,fingerprint FROM sources WHERE "
                        "node=? AND kind=? AND source_id=?", (node, kind, identifier)).fetchone()
                    if previous != fingerprint:
                        raise ValueError(f"Conflicting {kind} original {identifier!r} in node {info['node']!r}")
                db.execute("INSERT INTO source_segments VALUES(?,?)", (source_key, segment_id))
    db.execute("INSERT INTO volumes VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET "
               "label=excluded.label,mount=excluded.mount", (volume["id"], volume["label"], volume["mount"]))
    db.execute("INSERT INTO copies VALUES(?,?,?,?,0) ON CONFLICT(segment,volume) DO UPDATE SET "
               "packed_sha256=excluded.packed_sha256,packed_bytes=excluded.packed_bytes,retired=0",
               (digest, volume["id"], packed_sha, packed_bytes))
    return {**info, "segment": digest, "volume": volume, "sqlite_bytes": restored.stat().st_size,
            "compressed_bytes": packed_bytes}


def _verify_and_register(db, volume, digest, work):
    from .archive_storage import unpack_archive

    packed, before = _verified_file(volume, digest)
    restored = work / "verified.sqlite"
    unpack_archive(packed, restored, expected_sha256=digest)
    packed_sha = _digest(packed)
    if _verified_file(volume, digest)[1] != before:
        raise ValueError("Cold copy changed during independent restore")
    return _record_copy(db, volume, digest, restored, packed_sha, before[2]), before


def _scratch(catalog, explicit):
    return _directory(explicit) if explicit is not None else _catalog_path(catalog).parent


def _reuse(catalog, volume, day, node, manifest, as_of_snapshot, scratch):
    if not _catalog_path(catalog).exists():
        return None
    with _catalog(catalog) as db:
        existing = db.execute("SELECT d.sha256,d.coverage FROM segments d JOIN nodes n ON n.id=d.node "
                              "WHERE n.name=? AND d.snapshot_sha256=? AND d.day=?",
                              (node, manifest["archive"]["sha256"], day)).fetchone()
        if not existing:
            return None
        if existing["coverage"] == "provisional" and not as_of_snapshot:
            raise ValueError("Day closure requires all contributing sessions to have ended")
        digest = existing["sha256"]
        copies = db.execute("SELECT v.*,c.packed_sha256,c.packed_bytes,c.segment AS sha256 FROM volumes v "
                            "JOIN copies c ON v.id=c.volume WHERE c.segment=? AND "
                            "c.retired=0 AND c.volume<>?", (digest, volume["id"])).fetchall()
    if os.path.lexists(_object(volume, digest)):
        return register(catalog, digest, volume["mount"], scratch=scratch)
    for other in copies:
        if _available(other, digest):
            try:
                intact = _known_target_intact(other, digest, other["packed_sha256"], other["packed_bytes"])
            except (OSError, ValueError):
                continue  # The verified recovery snapshot can rebuild a missing copy.
            if intact:
                return transfer(catalog, digest, other["mount"], volume["mount"], scratch=scratch)
    return None


def _seal(catalog, bundle, day, volume, *, scratch, node, as_of_snapshot, manifest=None):
    from .archive_storage import pack_archive

    if day_value(day) >= datetime.now(timezone.utc).date():
        raise ValueError("Only completed UTC days may be sealed")
    if as_of_snapshot and node is None:
        raise ValueError("An ongoing session requires an explicit stable --node for provisional coverage")
    manifest = verify_backup(bundle) if manifest is None else manifest
    reused = _reuse(catalog, volume, day, snapshot_node(manifest, node), manifest, as_of_snapshot, scratch)
    if reused is not None:
        return reused
    with tempfile.TemporaryDirectory(prefix=".ori-close-day-", dir=_scratch(catalog, scratch)) as tmp:
        work = Path(tmp)
        day_file = work / "day.sqlite"
        build_segment(Path(bundle), day, day_file, node=node, as_of_snapshot=as_of_snapshot, manifest=manifest)
        packed = work / OBJECT
        digest = pack_archive(day_file, packed)["sha256"]
        with _catalog(catalog, write=True, create=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _install(volume, digest, packed)
            result, _ = _verify_and_register(db, volume, digest, work)
            return result


def close_day(catalog, bundle, day, volume_root, *, scratch=None, node=None, as_of_snapshot=False):
    return _seal(catalog, bundle, day, _volume(volume_root), scratch=scratch, node=node, as_of_snapshot=as_of_snapshot)


def _known_target_intact(volume, digest, packed_sha, packed_bytes):
    if packed_sha is None:
        return False
    _check_volume(volume)
    path = _object(volume, digest)
    if not os.path.lexists(path):
        return False
    _, before = _verified_file(volume, digest)
    if before[2] != packed_bytes or _digest(path) != packed_sha:
        raise ValueError(f"Registered target copy {digest} failed its checksum; retaining it")
    if _verified_file(volume, digest)[1] != before:
        raise ValueError("Target copy changed during checksum verification")
    return True


def _day_batch(catalog, bundle, volume_root, *, node, since, until, max_days, max_snapshot_bytes,
               refresh_known, as_of_snapshot, scratch, apply, closed_only=False, expected_snapshot_sha256=None):
    """Select a bounded batch from one verified recovery snapshot. Never change the source."""
    if not 1 <= max_days <= 31:
        raise ValueError("Select 1 to 31 UTC days per invocation")
    if node is None:
        raise ValueError("Sequential UTC-day capture requires a stable --node")
    today = datetime.now(timezone.utc).date()
    lower = day_value(since) if since is not None else None
    upper = day_value(until) if until is not None else today
    if upper > today or (lower is not None and lower >= upper):
        raise ValueError("Use a past UTC date range with an exclusive end")
    bundle = _directory(bundle)
    archive = bundle / "archive.sqlite"
    before = _regular(archive)
    if max_snapshot_bytes is not None and (max_snapshot_bytes < 1 or before[2] > max_snapshot_bytes):
        raise ValueError("Recovery snapshot exceeds the selected input byte budget")
    volume = _volume(volume_root)
    manifest = verify_backup(bundle)
    if expected_snapshot_sha256 is not None and _hash_argument(expected_snapshot_sha256) != manifest["archive"]["sha256"]:
        raise ValueError("Recovery snapshot does not match the selected SHA-256")
    if manifest["archive_schema"] not in (6, 7):
        raise ValueError("Day closure requires a schema-6 or schema-7 recovery snapshot")
    node = snapshot_node(manifest, node)
    dates = {}
    with closing(_readonly(archive)) as db:
        db.create_function("ori_day", 1, lambda value: parse_time(value).date().isoformat(), deterministic=True)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for kind, table in KINDS.items():
            if kind == "artifact" and table not in tables:
                continue
            stamp = "created_at" if kind == "artifact" else "started_at"
            # Draft sessions can also have imported measurements. Rotation only
            # selects days with a recorded end for every contributing session.
            incomplete = ("CASE WHEN s.state IN ('stopped','failed') AND s.ended_at<>'' THEN 0 ELSE 1 END"
                          if closed_only else "s.state='running'")
            query = (f"SELECT ori_day(r.{stamp}) AS day,count(*),max({incomplete}) "
                     f"FROM {table} r JOIN sessions s ON s.id=r.session_id GROUP BY day")
            for day, count, running in db.execute(query):
                if day >= upper.isoformat() or (lower is not None and day < lower.isoformat()):
                    continue
                data = dates.setdefault(day, {"sweep": 0, "observation": 0, "artifact": 0, "running": False})
                data[kind] = count
                data["running"] |= bool(running)
    if _regular(archive) != before:
        raise ValueError("Recovery snapshot changed during date discovery")
    known, same_snapshot, same_counts = set(), {}, {}
    if _catalog_path(catalog).exists():
        with _catalog(catalog) as db:
            history = db.execute("SELECT d.*,c.packed_bytes,c.packed_sha256 FROM segments d JOIN nodes n ON d.node=n.id "
                                 "LEFT JOIN copies c ON c.segment=d.sha256 AND c.volume=? AND c.retired=0 "
                                 "WHERE n.name=? AND d.day>=? AND d.day<?",
                                 (volume["id"], node, lower.isoformat() if lower else "0001-01-01", upper.isoformat()))
            for row in history:
                day = row["day"]
                if day in dates:
                    known.add(day)
                    data = dates[day]
                    coverage = "provisional" if data["running"] else "closed_sessions"
                    if row["snapshot_sha256"] == manifest["archive"]["sha256"]:
                        same_snapshot[day] = row
                    elif (not refresh_known and row["packed_sha256"] is not None and row["coverage"] == coverage
                          and all(row[k + "_count"] == data[k] for k in KINDS)):
                        same_counts[day] = row
    pending, skipped, requires_snapshot, older = [], 0, 0, 0
    for day, data in dates.items():
        if data["running"] and not as_of_snapshot:
            requires_snapshot += 1
            continue
        match = same_snapshot.get(day) or same_counts.get(day)
        if match is not None and _known_target_intact(volume, match["sha256"], match["packed_sha256"], match["packed_bytes"]):
            # Counts and lifecycle are a screening hint for insert-only writers.
            # The previous snapshot's watermark remains the only claim until reverified.
            skipped += 1
            older += int(day not in same_snapshot)
        else:
            pending.append((day in known, day))
    pending.sort()  # Newly encountered dates take precedence over old generations.
    selected = [day for _, day in pending[:max_days]]
    sealed = []
    if apply:
        for day in selected:
            sealed.append(_seal(catalog, bundle, day, volume, scratch=scratch, node=node,
                                as_of_snapshot=as_of_snapshot, manifest=manifest))
    return {"node": node, "snapshot_sha256": manifest["archive"]["sha256"], "sealed": sealed,
            "more_dates": len(pending) - len(sealed), "previously_covered": skipped,
            "ongoing_dates_requiring_opt_in": requires_snapshot}, selected, older


def close_days(catalog, bundle, volume_root, *, node, since=None, until=None, max_days=1,
               max_snapshot_bytes=None, refresh_known=False, as_of_snapshot=False, scratch=None):
    """Serial, restartable catch-up over a single sealed recovery snapshot."""
    result, _, _ = _day_batch(catalog, bundle, volume_root, node=node, since=since, until=until,
                             max_days=max_days, max_snapshot_bytes=max_snapshot_bytes, refresh_known=refresh_known,
                             as_of_snapshot=as_of_snapshot, scratch=scratch, apply=True)
    return result


def rotate_days(catalog, bundle, volume_root, *, node, keep_days=30, max_days=1, max_snapshot_bytes=None,
                refresh_known=False, scratch=None, apply=False, expected_snapshot_sha256=None):
    """Archive older closed UTC days. Never retire or truncate a working archive."""
    today = datetime.now(timezone.utc).date()
    if type(keep_days) is not int or not 1 <= keep_days < today.toordinal():
        raise ValueError("Keep a positive number of complete UTC days")
    cutoff = (today - timedelta(days=keep_days)).isoformat()
    batch, selected, older = _day_batch(
        catalog, bundle, volume_root, node=node, since=None, until=cutoff, max_days=max_days,
        max_snapshot_bytes=max_snapshot_bytes, refresh_known=refresh_known, as_of_snapshot=False,
        scratch=scratch, apply=apply, closed_only=True, expected_snapshot_sha256=expected_snapshot_sha256)
    # Constrain the report to dates, checksums and sizes. No paths, measurements or volume labels.
    copies = [{key: item[key] for key in ("day", "segment", "sqlite_bytes", "compressed_bytes")}
              for item in batch["sealed"]]
    raw = sum(item["sqlite_bytes"] for item in copies)
    packed = sum(item["compressed_bytes"] for item in copies)
    return {
        "mode": "apply" if apply else "plan", "keep_days": keep_days, "until_exclusive": cutoff,
        "snapshot_sha256": batch["snapshot_sha256"], "selected_days": selected, "sealed": copies,
        "pending_days": batch["more_dates"], "unclosed_days": batch["ongoing_dates_requiring_opt_in"],
        "already_verified": batch["previously_covered"] - older, "older_equal_counts": older,
        "sqlite_bytes": raw, "compressed_bytes": packed,
        "compression_saved_percent": round(100 * (raw - packed) / raw, 2) if raw else None,
        "source_bytes_removed": 0,
    }


def register(catalog, digest, volume_root, *, scratch=None):
    """Rebuild a lost catalog or update a volume's mount using a verified object."""
    volume = _volume(volume_root)
    with tempfile.TemporaryDirectory(prefix=".ori-register-", dir=_scratch(catalog, scratch)) as tmp:
        with _catalog(catalog, write=True, create=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            result, _ = _verify_and_register(db, volume, digest, Path(tmp))
            return result


def _available(volume, digest):
    try:
        _verified_file(volume, digest)
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _probe(volume, digest):
    try:
        mounted = _volume(volume["mount"])
        if mounted["id"] != volume["id"]:
            return "offline"
    except (OSError, ValueError, KeyError, TypeError):
        return "offline"
    return "available" if _available(volume, digest) else "missing"


def find(catalog, *, source_id=None, kind=None, session_id=None, stream_id=None, node=None, since=None,
         until=None, limit=100, offset=0, check_volumes=True):
    """Look up originals without loading them; since/until delimit a half-open UTC search window."""
    if kind is not None and kind not in KINDS:
        raise ValueError("Unknown history source kind")
    if not 1 <= limit <= 1000 or offset < 0:
        raise ValueError("Limit must be 1 to 1000 and offset nonnegative")
    terms, values = [], []
    for col, val in (("source_id", source_id), ("kind", kind), ("session_id", session_id), ("stream_id", stream_id),
                     ("n.name", node)):
        if val is not None:
            terms.append(col + "=?")
            values.append(val)
    first = utc_us(since) if since is not None else None
    last = utc_us(until) if until is not None else None
    if first is not None:
        terms.append("end_us>=?")
        values.append(first)
    if last is not None:
        terms.append("start_us<?")
        values.append(last)
    if first is not None and last is not None and first >= last:
        raise ValueError("Search start must precede the end")
    where = " WHERE " + " AND ".join(terms) if terms else ""
    with _catalog(catalog) as db:
        db.execute("BEGIN")
        rows = db.execute("SELECT s.*,n.name FROM sources s JOIN nodes n ON s.node=n.id" + where +
                          " ORDER BY start_us,kind,source_id,node LIMIT ? OFFSET ?", (*values, limit + 1, offset))
        records, generations = [], {}
        next_offset = None
        for row in rows:
            if len(records) == limit:
                next_offset = offset + limit
                break
            versions = []
            segments = db.execute("SELECT d.sha256 AS segment,d.snapshot_sha256,d.coverage,d.day,d.event_watermark,"
                                  "d.ingestion_watermark FROM source_segments r JOIN segments d ON r.segment=d.id "
                                  "WHERE r.source=? ORDER BY event_watermark DESC,ingestion_watermark DESC,"
                                  "(coverage='closed_sessions') DESC,snapshot_sha256", (row["id"],))
            for segment in segments:
                digest = segment["segment"]
                if digest not in generations:
                    copies = db.execute("SELECT v.* FROM volumes v JOIN copies c ON v.id=c.volume "
                                        "WHERE c.segment=? AND retired=0 ORDER BY v.label,v.id", (digest,))
                    generations[digest] = dict(segment, volumes=[dict(v) for v in copies])
                versions.append(generations[digest])
            if not versions:
                raise ValueError("Registered original has no verified segment")
            records.append({"id": row["source_id"], "kind": row["kind"], "session_id": row["session_id"],
                            "stream_id": row["stream_id"], "started_at": iso_utc(row["start_us"]),
                            "ended_at": iso_utc(row["end_us"]), "node": row["name"], "generations": versions})
    # A slow removable or network filesystem must not pin the catalog reader.
    for digest, generation in generations.items():
        for volume in generation["volumes"]:
            status = _probe(volume, digest) if check_volumes else "unprobed"
            volume.update(status=status, available=(status == "available" if check_volumes else None))
    for record in records:
        versions = record.pop("generations")
        selected = next((v for v in versions if any(copy["available"] for copy in v["volumes"])), versions[0])
        record.update(selected)
        record["other_generations"] = [v for v in versions if v is not selected]
    return {"records": records, "next_offset": next_offset}


def _copy_row(db, volume, digest, *, retired=False):
    return db.execute("SELECT packed_sha256 FROM copies WHERE segment=? AND volume=? AND retired=?",
                      (digest, volume["id"], int(retired))).fetchone()


def restore(catalog, digest, volume_root, destination):
    from .archive_storage import unpack_archive

    volume = _volume(volume_root)
    with _catalog(catalog) as db:
        if not _copy_row(db, volume, digest):
            raise ValueError("This volume has no registered copy of the segment")
    packed, _ = _verified_file(volume, digest)
    return unpack_archive(packed, Path(destination).expanduser().absolute(), expected_sha256=digest)


def _check_restored_folder(folder):
    info = folder.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISDIR(info.st_mode) or reparse or (os.name == "posix" and info.st_mode & 0o077):
        raise ValueError("Local restored-day directory must be private and unlinked")
    return info


def register_restored(catalog, digest, volume_root, *, max_bytes=None, scratch=None):
    """Explicitly restore into the node's fixed private reader directory and register only verified bytes."""
    from .archive_storage import unpack_archive

    volume = _volume(volume_root)
    digest = _hash_argument(digest)
    with _catalog(catalog, write=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        segment = db.execute("SELECT sqlite_bytes FROM segments WHERE sha256=?", (digest,)).fetchone()
        if not segment or not _copy_row(db, volume, digest):
            raise ValueError("This volume has no registered copy of the segment")
        if max_bytes is not None and (max_bytes < 1 or segment[0] > max_bytes):
            raise ValueError("Restored day exceeds the requested byte budget")
        # Explicit re-verification revokes a prior local proof first. A bad or
        # interrupted local restore remains unavailable to readers until verified.
        db.execute("CREATE TABLE IF NOT EXISTS local_restores(segment TEXT PRIMARY KEY REFERENCES segments(sha256))")
        db.execute("DELETE FROM local_restores WHERE segment=?", (digest,))
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        if not _copy_row(db, volume, digest):
            raise ValueError("Source volume registration changed before local restore")
        folder = _catalog_path(catalog).parent / "cold-restored"
        folder.mkdir(mode=0o700, exist_ok=True)
        _check_restored_folder(folder)
        _sync_directory(folder.parent)
        path = folder / (digest + ".sqlite")
        if not os.path.lexists(path):
            packed, _ = _verified_file(volume, digest)
            unpack_archive(packed, path, expected_sha256=digest)
        before = _regular(path)
        if (before[2] != segment[0] or path.lstat().st_nlink != 1 or
                any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))):
            raise ValueError("Expected a standalone, unlinked local measurement day")
        with _verified_day(path, digest, scratch=scratch) as (day, check_file):
            info = verify_segment(day)
            check_file(make_readonly=True)
            _sync_directory(folder)
            db.execute("INSERT INTO local_restores VALUES(?) ON CONFLICT DO NOTHING", (digest,))
            db.commit()
            return {**info, "segment": digest, "restored_bytes": segment[0], "path": str(path)}


@contextmanager
def _verified_day(path, expected_sha256, *, scratch=None, allow_retired=False):
    from .archive_storage import _transfer

    if expected_sha256 is None:
        raise ValueError("Unverified standalone day: supply --sha256 from the history catalog")
    expected = bytes.fromhex(_hash_argument(expected_sha256))
    size = _regular(path)[2]
    scratch = _directory(scratch) if scratch is not None else None
    with tempfile.TemporaryDirectory(prefix=".ori-read-day-", dir=scratch) as staging:
        if shutil.disk_usage(staging).free < size:
            raise OSError(f"Checking this day requires {size} available scratch bytes")
        with sealed_source(path) as (source, confirm):
            # A second SQLite open on the public name could resolve to a different
            # inode during a directory exchange. Query only this private byte copy.
            with tempfile.NamedTemporaryFile(dir=staging, suffix=".sqlite", delete=False) as copy:
                copied = _transfer(source, copy, limit=size)
            if copied != (size, expected):
                raise ValueError("Restored day checksum differs from the trusted segment SHA-256")
            confirm(expected)
            with closing(_readonly(Path(copy.name))) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                segment_info(db)
                checked = False

                def check_file(*, make_readonly=False):
                    nonlocal checked
                    try:
                        confirm(expected, make_readonly=make_readonly)
                    except (FileNotFoundError, ValueError):
                        # A local eviction can retire the public name after this
                        # reader has authenticated its independent copy. ENOENT
                        # may come from the child verifier, across its byte pipe.
                        if not allow_retired or make_readonly:
                            raise
                        try:
                            path.lstat()
                        except FileNotFoundError:
                            pass
                        else:
                            raise
                    checked = True

                yield db, check_file
                if not checked:
                    check_file()


def read_original(day_file, kind, source_id, *, expected_sha256=None, output=None, scratch=None):
    """Read an original after checking the entire standalone file against the catalog digest."""
    from .archive_snapshot import _observation, _sweep
    from .contracts import to_primitive
    from .panorama_events import _publish

    path = Path(day_file).expanduser().absolute()
    if kind not in KINDS or (output is not None and kind != "artifact"):
        raise ValueError("Select a source kind; only artifacts accept a binary output")
    with _verified_day(path, expected_sha256, scratch=scratch, allow_retired=True) as (db, check_file):
        db.row_factory = sqlite3.Row
        if kind == "sweep":
            row = db.execute("SELECT * FROM sweeps WHERE id=?", (source_id,)).fetchone()
            if row:
                return to_primitive(_sweep(row))
        elif kind == "observation":
            row = db.execute("SELECT o.*,p.level_bits_le FROM observations o LEFT JOIN ori_observation_level_bits p "
                             "ON p.observation_id=o.id WHERE o.id=?", (source_id,)).fetchone()
            if row:
                return to_primitive(_observation(row))
        else:
            row = db.execute("SELECT id,session_id,stream_id,schema_version,kind,mime_type,filename,sha256,created_at,"
                             "metadata_json,length(payload) AS bytes FROM instrument_artifacts WHERE id=?",
                             (source_id,)).fetchone()
            if row:
                result = dict(row)
                result["metadata"] = json.loads(result.pop("metadata_json"))
                if output is not None:
                    target = Path(output).expanduser().absolute()
                    with tempfile.TemporaryDirectory(prefix=".ori-artifact-", dir=target.parent) as tmp:
                        staged = Path(tmp) / "payload"
                        checksum = hashlib.sha256()
                        with staged.open("xb") as handle:
                            for offset in range(0, row["bytes"], CHUNK_BYTES):
                                data = db.execute("SELECT substr(payload,?,?) FROM instrument_artifacts WHERE id=?",
                                                  (offset + 1, CHUNK_BYTES, source_id)).fetchone()[0]
                                checksum.update(data)
                                handle.write(data)
                        if checksum.hexdigest() != row["sha256"]:
                            raise ValueError("Closed artifact checksum mismatch")
                        check_file()
                        _publish(staged, target)
                return result
    raise KeyError(f"{kind} original not in this UTC-day file: {source_id}")


def release_restored(catalog, digest, volume_root, *, scratch=None):
    """Remove one registered local cache file after a fresh restore from its retained volume."""
    from .archive_storage import unpack_archive

    digest = _hash_argument(digest)
    volume = _volume(volume_root)
    folder = _catalog_path(catalog).parent / "cold-restored"
    path = folder / (digest + ".sqlite")
    with _catalog(catalog, write=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        copy = _copy_row(db, volume, digest)
        if not copy:
            raise ValueError("This volume has no registered copy of the segment")
        registered = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='local_restores'").fetchone()
        if registered:
            registered = db.execute("SELECT 1 FROM local_restores WHERE segment=?", (digest,)).fetchone()
        if not registered:
            if os.path.lexists(path):
                raise ValueError("Existing file is not a registered local restore")
            return {"segment": digest, "volume": volume["id"], "removed_local_file_bytes": 0}
        folder_info = _check_restored_folder(folder)
        packed, packed_identity = _verified_file(volume, digest)
        with tempfile.TemporaryDirectory(prefix=".ori-release-day-", dir=_scratch(catalog, scratch)) as tmp:
            unpack_archive(packed, Path(tmp) / "verified.sqlite", expected_sha256=digest)
        if _digest(packed) != copy[0] or _verified_file(volume, digest)[1] != packed_identity:
            raise ValueError("The retained volume changed during independent restore")
        def check_retained():
            if _verified_file(volume, digest)[1] != packed_identity:
                raise ValueError("The retained volume changed before local release")

        removed = _retire_checked_file(path, digest, check_retained, sqlite_file=True, expected_parent=folder_info)
        db.execute("DELETE FROM local_restores WHERE segment=?", (digest,))
        return {"segment": digest, "volume": volume["id"], "removed_local_file_bytes": removed}


def transfer(catalog, digest, source_root, target_root, *, move=False, scratch=None):
    """Copy and independently restore. Explicit move may then retire only the managed compressed copy."""
    source, target = _volume(source_root), _volume(target_root)
    if source["id"] == target["id"]:
        raise ValueError("Choose two distinct initialized history volumes")
    with tempfile.TemporaryDirectory(prefix=".ori-transfer-", dir=_scratch(catalog, scratch)) as tmp:
        with _catalog(catalog, write=True) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                original = _copy_row(db, source, digest)
                retry = move and _copy_row(db, source, digest, retired=True) and _copy_row(db, target, digest)
                if not original and not retry:
                    raise ValueError("No registered copy on the requested source volume")
                if move:
                    path = _object(source, digest)
                    try:
                        source_folder = path.parent.lstat()
                    except FileNotFoundError:
                        source_folder = None  # May already have been retired before a crash.
                if not _available(target, digest):
                    packed, _ = _verified_file(source, digest)
                    _install(target, digest, packed, packed_sha=original["packed_sha256"] if original else None)
                result, verified = _verify_and_register(db, target, digest, Path(tmp))
            # The destination location is durable before a source pathname can disappear.
            if move:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    original = _copy_row(db, source, digest)
                    if not _copy_row(db, target, digest) or _verified_file(target, digest)[1] != verified:
                        raise ValueError("The verified destination changed before move completion")
                    _check_volume(source)
                    if original:
                        def check_retained():
                            _check_volume(source)
                            if _verified_file(target, digest)[1] != verified:
                                raise ValueError("The verified destination changed before source retirement")

                        if source_folder is not None:
                            _retire_checked_file(path, original["packed_sha256"], check_retained, prune_parent=True,
                                                 expected_parent=source_folder)
                        elif os.path.lexists(path.parent):
                            raise ValueError("Source directory appeared during move verification")
                        db.execute("UPDATE copies SET retired=1 WHERE segment=? AND volume=?",
                                   (digest, source["id"]))
            return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init-volume", help="Initialize an existing mounted directory")
    init.add_argument("volume")
    init.add_argument("label")
    close = commands.add_parser("close-day", help="Seal one past UTC day from a verified recovery bundle")
    for field in ("catalog", "bundle", "day", "volume"):
        close.add_argument(field)
    close.add_argument("--scratch")
    close.add_argument("--node", help="Stable operator-assigned name for this canonical archive lineage")
    close.add_argument("--as-of-snapshot", action="store_true",
                       help="Allow provisional coverage of a past UTC day in an ongoing session")
    batch = commands.add_parser("close-days", help="Seal a bounded number of past UTC dates from one recovery snapshot")
    for field in ("catalog", "bundle", "volume"):
        batch.add_argument(field)
    batch.add_argument("--node", required=True)
    batch.add_argument("--as-of-snapshot", action="store_true")
    batch.add_argument("--scratch")
    batch.add_argument("--since", help="First UTC date to consider")
    batch.add_argument("--until", help="Exclusive upper UTC date")
    batch.add_argument("--max-days", type=int, default=1)
    batch.add_argument("--max-snapshot-bytes", type=int)
    batch.add_argument("--refresh-known", action="store_true", help="Recheck equal-count dates from a new snapshot")
    rotate = commands.add_parser("rotate-days", help="Plan or seal closed UTC days outside the local working window")
    for field in ("catalog", "bundle", "volume"):
        rotate.add_argument(field)
    rotate.add_argument("--node", required=True)
    rotate.add_argument("--keep-days", type=int, default=30, help="Leave this many complete UTC days untouched")
    rotate.add_argument("--max-days", type=int, default=1)
    rotate.add_argument("--max-snapshot-bytes", type=int)
    rotate.add_argument("--expected-snapshot-sha256", help="Require the recovery snapshot hash shown by the plan")
    rotate.add_argument("--refresh-known", action="store_true", help="Recheck equal-count dates from a new snapshot")
    rotate.add_argument("--scratch")
    rotate.add_argument("--apply", action="store_true", help="Publish verified copies. Source data is never removed")
    search = commands.add_parser("find", help="Find original IDs and UTC intervals in the local catalog")
    search.add_argument("catalog")
    search.add_argument("--id", dest="source_id")
    search.add_argument("--kind", choices=KINDS)
    for field in ("session-id", "stream-id", "node", "since", "until"):
        search.add_argument("--" + field)
    search.add_argument("--limit", type=int, default=100)
    search.add_argument("--offset", type=int, default=0)
    read = commands.add_parser("read", help="Read a measurement or extract an artifact from a restored day")
    read.add_argument("day_file")
    read.add_argument("kind", choices=KINDS)
    read.add_argument("source_id")
    read.add_argument("--sha256", dest="expected_sha256", required=True, help="Trusted segment SHA-256 from find")
    read.add_argument("--output", help="New path for original binary artifact bytes")
    read.add_argument("--scratch", help="Temporary directory with space for one uncompressed day")
    for command in ("register", "register-restored", "release-restored", "restore", "copy", "move"):
        sub = commands.add_parser(command)
        sub.add_argument("catalog")
        sub.add_argument("segment")
        sub.add_argument("volume")
        if command in ("copy", "move", "restore"):
            sub.add_argument("destination")
        if command == "register-restored":
            sub.add_argument("--max-bytes", type=int, help="Maximum uncompressed day size")
        if command != "restore":
            sub.add_argument("--scratch")
    args = vars(parser.parse_args(argv))
    action = args.pop("action")
    try:
        if action == "init-volume":
            result = init_volume(args["volume"], args["label"])
        elif action == "find":
            result = find(**args)
        elif action == "read":
            result = read_original(**args)
        elif action == "close-day":
            result = close_day(args["catalog"], args["bundle"], args["day"], args["volume"],
                               scratch=args["scratch"], node=args["node"], as_of_snapshot=args["as_of_snapshot"])
        elif action in ("close-days", "rotate-days"):
            args["volume_root"] = args.pop("volume")
            result = (close_days if action == "close-days" else rotate_days)(**args)
        elif action == "register":
            result = register(args["catalog"], args["segment"], args["volume"], scratch=args["scratch"])
        elif action == "register-restored":
            result = register_restored(args["catalog"], args["segment"], args["volume"],
                                       max_bytes=args["max_bytes"], scratch=args["scratch"])
        elif action == "release-restored":
            result = release_restored(args["catalog"], args["segment"], args["volume"], scratch=args["scratch"])
        elif action == "restore":
            result = restore(args["catalog"], args["segment"], args["volume"], args["destination"])
        else:
            result = transfer(args["catalog"], args["segment"], args["volume"], args["destination"],
                              move=(action == "move"), scratch=args["scratch"])
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
        if action == "rotate-days":
            # Low-level validation errors may include source IDs, labels or paths.
            parser.exit(1, f"archive-history: rotation stopped ({type(error).__name__}). "
                        "Check snapshot, options, catalog and volume locally. Re-plan before retrying.\n")
        parser.exit(1, f"archive-history: {error}\n")
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
