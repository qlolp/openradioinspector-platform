# Compact panorama events

Schema 7 stores each acquired frequency and level vector once, in the canonical `sweeps` row. HTTP ingestion receipts, live events, durable SSE replay, resume cursors, recent events after restart and source exports retain the full `sweep.received` contract. Sequence numbers, sweep IDs, stream ownership, UTC intervals, units, signed zero, binary64 precision and event-specific metadata survive replay.

## Select a format

The native node and Python server select schema 7 when starting with an empty working archive. An existing v6 archive continues recording in v6. Existing v7 archives keep recording in v7. Shadow mode opens no archive writer. The same startup selection applies to local and supervised writers. On Windows the native executable is `ori-core.exe`.

```sh
ori-core --mode live --data-dir /private/node
```

To prepare an empty file separately, run `ori-core archive-init-compact NEW.sqlite` or `python -m radioinspector.panorama_events init NEW.sqlite`. The destination directory must exist. Both commands publish a complete standalone SQLite file and refuse an existing destination, symlink or SQLite sidecar. The low-level Rust and Python archive constructors retain their original creation defaults for explicit legacy fixtures and benchmarks. Both accept the strict creation option `compact_sweep_events`. Older v6-only writers reject SQLite `user_version=7`.

## Convert an existing v6 working archive

Stop acquisition and the node, record the final event cursor and retain the source with its SQLite sidecars. Use a fresh destination on a trusted disk with space for the source-sized copy, SQLite's journal and its temporary vacuum file.

```sh
ori-core archive-compact --stopped /private/node/sessions.sqlite3 /private/node/compact.sqlite3
```

The Python command is `python -m radioinspector.panorama_events compact --stopped SOURCE-v6.sqlite NEW.sqlite`. Both copy one committed snapshot through SQLite's backup API, including the WAL. They compact an event when its source ID, owner, stream, unit, UTC interval and both vector arrays agree. Custom payloads or numerically different arrays, including a change in zero's sign, retain the full original event. Matching arrays are removed from the payload while other fields survive. Processing uses bounded event windows. The output is vacuumed, checked for integrity, foreign keys, references and legacy cursor positions, then synced and exclusively published. The stopped mode checkpoints the exclusively owned v6 source before publishing the new v7. An online preview can omit `--stopped`. Later commits then belong to the original source.

For a direct core, select the new file inside the same node directory with `--database /private/node/compact.sqlite3`. For a supervised service, keep it stopped, retain the original standalone v6 under a new name on the selected volume, and move the complete v7 copy to that volume's original `sessions.sqlite3` path. Keep the node's existing directory and volume registration. Reopen with the updated service, verify its last source ID and replay through the recorded cursor before resuming acquisition. Retain the original v6 and verified recovery bundle.

## Storage and validation

The schema marker consists of `PRAGMA user_version=7` and the nullable foreign key `events.ori_sweep_ref_v1 REFERENCES sweeps(id)`. Both parts must agree. A compact ingestion transaction commits the canonical sweep, chronological and ingestion indexes, and its event together with WAL synchronous FULL.

For a referenced row, `payload_json` is a two-element JSON array. The first element is the lowercase SHA-256 of the exact UTF-8 `sweeps.frequencies_json` text, one zero byte, and the exact UTF-8 `sweeps.levels_json` text. The second element is the original event payload with only `sweep.frequencies_hz` and `sweep.levels` omitted. All other fields retain their original values, including unknown keys in the payload, sweep and interval. A row with a NULL reference stores its full JSON object with the existing event representation.

Readers resolve references by sweep primary key within the event query's SQLite snapshot. They check the event type, sweep ID, session, stream, interval, unit, missing vector fields and vector checksum before inserting the arrays into the public payload. A dangling ID, mismatched source, damaged vector, malformed frame or unsupported schema produces an error. A missing reference on a framed row fails full-object decoding. Normal startup checks the schema, and replay validates each reference when read. Recovery verification and materialization validate the entire reference history.

The project's storage forecast samples the last 128 sweeps in ingestion order for its session and analyzer stream. It measures the stored array lengths and takes the earliest UTC start and latest UTC end within that sample, including historical imports with offset timestamps. Positive logical archive growth over at least five seconds can raise the estimate. Without a measured rate or a validated startup estimate, the rate, daily projection and retention estimate remain unknown.

## Rollback, recovery and export

Stop the node to establish a final cutover watermark. Materialize the **current v7** so the v6 rollback includes every committed observation, sweep and event written after conversion. A live materialization captures a consistent read snapshot including committed WAL pages. Subsequent commits belong to the original archive. Choose a new path on a filesystem with enough free space for the expanded database and SQLite's temporary journal.

```sh
ori-core archive-materialize /private/node/sessions.sqlite3 /private/rollback/sessions-v6.sqlite3
```

