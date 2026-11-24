"""Read-only inventory for operator-selected archive, test and build directories."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import heapq
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

_SCOPES = {"working", "tests", "backups", "exports", "builds", "cache"}
_APP_NAMES = ("openradioinspector", "org.openradioinspector", "dvoynoyobzor", "spektrkomandy")


def mac_roots(home):
    """Limit automatic discovery to the application's own directories."""
    roots = []
    for scope, parent in (
        ("working", home / "Library/Application Support"),
        ("cache", home / "Library/Caches"),
        ("builds", home / "Library/Developer/Xcode/DerivedData"),
    ):
        if not parent.is_dir():
            continue
        for child in sorted(parent.iterdir()):
            if child.name.lower().startswith(_APP_NAMES) and not child.is_symlink():
                roots.append((scope, child))
    return roots


def _scope(parent, name):
    text = name.casefold()
    if text in {"backup", "backups", "recovery", "restore", "restores"} or text.startswith(("backup-", "restore-", "prior-node-")):
        return "backups"
    if text in {"exports", "export"}:
        return "exports"
    if text in {"target", "deriveddata", "node_modules", ".build"}:
        return "builds"
    if text in {"cache", "caches", ".cache"}:
        return "cache"
    if text.startswith(("mactests-", "threesourceduty-", "all-modes-", "diagnostic-")) or text == "tests":
        return "tests"
    return parent


def _kind(path):
    name = path.name.lower()
    for suffix, kind in (("-wal", "wal"), ("-shm", "shm"), ("-journal", "journal")):
        if name.endswith(suffix):
            return kind
    if path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
        return "sqlite"
    if path.suffix.lower() in {".wav", ".flac", ".pcm", ".caf", ".m4a"}:
        return "audio"
    if path.suffix.lower() in {".zst", ".zip", ".gz", ".xz", ".tar", ".orifield"}:
        return "packages"
    return "other"


def _sidecar_exists(path):
    return any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))


def _relocation_info(path):
    # On POSIX a raw descriptor for an SQLite inode can release all of the
    # caller's locks when closed. Inspect a possible pointer in its own process.
    if path.name != "sessions.sqlite3":
        return None
    helper = Path(__file__).with_name("_archive_selection_probe.py")
    result = subprocess.run([sys.executable, "-I", "-B", str(helper), str(path)],
                            check=True, capture_output=True, timeout=15)
    return json.loads(result.stdout)


def _archive_info(path, info, tables):
    result = {"path": str(path), "main_bytes": info.st_size}
    for kind in ("wal", "shm", "journal"):
        try:
            side = Path(str(path) + "-" + kind).lstat()
            result[kind + "_bytes"] = side.st_size if stat.S_ISREG(side.st_mode) else None
        except FileNotFoundError:
            result[kind + "_bytes"] = 0
    if path.name == "sessions.sqlite3" and (path.parent / ".ori-runtime" / "archive-location.json").is_file():
        selection = _relocation_info(path)
        if selection:
            result.update(selection)
            return result
    if _sidecar_exists(path):
        result["detail_status"] = "active_or_unsealed"
        return result
    try:
        uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            result.update(schema=db.execute("PRAGMA user_version").fetchone()[0],
                          logical_bytes=db.execute("PRAGMA page_count").fetchone()[0] * page_size,
                          freelist_bytes=db.execute("PRAGMA freelist_count").fetchone()[0] * page_size,
                          detail_status="schema")
            if tables:
                try:
                    rows = db.execute("""
                        SELECT p.name, COALESCE(s.type,'internal'), sum(p.pgsize) AS bytes
                        FROM dbstat AS p LEFT JOIN sqlite_schema AS s ON s.name=p.name
                        GROUP BY p.name,s.type ORDER BY bytes DESC,p.name
                    """)
                    result["objects"] = [{"name": name, "kind": kind, "bytes": size} for name, kind, size in rows]
                    result["detail_status"] = "tables"
                except sqlite3.OperationalError as error:
                    if "no such table: dbstat" not in str(error):
                        raise
                    result["detail_status"] = "dbstat_unavailable"
        after = path.lstat()
        if _sidecar_exists(path) or (info.st_ino, info.st_size, info.st_mtime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns):
            return {"path": str(path), "main_bytes": after.st_size, "detail_status": "changed_during_audit"}
    except sqlite3.Error as error:
        result.update(_relocation_info(path) or {"detail_status": "unreadable", "error": str(error)})
    except OSError as error:
        result.update(detail_status="unreadable", error=str(error))
    return result


