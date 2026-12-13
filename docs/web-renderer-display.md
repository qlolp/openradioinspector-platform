# Spectrum display ownership

An actually drawn spectrum keeps ownership of its canvas until its original two
animation-frame callbacks publish `data-sweep-id`. The next source is promoted
after that mutation's observer delivery and draws in a later animation frame.
The marker still identifies submitted pixels; it is never produced for an
undrawn source or moved ahead of the existing paint barrier.

The renderer reserves its first source even before the initial draw. Up to 16 complete pending snapshots retain arrival order across a short source replay or a temporarily stalled paint. On overflow,
the display projection retains the first source with the greatest peak among
undrawn sources and the newest source. If these are the same source there is
one pending snapshot. Ties retain the first maximum. Small A/B/C bursts retain
all three sources even when their peaks rise. The same applies to short batches of up to 16 pending sweeps. Sustained overflow stays in this projection until the backlog drains. On overflow a greater new maximum
can replace an undrawn lesser maximum; the
reserved owner is never replaced. These snapshots retain immutable display
arrays by reference, without copying or combining measurement vectors or IDs.
`SpectrumRenderer.presentationStatus` reports pending and coalesced source
counts; the graph labels display coalescing explicitly. Scope changes, graphics
loss/restoration and disposal discard pending work, reset the display counter
and cancel old markers. Recovery draws the latest valid input.

The display context consists of exact session and stream IDs, raw level unit,
full first/last frequency and original point count. Peak-dependent decimation
can select different interior frequencies on every source, so those selected
vectors are not compared as a context identity. The current display DTO does
not carry the original interior grid. This policy cannot distinguish two raw
grids with identical bounds and count, and does not invent such a receipt.

Spectrum accessibility text, units, level/frequency axes, comparison legend
and peak-outside-view warning follow the snapshot actually drawn. Their React
state is committed after pixel submission and before the paint barrier. Old
context pixels stay hidden until the new context has drawn; a late draw cannot
relabel a different scope. Pan/zoom requests remain display-only. They update
the current owner's view and every pending view, then schedule the current
owner's redraw. They do not enqueue a source or wait behind pending sources,
change owner/source generations, or copy measurement arrays. Repeated
views of an already displayed source can draw once per animation frame and do
not wait for each previous view's two-frame marker.

The live App forwards every newly committed row retained in the existing
256-row buffer, even when one RAF publication or React commit contains several
sources. A local presentation receipt carries an opaque epoch and an exact
`bigint` append count. Spectrum advances its cursor only in committed effects,
then offers the new suffix in order to `SpectrumRenderer.update`. DTOs and
measurement vectors are passed by reference. The first live A/B/C snapshot
admits A before B and C; latest C is not admitted separately ahead of that suffix.

A live publication also records its animation-frame timestamp on the local
receipt. Only a single newly appended, retained sweep in an established epoch
can use that frame. Receiver updates preserve the original receipt. A first
draw, replay batch, change of scope, or a frame that just released the previous
owner always uses the ordinary draw callback.

On an idle graph the renderer reserves that callback, then checks again in a
microtask after the React commit. If the same snapshot still owns the canvas
and the document timeline still matches the publication frame, it cancels
only its reserved draw and submits the pixels immediately. This lets the
summary, waterfall and spectrum reach the compositor in one frame. A missing
or restricted timeline, a later commit, a pending redraw, or new queued work
keeps the ordinary schedule. Disposal and invalidation cancel the candidate.
Both marker callbacks still run after the actual draw. A queued successor
still waits for observer delivery and a later frame.

The browser regression in `e2e/live-publication.spec.ts` compares actual Canvas
pixels when the previous marker clears and when the next marker appears two
frames later. Unit tests exercise frame changes, an unavailable timeline,
cancellation, and sources arriving before and after the microtask. These
synthetic checks cover presentation timing. Device performance requires a
separate hardware run.

Seed and restored checkpoint rows are a zero-new-source baseline: the latest
baseline may display once, but its history is not queued for replay. Analyzer
scope changes, archive resets (including reused IDs), restore and an unsupported
source fence the presentation epoch. Same-scope reconnect preserves it. The
receipt is neither persisted in checkpoints nor added to any wire/source field.
Disposed plots cancel their source barriers and discard their local cursor.

This handoff adds no unbounded queue. If a publication misses more new rows than
the 256-row buffer retains, `LiveSourceCursor.presentationStatus` reports the
exact `retainedRowEvictions` count for that epoch. The renderer's separate
pending FIFO holds up to 16 snapshots. If that budget is exceeded the maximum/newest projection bounds the remaining overload backlog to two.
Neither count manufactures a paint marker or makes incomplete source rendering
pass an acceptance check. ACKs still follow parsing/application without waiting
for RAF publication, drawing or paint.