For a stopped archive whose main file will be renamed, pass `archive-materialize --stopped SOURCE.sqlite NEW.sqlite`. This mode needs write access to the source. SQLite takes an exclusive lock, copies the committed snapshot, checkpoints the WAL and closes its own sidecars. A competing reader or writer can prevent the operation. Keep the service stopped through the final replacement. The source retains its original schema and the destination uses v6.

The Python equivalent is `python -m radioinspector.panorama_events materialize [--stopped] SOURCE.sqlite NEW.sqlite`. Both commands make a private staged copy, materialize every referenced event, remove the reference column, set schema 6, run integrity checks, sync the standalone database and publish it exclusively. Publication uses same-filesystem hard links and requires support in the destination directory, as on ext4 and NTFS. Source rows and source WAL contents stay under SQLite's ownership. An invalid reference, existing output or stale output sidecar aborts the operation. Select the new database when starting the previous core.

A private recovery bundle preserves its source schema and credentials. Restoring a schema-7 bundle produces a schema-7 archive for the updated readers. Portable SQLite export materializes events as schema 6 and applies its existing credential and automatic-action sanitization. The research worker accepts sealed schema-6 and marked schema-7 recovery snapshots and reads canonical source vectors directly.

### Rehearse with an older v6-only core

```sh
python tools/release/check_archive_format_rollback.py \
  --previous-core /private/previous/ori-core --previous-sha256 "$PREVIOUS_CORE_SHA256" \
  --current-core /private/current/ori-core
```

The rehearsal uses disposable node directories, a pinned older executable in its supported replay mode, and the updated executable in live mode with synthetic HTTP inputs. A Linux run with the retained v6-only core at revision `51a3a4121cb8774653e84e4434f26662344f59aa` (binary SHA-256 `2798f0d7df112ac6ec4a27f8521900a3893900ca9fd3d4bfbd5c8a84a85c245d`) passed. That core rejected v7 explicitly. It then opened the v6 materialization, replayed both the four original events and the two recorded after conversion, and wrote a third sweep and observation. The updated core reopened that v6 and read all eight events. The checks compare the source IDs, UTC bounds, exact level bits and extended metadata returned by both executables. This exercise used local software on Linux. Separate installed-platform and hardware checks cover the actual operator workflow.

## Reproduce storage measurements

The benchmark writes 512 distinct synthetic sweeps with equal-width integer-Hz grids, deterministic four-decimal-place dBm levels (seed 42), fixed-size batches of eight and durable SQLite commits. It measures page growth from a checkpointed session baseline, live WAL file size and the final main file after a truncating checkpoint. Python disables automatic checkpoints during this observation. The Rust run holds a read snapshot to expose WAL headroom while its production writer and maintenance worker operate. Release services use their normal checkpoint policies.

```sh
python -m benchmarks.ori_bench.panorama_storage --sweeps 512 --points 290 --batch 8
python -m benchmarks.ori_bench.panorama_storage --sweeps 512 --points 4096 --batch 8
cargo build --locked -p ori-archive --example panorama_storage
python -m benchmarks.ori_bench.panorama_storage --sweeps 512 --points 290 --batch 8 --native target/debug/examples/panorama_storage
python -m benchmarks.ori_bench.panorama_storage --sweeps 512 --points 4096 --batch 8 --native target/debug/examples/panorama_storage
```

Use the Cargo target directory for the example executable if the workspace sets `CARGO_TARGET_DIR`. The following synthetic Linux measurements predate the per-stream observation index. Every WAL measured zero bytes after the final checkpoint. Current Python v7 sizes with the index and a verified compressed round trip are in the [disk operations guide](archive-disk-operations.md).

| Writer | Points | Schema | Logical growth per sweep (B) | Live WAL (B) | Checkpointed main (B) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Python | 290 | 6 | 12,856 | 12,318,832 | 6,881,280 |
| Python | 290 | 7 | 7,112 | 9,517,232 | 3,940,352 |
| Python | 4096 | 6 | 157,416 | 86,940,272 | 80,896,000 |
| Python | 4096 | 7 | 79,304 | 46,696,112 | 40,902,656 |
| Rust | 290 | 6 | 12,944 | 12,949,192 | 6,934,528 |
| Rust | 290 | 7 | 7,216 | 10,205,272 | 4,001,792 |
| Rust | 4096 | 6 | 157,504 | 87,657,152 | 80,949,248 |
| Rust | 4096 | 7 | 79,408 | 47,384,152 | 40,964,096 |

Storage varies with level precision, metadata, batch size and checkpoint policy. Live Raspberry Pi media and Windows hardware require separate capacity and sustained-acquisition measurements.

The mixed AR-DV1, tinySA and RF Explorer experiment compares additional encodings against native v7 and measures lossless replay and occupancy on the same source data. [Archive format trials](archive-format-trials.md)
