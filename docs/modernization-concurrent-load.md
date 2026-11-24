# Concurrent background work on one replay Core

This trusted operator fixture composes the existing benchmark producer and
three passive Chromium clients with one Core backup, one live raw NDJSON export
and one real public History summary job. It adds no production HTTP route or
`ori-core` command, creates no instrument transport, and enables no native audio
device. Uploaded closed PCM remains part of the original producer workload.

The default workload remains 1,800 real seconds, 18,000 sweeps of 4,096 points,
18,000 receiver observations and 86,400,000 PCM frames in 180 closed WAVs. The
original producer ledger, queue, offered denominator, verification, 10-second
request timeout, 600-second bulk timeout and 60-second drain are unchanged.
`--smoke-seconds` explicitly selects a smaller functional exercise and cannot
establish the thirty-minute reference result.

## Build and trusted worker policy

Build the example from the same reviewed source as Core, then copy the executable
to an immutable operator-selected path outside the build cache. No build,
package installation, browser download or cache creation is performed by the
Python wrapper.

```sh
cargo build --locked -p ori-core --release --example benchmark_background
```

Supply an absolute installed research Python. The example uses production
`main.rs`'s exact trusted `WorkerSpec`: `PYTHON -I -B -m
radioinspector.research_rpc`, empty explicit environment, 30,000 ms deadline,
and either a delegated cgroup with hard memory required or an explicitly
selected best-effort policy. Core's existing History binding changes only the
worker module to `-I -B -m ori_research`. Missing worker/containment is an error,
not a scientific stub or an automatic fallback. The report records the selected
executable SHA-256, argv, policy and the actual History result's enforcement.

```sh
ORI_PLAYWRIGHT_MODULE=/absolute/installed/playwright/index.mjs \
ORI_BROWSER_EXECUTABLE=/absolute/installed/chromium \
python -m benchmarks.ori_bench.concurrent \
  --candidate /absolute/immutable/benchmark_background \
  --analysis-python /absolute/research-venv/bin/python \
  --research-cgroup /absolute/delegated/research-cgroup \
  --observer-node /absolute/installed/node \
  --output-dir /new/disposable/concurrent-001
```

On a host without the delegated hard limits, the operator may instead explicitly
select `--research-best-effort`. That choice is recorded and does not establish
hard memory or physical I/O enforcement. The existing observer uses the supplied
local Playwright/browser installation and its existing explicit loopback consent
and owned-project selection. It never arms a project or starts a device worker.

## Ownership, bounds and evidence

The wrapper uses the existing `OwnedCandidate`/`OwnedCommand` owner, readiness
validation, immutable binary check, private nonce stop request and stdin EOF
lifeline. Its narrow fixture-profile hook selects the example instead of the
production CLI. A validated private marker delivers exactly one `B` byte to the
example's stdin; another byte is rejected. The example owns one replay Core,
normal loopback listener, bounded stdin reader, original `BackupCancellation`
and retained backup task. EOF requests shutdown/cancellation and all original
backup, serving, input and Core cleanup work is JOINED before success. Failed
cleanup never becomes a graceful-close receipt.

At the default midpoint, measured from the producer's first committed source,
the controller requests one backup and opens one raw export. After their actual
receipts/data are observed, it submits one `POST /api/v1/history/jobs` summary
request over the first minute of original sweep timestamps. It polls the
existing public job/status/result paths; it computes no scientific result and
issues no SQL. Source size is bounded by the existing History policy.

The live export streams the existing session `archive/export.ndjson` path with
an 8 GiB total bound, 16 MiB frame bound and the original bulk socket timeout.
It verifies every source ID, integer Hz, raw unit, UTC interval and f64 bits with
the original producer's `measurement_hash`. It requires declared stable boundary
and count headers, rejects duplicate/missing/partial records, and records only
counts, maximum frame size and the actual NDJSON SHA-256. Its midload snapshot
does not claim all final planned inputs; the unchanged producer separately
verifies those inputs after production.

Passing overlap requires an observed running backup receipt, a raw cursor that
has delivered a verified original, a running real History job, and actual shared
QoS diagnostics with at least three registered owners and no pressure/cleanup
failure. Three submitted requests alone cannot pass. The bounded report records
source boundaries, operation windows, phase transitions, worker enforcement,
QoS samples and background errors. Missed or unavailable overlap stays failed
or unmeasured, including short smoke runs. No operation is repeated to manufacture
an overlap sample.

After producer verification and all background work, the original Core closes
through its owner. A separate owned invocation of the same example then calls
public `verify_backup` and `restore_backup` into a new, separate database path;
it opens no Core, listener or instrument. Manifest/SHA/count equality and process
JOIN are required. There is exactly one backup bundle and one restored database,
with no periodic copies and no deletion of raw data. Reserve sufficient space
for the original archive and both copies. Different paths on the same host do
not prove independent physical media.

`report.json` is the composed result; `producer/report.json` and its original
ledger retain the unchanged source evidence. All runtime artifacts must be in a
new directory outside Git worktrees. The original managed adapter and descendants
can be sampled, but Core-only RSS, Pi acceptance, physical RF/hardware operation,
and physical backup-carrier independence are not inferred from that tree.

## Verification status

Python source/AST and corruption/ownership-contract unit tests can be checked
without a Core build:

```sh
python -m unittest benchmarks.tests.test_concurrent \
  benchmarks.tests.test_endurance benchmarks.tests.test_benchmarks
