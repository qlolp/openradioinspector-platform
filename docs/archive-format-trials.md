# Mixed-instrument archive format trials

New working nodes use schema 7. On this synthetic three-instrument workload, sharing observation payloads and repeated frequency grids reduced whole database growth by **33.36%** relative to v7. Storing levels as uncompressed IEEE 754 binary64 added no further page savings. The additional encodings run only in the offline benchmark. A production change still needs a native writer, recovery and upgrade coverage, and sustained operator-load acceptance.

## Workload and results

The native archive writer recorded 128 tinySA-shaped sweeps of 290 points, 128 RF Explorer survey windows of 112 points and 1,024 AR-DV1 receiver observations. The receiver and RF Explorer indexes contained all 1,024 cyclic scan points and 128 survey tiles. The generator uses seed 42, two sweep sources and eight receiver sources per cycle. It includes separate native units, non-ASCII IDs, microsecond UTC intervals, metadata from a synthetic readback transcript, event-only fields, integers above 2⁵³, signed zero, adjacent binary64 values and a subnormal level. Instrument input is authored test data.

Every experiment starts from the same sealed v7 file, vacuums the complete database with its indexes and subtracts the **same 495,616-byte initialized native archive with the per-stream observation index**. The growth column includes experimental schema overhead. Results below came from one x86-64 Linux run using tmpfs, native bundled SQLite 3.54.1 and Python 3.12 with SQLite 3.53.1. Replay latency covers decoding, reference validation and fingerprinting a 32-event page. Occupancy latency covers reading 16 same-stream sweeps and computing their per-bin exceedance counts and acquisition-window coverage.

| Offline representation | Whole file, B | Growth, B | Growth saved | Replay p95, ms | Occupancy p95, ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Native v7 baseline | 5,689,344 | 5,193,728 | 0.00% | 2.157 | 4.129 |
| Observation event reference | 4,464,640 | 3,969,024 | 23.58% | 3.595 | 3.922 |
| Shared sweep grid | 5,181,440 | 4,685,824 | 9.78% | 2.566 | 4.562 |
| Binary64 levels | 5,689,344 | 5,193,728 | 0.00% | 4.019 | 11.874 |
| Observation reference and shared grid | 3,956,736 | 3,461,120 | 33.36% | 4.443 | 8.058 |
| Observation reference, shared grid and binary64 | 3,956,736 | 3,461,120 | 33.36% | 5.903 | 6.640 |

Each variant reproduced the exact canonical source fields, stored observation precision bits, original JSON vectors, all 1,281 durable events and both occupancy results. The comparison checks every source by ID and every event in cursor order against the v7 snapshot. A fresh native run assigns its own event publication timestamps. The source SHA-256 was `b418417ecf0b994d5155312e6019018ac9cc807c403bb61504eb2b41df907693` and the occupancy SHA-256 was `ee86acae8cd1daabb69e7a6c426ea6680d36bb51a4e0406f9836a3e1d3518b2d`.

The observation experiment removes canonical fields from `observation.received`, keeps event-specific overrides, and checks a source digest during replay. Its individual saving falls below the 30% whole-growth requirement. Shared grids preserve exact integer-Hz JSON per distinct grid and also fall below the threshold on their own. The binary trial packs all 256 level arrays exactly, including the sign bit of zero. It keeps the original text whenever binary64 cannot reproduce the source's exact JSON representation and v7 checksum. On this RF and receiver workload the binary trial bought no additional disk pages.

Observation references with shared grids meet the space threshold in this workload. Both the measured replay and occupancy times for that pairing increased. These are Python offline reader timings on a shared Linux machine. Native ingestion at the target rate, user-interface latency, backup and history under load, device performance, migration and rollback of such a format still need verification. The acceptance run requires 18,000 offered records at 10/s for 30 minutes with simultaneous backup and history, p95 UI response at most 100 ms, ACK at most 200 ms, commit-to-render at most 250 ms, and at least 30 frames/s.

## Rollback rehearsal for the v8 candidate

The `observation_and_grid` trial now reopens its disposable file after timing, with foreign keys enabled and the experimental schema marker 9007. In a single transaction it expands exact frequency grids, verifies the observation source digests, reapplies event overrides and removes the experimental fields. It checks SQLite integrity, foreign keys, source fingerprints, cursor-ordered replay, event count and both occupancy summaries against the original v7 run. Only a match restores the v7 marker. Failure rolls back the transaction. The JSON report records the resulting fingerprints and event count under `results.observation_and_grid.rollback_v7`.

A second 128-cycle run on Apple silicon with the native v7 fixture measured 5,263,360 bytes of growth for v7 and 3,518,464 bytes for the candidate (33.15% saved). Replay p95 rose from 0.974 to 1.620 ms per 32 events. Occupancy p95 was 2.273 and 2.191 ms respectively. All 1,281 events matched after rollback, as did the source and occupancy fingerprints. This check covers logical equivalence for the synthetic workload. Production continues to use the existing schema and needs separate native migration, recovery and load testing.

## Reproduce

```sh
cargo build --locked -p ori-archive --example archive_format_fixture
python -m benchmarks.ori_bench.archive_format_trial \
  --native target/debug/examples/archive_format_fixture --cycles 128
python -m unittest benchmarks.tests.test_archive_format_trial
```

Use the example executable in the configured Cargo target directory. The command prints source, replay and occupancy hashes for every variant, whole-file growth and the measured latencies. It creates a temporary directory, gives experimental copies an unsupported schema marker, and removes them after the comparison. See the operational conversion and rollback commands for schema 6 and 7. [Compact panorama events](compact-panorama-events.md)
