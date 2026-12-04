"""Inspect node storage and preserve standalone SQLite snapshots in verified Zstandard files."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys
import tempfile

from ._sealed_archive_source import file_identity, regular_file as _regular, sealed_source
from .archive_disk_usage import compare_reports, disk_report as _inventory, mac_roots
from .panorama_events import _fresh, _publish
from .recovery_backup import CHUNK_BYTES, _artifacts, _integrity, _readonly


# Zstandard readers skip this frame, leaving an ordinary decompressible .zst.
# The packed stream and restored SQLite each have an independent SHA-256.
_METADATA = struct.Struct("<II8sQ32s32s")
_SKIPPABLE = 0x184D2A50
_FORMAT = b"ORISQL1\0"


def _open_zstd(stream, writing):
    try:
        from compression import zstd
    except ImportError:
        try:
            import zstandard
        except ImportError as error:
            raise RuntimeError("Install the archive extra (pip install '.[archive]') or use Python with compression.zstd") from error
        if writing:
            return zstandard.ZstdCompressor(level=3, write_checksum=True).stream_writer(stream, closefd=False)
        return zstandard.ZstdDecompressor(max_window_size=64 * 1024 * 1024).stream_reader(
            stream, read_across_frames=True, closefd=False)
    if writing:
        return zstd.open(stream, "wb", options={zstd.CompressionParameter.compression_level: 3,
                                                zstd.CompressionParameter.checksum_flag: 1})
    return zstd.open(stream, "rb", options={zstd.DecompressionParameter.window_log_max: 26})


def _transfer(reader, writer=None, *, limit=None):
    digest = hashlib.sha256()
    size = 0
    while True:
        block = reader.read(CHUNK_BYTES if limit is None else min(CHUNK_BYTES, limit - size + 1))
        if not block:
            return size, digest.digest()
        size += len(block)
        if limit is not None and size > limit:
            raise ValueError("Restored archive exceeds its declared size")
        digest.update(block)
        if writer is not None:
            writer.write(block)


def _verify_sqlite(path):
    with closing(_readonly(path)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA application_id").fetchone()[0] == 0x4F524948:
            from .archive_history import verify_segment
            verify_segment(db)
        else:
            tables = _integrity(db)
            for _ in _artifacts(db, tables):
                pass


def _read_metadata(source):
    header = source.read(_METADATA.size)
    if len(header) != _METADATA.size:
        raise ValueError("Incomplete archive header")
    magic, length, tag, size, digest, compressed_digest = _METADATA.unpack(header)
    if (magic, length, tag) != (_SKIPPABLE, _METADATA.size - 8, _FORMAT) or size < 512:
        raise ValueError("Unsupported archive header")
    return size, digest, compressed_digest


def _decode(packed, output, expected_sha256, *, expected_size=None):
    with packed.open("rb") as stream:
        compressed_bytes = os.fstat(stream.fileno()).st_size
        size, digest, compressed_digest = _read_metadata(stream)
        if expected_size is not None and size != expected_size:
            raise ValueError("Test copy size mismatch")
        if expected_sha256 is not None and digest.hex() != expected_sha256.lower():
            raise ValueError("Archive SHA-256 does not match the expected source")
        if _transfer(stream)[1] != compressed_digest:
            raise ValueError("Compressed archive checksum mismatch")
        if shutil.disk_usage(output.parent).free < size:
            raise OSError(f"Restoring this archive requires {size} available bytes")
        stream.seek(_METADATA.size)
        with _open_zstd(stream, False) as decoded, output.open("xb") as dest:
            restored = _transfer(decoded, dest, limit=size)
        if restored != (size, digest):
            raise ValueError("Restored SQLite size or checksum mismatch")
    _verify_sqlite(output)
    return {"sha256": digest.hex(), "source_bytes": size, "compressed_bytes": compressed_bytes}


def unpack_archive(source: Path, destination: Path, *, expected_sha256: str | None = None) -> dict:
    """Publish an independently checked SQLite file in a new destination."""
    source, destination = Path(source), Path(destination)
    _regular(source)
    _fresh(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".ori-unpack-") as staging:
        restored = Path(staging) / "restored.sqlite"
        report = _decode(source, restored, expected_sha256)
        _publish(restored, destination)
    return report


@contextmanager
def _node_source(source, *, stream=True):
    from .runtime_bridge import RuntimeBridgeError, _writer_lease

    lock_path = source.parent / ".ori-runtime" / "writer.lock"
    has_lease = os.path.lexists(lock_path)
    try:
        lease = _writer_lease(source.parent) if has_lease else nullcontext()
    except RuntimeBridgeError as error:
        raise ValueError("The node owner is active or unavailable; use a closed recovery snapshot") from error
    with lease, sealed_source(source, stream=stream) as (original, confirm):
        def check(digest):
            confirm(digest)
            if not has_lease and os.path.lexists(lock_path):
                raise ValueError("Node ownership changed while reading. Use a closed recovery snapshot.")
        yield original, check


def pack_archive(source: Path, destination: Path) -> dict:
    """Verify a full restoration before publishing. The caller supplies a closed snapshot."""
    source, destination = Path(source).absolute(), Path(destination)
    _fresh(destination)
    with (tempfile.TemporaryDirectory(dir=destination.parent, prefix=".ori-pack-") as staging,
          _node_source(source) as (original, confirm)):
        packed = Path(staging) / "snapshot.zst"
        restored = Path(staging) / "verified.sqlite"
        with packed.open("w+b") as stream:
            stream.write(bytes(_METADATA.size))
            with _open_zstd(stream, True) as encoded:
                size, digest = _transfer(original, encoded)
            stream.seek(_METADATA.size)
            compressed_digest = _transfer(stream)[1]
            stream.seek(0)
            stream.write(_METADATA.pack(_SKIPPABLE, _METADATA.size - 8, _FORMAT, size, digest, compressed_digest))
        report = _decode(packed, restored, digest.hex())
        confirm(digest)
        _publish(packed, destination)
    return report


def disk_report(roots, *, tables=False, verify_copies=False, scratch=None):
    report = _inventory(roots, tables=tables)
    report["verified_test_copies"] = []
    if verify_copies:
        for item in report["archives"]:
            path = Path(item["path"])
            packed = Path(str(path) + ".zst")
            if (item["scope"] != "tests" or item["detail_status"] not in {"tables", "schema", "dbstat_unavailable"}
                    or not packed.is_file() or (path.parent / "manifest.json").exists()):
                continue
            try:
                info = path.lstat()
                if info.st_nlink != 1:
                    continue
                packed_identity = file_identity(_regular(packed))
                with (_node_source(path, stream=False) as (_, confirm),
                      tempfile.TemporaryDirectory(prefix=".ori-check-copy-", dir=scratch) as staging):
                    copy = _decode(packed, Path(staging) / "verified.sqlite", None, expected_size=info.st_size)
                    confirm(bytes.fromhex(copy["sha256"]))
                    if (file_identity(_regular(packed)) != packed_identity
                            or file_identity(_regular(path)) != file_identity(info)):
                        raise ValueError("Test copy changed during verification")
                    blocks = getattr(info, "st_blocks", None)
                    report["verified_test_copies"].append({"path": str(path), "packed": str(packed),
                        "allocated_bytes": info.st_size if blocks is None else blocks * 512, **copy})
            except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
                report["errors"].append({"path": str(path), "error": str(error)})
    report["copy_verification_requested"] = verify_copies
    return report


def _show_disk(report):
    print("Категория               На диске, ГиБ   По длине, ГиБ   Из них WAL на диске, ГиБ")
    for name, sizes in report["by_scope"].items():
        wal = report["by_scope_kind"][name].get("wal", {}).get("allocated_bytes", 0)
        print(f"{name:<22} {sizes['allocated_bytes'] / 2**30:>13.3f} "
              f"{sizes['apparent_bytes'] / 2**30:>14.3f} {wal / 2**30:>22.3f}")
    for volume in report["volumes"]:
        print(f"На томе {volume['path']} доступно {volume['available_bytes'] / 2**30:.2f} ГиБ")
    for wal in report["largest_wals"][:5]:
        print(f"WAL   {wal['allocated_bytes'] / 2**30:.3f} ГиБ   {wal['scope']}   {wal['path']}")
    for archive in report["archives"]:
        print(f"{archive['path']}: {archive['main_bytes']} B, schema {archive.get('schema', '?')}, {archive['detail_status']}")
    if report["copy_verification_requested"]:
        reclaim = sum(item["allocated_bytes"] for item in report["verified_test_copies"])
        print(f"Распакованные тестовые базы с проверенной копией занимают {reclaim / 2**30:.3f} ГиБ")
    for scope, change in report.get("net_growth", {}).get("by_scope", {}).items():
        print(f"{scope}: изменение дискового расхода {change['net_bytes_per_day'] / 2**30:+.3f} ГиБ/сутки")
    print(f"Ошибок обхода {len(report['errors'])}. Полная разбивка по файлам, WAL, таблицам и индексам доступна с --json.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    audit = commands.add_parser("audit", help="Read-only disk inventory; --mac selects application-owned roots")
    audit.add_argument("--mac", action="store_true")
    audit.add_argument("--root", nargs=2, action="append", default=[], metavar=("SCOPE", "PATH"))
    audit.add_argument("--tables", action="store_true", help="Inspect SQLite table and index sizes on sealed files")
    audit.add_argument("--verify-copies", action="store_true", help="Read and verify neighboring packed copies of standalone test databases")
    audit.add_argument("--scratch", type=Path, help="Temporary directory for one unpacked test copy")
    audit.add_argument("--previous", type=Path, help="Compare with an earlier JSON inventory of the same roots")
    audit.add_argument("--json", action="store_true")
    for command in ("pack", "unpack"):
        operation = commands.add_parser(command)
        operation.add_argument("source", type=Path)
        operation.add_argument("destination", type=Path)
        if command == "unpack":
            operation.add_argument("--sha256", help="Expected uncompressed SHA-256 from an independent manifest")
    args = parser.parse_args(argv)
    try:
        if args.action == "audit":
            roots = [(scope, Path(path).expanduser()) for scope, path in args.root]
            if args.mac or (sys.platform == "darwin" and not roots):
                if sys.platform != "darwin":
                    parser.error("--mac requires the actual Mac")
                roots += mac_roots(Path.home())
            if not roots:
                parser.error("select --mac or give --root SCOPE PATH")
            report = disk_report(roots, tables=args.tables, verify_copies=args.verify_copies, scratch=args.scratch)
            if args.previous:
                report["net_growth"] = compare_reports(json.loads(args.previous.read_text(encoding="utf-8")), report)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                _show_disk(report)
            return 1 if report["errors"] else 0
        if args.action == "pack":
            result = pack_archive(args.source, args.destination)
        else:
            result = unpack_archive(args.source, args.destination, expected_sha256=args.sha256)
        print(json.dumps(result))
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
        parser.exit(1, f"Archive: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