The surrounding peak/event summary, original-point caption and source footer describe the latest incoming
saved measurement, independently of the spectrum's current display snapshot.
The visible localized “Latest saved measurement” label and accessible groups
identify that distinction. Waterfall history also follows incoming history.
The existing source-ID text remains unchanged. Worker decoding, durable event replay,
applied-sequence ACKs, canonical arrays and acquisition cadence are unchanged.
Display coalescing is not a claim that every source is painted. Every original
source still reaches core archival and the Worker/applied ACK checks unchanged;
the maximum/newest rule applies only to the graph's undrawn presentation queue.

Verification includes a real Canvas/native RAF/native MutationObserver browser
regression: draw A, deliver same-context B before A's barrier, observe A with
matching pixels and labels, then observe B. A raw unit gives A/B different
vertical bounds. Separate unit, full-range and scope changes must cancel A.
Unit tests cover reservation before first draw, bounded maximum/newest selection,
first-maximum ties, latest-source progress under a burst, visible coalescing,
peak-dependent decimation, cleanup, unthrottled same-source views and pan/zoom
while A owns the canvas with B/C queued. A native browser case triggers Zoom
from A's actual draw metadata mutation with B pending, checks A's new view on
the next scheduled draw, and checks that B inherits that view. The
existing 1,205-event functional and interaction probes keep their original
counts, deadlines and frame-rate requirement. Synthetic tests do not establish
Raspberry Pi, physical-device or long-duration performance acceptance.

At native macOS head 8103c86, all 1,205 sources were applied and the surrounding
summary showed the last source while the canvas still displayed source 54 at
the unchanged 5-second assertion. The retained marker/RAF trace shows the old
FIFO prefix progressing. A 64-source undrawn prefix needed three successive
RAF callbacks per source and could remain stale for seconds on that scheduler.
The overflow projection bounds this backlog without moving the two-RAF paint marker
earlier. Controlled regressions retain the owner, first global maximum and final
source within the existing callback protocol. The unchanged real-browser gate,
full end-to-end latency tests and native CI still decide acceptance.

A controlled native browser regression mounts the real App, hooks, LiveStore
and Spectrum with an empty seed. Production `parseFrame` handles three exact
290-point sources; only Worker completion scheduling is controlled. Three
sequential applied ACKs complete within one publication checkpoint, while native
Canvas/RAF/MutationObserver must observe A, B and C separately. A spaced control
requires the same markers. The baseline showed only C for the coalesced case.
This isolates a reachable publication-loss path; the earlier thirty-minute
observer did not record per-frame client apply telemetry and cannot attribute
each missing historical marker to this path. Cursor/store/component tests cover
baseline, restore, same-ID reset, duplicates, wrong scope, exact counts beyond
JavaScript safe integers, retained-row eviction, initial admission and obsolete
marker cancellation. Original source IDs, UTC precision, units and every level
and frequency remain unchanged, including negative zero and decomposed IDs.

An eight-source replay regression reproduces a second loss after Worker/application acknowledgement. In real Chromium, all eight sequential ACKs completed in one controlled parser publication. The two-slot projection marked A, B and H, leaving five undrawn sources. With the bounded transient FIFO, all eight draw markers were observed in order on distinct browser frames with actual Canvas pixels and the two original paint callbacks. Large overflows still exercise the maximum/newest policy and remain visible as coalesced work. The passive observer records final-epoch applied, evicted-before-presentation and coalesced-before-draw counters in each client's coverage report. These counters help diagnose missing IDs. Actual post-draw markers determine completeness and latency.

The historical hosted ARM64 1,800-second run on revision `7b56972` received 53,977 of 54,000 render markers. No observer drops were reported, and p95 from offer to observed draw was 95.91 ms. That report predates per-source stage diagnostics. The new replay regression establishes a reachable loss path, while acceptance of the revised build still requires all 54,000 markers on each reference platform.

## Canvas spectrum lines

For a full, unclipped dBm view within the normal vertex budget, Canvas can
stroke consecutive straight segments as a single segment. The check uses
the original integer frequencies and unrounded levels of the display vector.
It keeps endpoints, turns, the edges of a flat peak, repeated frequencies
and frequency steps small enough to collapse in float32. A sloped run
requires exact integer levels after multiplying by 65,536 and exact equality
of two safe integer cross-products. There is no tolerance or quantization.
The normal projection remains available for every other case. A bounded
probe avoids the full check on noisy traces.

Only the path sent to Canvas changes. The source vector, peak selection,
waterfall, baseline overlays, WebGL, event order and both animation-frame
callbacks are unchanged. Straightness is established before projection.
Chromium can antialias a long stroke differently from adjacent short strokes,
so this preserves source geometry without promising an identical raster.

A local MacBook Air check used one offline software Canvas (1176 × 206)
and a one-pixel read after every stroke. With the 4096-point synthetic
producer and the normal display budget, the mean vertex count over 128
phases fell from 2046.02 to 68.88. Median time per stroke over nine
128-frame batches after warmup fell from 0.550 to 0.142 ms. Two noisy
fixtures kept every vertex and matched the original pixels. Their times
changed from 7.44 to 7.35 ms and from 8.20 to 8.28 ms. These measurements
exclude browser composition, other panels, acquisition and the display
receipt. The three-client ARM64 trial remains necessary.