```

### Linux reference with cursor-paged history, 24 November 2026

The production WebUI from `10b140f2e8aa93a28796ed26c72e41cab797795a` and the optimized native benchmark candidate (SHA-256 `eb7aa5b99b4f46267d00d6d495fc908c8cc3d0117043e6db5438bdafac588366`) ran the real-time reference with three Chromium clients. The host was Linux x86_64 using tmpfs for this synthetic archive. Production lasted 1,800.15 seconds. Overall result **failed**.

| Source | Offered | Accepted and verified in archive | Dropped from producer queue before HTTP |
| --- | ---: | ---: | ---: |
| Sweeps of 4,096 points | 18,000 | 17,898 | 102 |
| Receiver observations | 18,000 | 17,917 | 83 |
| Ten-second audio segments, mono PCM at 48 kHz | 180 | 179 | 1 |

The export checked the IDs and values of all acknowledged sweeps and observations. Audio verification compared 85,920,000 of 86,400,000 offered PCM frames. There were zero HTTP rejections or unknown transport outcomes. The missing offers occurred in two groups approximately 666–674 and 917–923 seconds from the start of production. The first preceded the midpoint backup, live export and history reads. These timings locate the gaps but do not establish what stalled the producer.

The measured p95 upper bounds were 134.3 ms from offer to verified measurement acknowledgement and 432.0 ms from offer to observed presentation. The three clients showed respectively 17,830, 17,798 and 17,810 offered sweeps. This run did not measure the interval from commit to presentation or operator input latency. Cursor-paged history, simultaneous exports and the online backup completed and the midpoint backup restored with its exact original manifest (8,938 sweeps, 8,953 observations and 90 artifacts). Complete delivery remains open for acceptance on the target machines.

For the next comparison, capture producer dequeue time, HTTP time, host scheduling and the browser's presentation counters around both intervals. Count every offered ID and compare all verified PCM bytes. The scientific-worker profile, native platform presentation, and independent physical backup media still require their own evidence.

### Check where the pipeline stalled

New synthetic offer ledgers store monotonic nanoseconds for dequeue, HTTP request start, decoded successful response and completed source verification in the same transaction as the original outcome. A queue drop retains its offered ID and empty HTTP stages. A client-injected gap has a dequeue time only. Old ledgers remain readable. Compare browser wall-clock markers against the original wall-clock offer for the same ID. The event's UTC `occurred_at` is assigned inside the SQLite transaction before commit.

For the failed run above the original sweep events and all three client receipts locate two different delays. During seconds 655–675 the p95 from offer to creation of the event in the writer was 8.57 s, and from there to a verified producer ACK it was 0.50 s. In seconds 912–924 the corresponding values were 6.58 s and 0.52 s. The first slowdown started before the scheduled history/export/backup. There is no historical sample of host CPU pressure for these intervals.

The producer now compares the complete frequency vectors, binary64 level bits and typed metadata in its hot path. The offline archive check still computes the original canonical hashes. PCM generation reuses the exact 65,536-sample period and retains each segment's original frame boundaries. WebUI skips a duplicate draw when a receiver update leaves the sweep, comparison and viewport identical. A new sweep, changed range, theme or graphics context still requests a draw with the original presentation barrier.

On Linux, `producer/report.json` includes `resources.linux_scheduling`. Match the monotonic start/end of its eight longest sampling gaps to the offer ledger. The guest-wide counters come from `/proc/stat`. The producer's cgroup v2 supplies cumulative CPU use, throttled time, throttled periods and configured quota when available. Counter resets and unreadable intervals supply no deltas. Total throttled time can exceed wall time across runnable threads. These diagnostics do not change the delivery or latency verdict.

The binary Web client reads packed levels through a shared little-endian view of each Protobuf field. A 4,096-point frame previously created 8,192 temporary input slices plus 8,192 DataView objects during validation and decoding. The regression checks unaligned input, exact binary64 bits, 64-bit frequencies and ownership of returned arrays.