def _counter():
    return {"files": 0, "apparent_bytes": 0, "allocated_bytes": 0}


def compare_reports(previous, current):
    """Net growth of the same private roots (including copies and removals)."""
    if (not isinstance(previous, dict) or previous.get("version") != 1
            or previous.get("errors") != [] or current["errors"]):
        raise ValueError("Two complete disk inventories of version 1 are required")
    roots = previous.get("roots")
    if (not isinstance(roots, list) or not all(isinstance(row, (list, tuple)) and len(row) == 2
            and all(isinstance(part, str) for part in row) for row in roots)):
        raise ValueError("Invalid inventory roots")
    if sorted(map(tuple, roots)) != sorted(map(tuple, current["roots"])):
        raise ValueError("Cannot compare different inventory roots")
    scopes = previous.get("by_scope")
    if not isinstance(scopes, dict) or any(
            name not in _SCOPES or not isinstance(counts, dict)
            or type(counts.get("allocated_bytes")) is not int or counts["allocated_bytes"] < 0
            for name, counts in scopes.items()):
        raise ValueError("Invalid inventory totals")
    if not isinstance(previous.get("observed_at"), str):
        raise ValueError("Missing inventory timestamp")
    start = datetime.fromisoformat(previous["observed_at"])
    end = datetime.fromisoformat(current["observed_at"])
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Inventory timestamps need a UTC offset")
    seconds = (end - start).total_seconds()
    if seconds <= 0:
        raise ValueError("The previous inventory must precede the current one")
    changes = {}
    for scope in sorted(previous["by_scope"].keys() | current["by_scope"].keys()):
        old = previous["by_scope"].get(scope, {}).get("allocated_bytes", 0)
        new = current["by_scope"].get(scope, {}).get("allocated_bytes", 0)
        changes[scope] = {"delta_bytes": new - old, "net_bytes_per_day": round((new - old) * 86400 / seconds)}
    return {"elapsed_seconds": seconds, "by_scope": changes}


def disk_report(roots, *, tables=False):
    """Report logical files and filesystem blocks separately without following links or mounts."""
    paths = {}
    for scope, root in roots:
        if scope not in _SCOPES:
            raise ValueError(f"Unknown scope {scope!r}; choose one of {', '.join(sorted(_SCOPES))}")
        paths.setdefault(Path(root).absolute(), scope)
    selected_roots = sorted((scope, str(path)) for path, scope in paths.items())
    for path, scope in tuple(paths.items()):
        if _kind(path) == "sqlite" and not path.is_symlink():
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(str(path) + suffix)
                if os.path.lexists(sidecar):
                    paths.setdefault(sidecar, scope)
    by_scope, by_kind = defaultdict(_counter), defaultdict(_counter)
    by_scope_kind = defaultdict(lambda: defaultdict(_counter))
    archives, errors = [], []
    visited_dirs, linked_files, volumes = set(), set(), {}
    selected_files, counted_sqlite_files = set(), set()
    largest_wals = []
    links_skipped = 0
    allocation_estimated = False

    def visit(root, scope, device):
        nonlocal links_skipped, allocation_estimated
        stack = [(root, scope)]
        while stack:
            path, group = stack.pop()
            try:
                info = path.lstat()
                if info.st_dev != device:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    links_skipped += 1
                    continue
                key = (info.st_dev, info.st_ino)
                if stat.S_ISDIR(info.st_mode):
                    if key in visited_dirs:
                        continue
                    visited_dirs.add(key)
                    with os.scandir(path) as entries:
                        for entry in entries:
                            stack.append((Path(entry.path), _scope(group, entry.name) if entry.is_dir(follow_symlinks=False) else group))
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if path.name == "archive-location.json" and path.parent.name == ".ori-runtime":
                    pointer = path.parent.parent / "sessions.sqlite3"
                    if pointer.is_symlink() or not pointer.is_file():
                        errors.append({"path": str(pointer), "error": "Selected archive pointer is missing or unsafe"})
                # A specifically selected path has priority over its containing root.
                if path in paths and path != root:
                    continue
                if info.st_nlink > 1:
                    if key in linked_files:
                        continue
                    linked_files.add(key)
                kind = _kind(path)
                if kind in {"sqlite", "wal", "shm", "journal"}:
                    if path in counted_sqlite_files:
                        continue
                    counted_sqlite_files.add(path)
                blocks = getattr(info, "st_blocks", None)
                allocation_estimated |= blocks is None
                allocated = info.st_size if blocks is None else blocks * 512
                volumes[device]["selected_files_allocated_bytes"] += allocated
                if kind == "wal":
                    entry = (allocated, str(path), group, info.st_size, info.st_mtime)
                    if len(largest_wals) < 10:
                        heapq.heappush(largest_wals, entry)
                    else:
                        heapq.heappushpop(largest_wals, entry)
                for counter in (by_scope[group], by_kind[kind], by_scope_kind[group][kind]):
                    counter["files"] += 1
                    counter["apparent_bytes"] += info.st_size
                    counter["allocated_bytes"] += allocated
                if kind == "sqlite":
                    archive = _archive_info(path, info, tables)
                    archive["scope"] = group
                    archives.append(archive)
                    if "selected_database" in archive:
                        selected_files.add((Path(archive["selected_database"]), group))
                    if "error" in archive:
                        errors.append({"path": str(path), "error": archive["error"]})
            except (OSError, subprocess.SubprocessError) as error:
                errors.append({"path": str(path), "error": str(error)})

    def survey(path, scope):
        nonlocal links_skipped
        try:
            info = path.lstat()
            if not stat.S_ISLNK(info.st_mode):
                if info.st_dev not in volumes:
                    usage = shutil.disk_usage(path if path.is_dir() else path.parent)
                    volumes[info.st_dev] = {"path": str(path), "capacity_bytes": usage.total, "used_bytes": usage.used,
                                             "available_bytes": usage.free, "selected_files_allocated_bytes": 0}
                visit(path, scope, info.st_dev)
            else:
                links_skipped += 1
        except OSError as error:
            errors.append({"path": str(path), "error": str(error)})
    for path in sorted(paths, key=lambda p: (-len(p.parts), str(p))):
        survey(path, paths[path])
    followed = set()
    while selected_files:
        path, scope = selected_files.pop()
        if path in followed:
            continue
        followed.add(path)
        survey(path, scope)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            if os.path.lexists(sidecar):
                survey(sidecar, scope)
    selected_roots = sorted(set(selected_roots) | {("selected", str(path)) for path in followed})
    return {"version": 1, "observed_at": datetime.now(timezone.utc).isoformat(),
            "roots": selected_roots,
            "by_scope": dict(sorted(by_scope.items())), "by_kind": dict(sorted(by_kind.items())),
            "by_scope_kind": {scope: dict(sorted(kinds.items())) for scope, kinds in sorted(by_scope_kind.items())},
            "largest_wals": [
                {"path": name, "scope": scope, "allocated_bytes": allocated, "apparent_bytes": size,
                 "modified_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat()}
                for allocated, name, scope, size, stamp in sorted(largest_wals, reverse=True)],
            "archives": sorted(archives, key=lambda item: item["path"]), "volumes": list(volumes.values()),
            "symlinks_skipped": links_skipped, "allocation_estimated": allocation_estimated, "errors": errors}
