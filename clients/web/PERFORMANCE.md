# Measured browser baseline

This is an instrumented diagnostic, not target-hardware acceptance. The 30-second producer, all offered-source accounting, three private browser pages and original render observer remained unchanged. Page and worker CPU sampling was added through Playwright CDP outside the repository. The core owned a new temporary archive and no hardware workers.

Frozen client: `a49c5491bcb746f5e7439e3f671267b71aad4629`; backend scalar correction: `1ea7501` (parent `d5b8893`); harness: `f69aabb19c18cde35f1fe0b924972111809b7f80`. Python core 3.12.14 / SQLite 3.53.1, producer Python 3.15.1, Node 26.13.0, x86-64 container with four-CPU cgroup quota, three colocated Chromium pages using SwiftShader. Source maps and profiler overhead were enabled. The measured window includes the observer's normal drain.

| Measurement | Observed |
| --- | --- |
| Planned / acknowledged / verified sweeps | 300 / 300 / 300, each 4,096 points |
| Planned / acknowledged / verified observations | 300 / 300 / 300 |
| WAV segments verified | 3 / 3 |
| Source drops, rejects, archive integrity failures | 0 |
| Draw markers | **896 / 900**, no duplicate or observer-dropped markers |
| Offered-to-render conservative p95 | **898.87 ms**, failed 250 ms reference |
| Main-thread TaskDuration per page | 11.76–12.51 s over ~33 s |
| Main-thread layouts per page | 534–566; layout duration 0.56–0.63 s |
| Worker sampled non-idle time per worker | ~3 s over ~33 s, mostly strict lexical parsing |
| Sampled peak core RSS | 206 MB |
| Sampled peak browser + harness tree RSS | 1.92 GB; shared pages counted repeatedly |

No endless animation loop was observed. Canvas row copying, image uploads, geometry reads and layout occur among the main-thread hot entries. Static inspection found that the spectrum recreates its resize observer on each source update and that the waterfall maintains a full Canvas history even with an active WebGL renderer. These are candidates for a separate measured rendering change; CPU samples do not establish an exact cost attribution or a hardware-GPU result. The four missing draw markers and failed latency gate remain failures. True commit-to-render latency, Raspberry Pi performance, power-loss behavior and physical-device acceptance remain unmeasured.

The retained report, source provenance, archive audit and all six CPU profiles are in the local verification artifact `ori-client-cpu30-_5k0v_xk`. Future comparisons must retain the original producer/observer denominator and clearly distinguish the durable-replay backend change from rendering changes.

## Bounded display work during export

A 4096-point input still uses the same 2048-point display budget. Ordered bucket maxima retain the original endpoints, first tied peak and source indices. The worker fills the display vectors directly. The normal trace path projects to the final float32 buffer after computing frequency offsets in float64. On Canvas a burst scrolls history once and uploads every new row in newest-first order. The presentation FIFO remains 16 and a draw still crosses two animation frames before its marker is published.

The passive observer sends one batch per page at a time and keeps its 64 waiting slots. Each accepted batch is written asynchronously in order before its binding returns. Shutdown drains pending DOM records and writes before the summary. The browser regression covers three pages with 65 genuine markers each and reports exactly three queue drops per page for a 68-marker burst. These synthetic checks do not establish latency or loss rates under concurrent export on a physical station.

## Shared spectrum and waterfall rendering

The spectrum now uses WebGL2 with Canvas recovery after context loss. Its resize observer is mounted once; backing dimensions change only on an actual resize. Source, theme, resize and local view interactions request one animation-frame draw. There is no idle animation loop. Source acknowledgements retain the two-animation-frame paint barrier; `data-render-frame` exposes completed draw acknowledgements for diagnostics without product debug text.

Wheel zoom, horizontal pointer dragging, arrow keys, +/− and Home/reset change only the local frequency view. They never request hardware tuning or alter source arrays. Projection subtracts the local integer-Hz origin in f64 before conversion to GPU float32, preserving one-Hz detail at high valid source frequencies. Clipped traces keep boundary intersections and the first visible maximum within a bounded vertex budget. The original global source peak stays unchanged, with an explicit message when it falls outside the displayed frequency range.

The waterfall uploads only new texture rows while GL is active. It no longer copies or uploads a hidden Canvas history. Canvas recovery reconstructs one image from the newest 256 retained source rows; subsequent Canvas rows use one self-copy and one row upload. Frequency buckets retain narrow maxima that nearest-point sampling could miss. These are display operations; archived f64 values, source indices, IDs and units remain unchanged.

Verification: 34 unit tests and all 17 functional browser tests passed, including real-core replay, source/audio evidence, RU/EN/mobile views, local pan/zoom without API mutations, context loss/restoration and zero hidden Canvas updates under GL. A previous full functional run had one stalled narrow-search query followed by guard-state cascade failures; its fresh isolated repeat and the full repeat passed with the same assertions and deadlines. Teardown now releases the explicitly owned synthetic guard even when a UI assertion fails. This does not establish the original stall's cause.

Run the separate interactive probe with `npm run test:interaction`. It uses a real archived 4,096-point source and the normal display reduction, then offers pan/wheel changes for a complete five-second window. On the measured x86-64 host, Chromium 156 with SwiftShader acknowledged **289 of 289** offered changes and range transitions over **5,007.1 ms**, at **57.51 acknowledged draws/s**. All source IDs stayed intact and no API mutations occurred. The JSON includes every frame timestamp, source hashes, renderer identity and CPU quota. The earlier probe also passed (298/298, 59.45 draws/s); neither run changes the denominator or increases a deadline.

These results cover one page and a static archived source. They do **not** establish continuous 10-Hz acquisition with three clients, Raspberry Pi throughput, physical display/GPU frame rate, Windows driver performance or the end-to-end 250-ms target. A fresh standard benchmark with the integrated durable backend and this client bundle is still required; the failed baseline above remains a failure. The final probe and functional logs are retained as `ori-chart-interaction-final` and `ori-chart-full-second` verification artifacts.

Baseline overlays now have explicit original/P95/P50 labels in both languages. The P95 stroke follows the theme's warning color instead of the previous low-contrast amber on white. A palette regression verifies at least 3:1 non-text contrast for the source and both essential baseline strokes in light/dark themes; labels use the normal readable text color. This is a focused contrast check, not a claim of a complete accessibility certification.

## Opt-in waterfall trial

Open `/modern/renderer-lab.html` in the built client and choose **Run replay**. The page needs only its packaged assets. It renders 72 synthetic sweeps of 4,096 bins each, including one strong bin on sweep `trial-17` at 102,347,000 Hz. The frequency-view and raster-width controls redraw the retained history. The caption reports the newest drawn source ID, UTC time, frequency range and original unit.

The current option instantiates the same incremental WebGL2/Canvas waterfall renderer as the desk. Worker OffscreenCanvas transfers the visible canvas to a dedicated module worker and sends only the new row during replay. WebGPU projects bins with the shared maximum-per-bucket rule, uploads one RGBA row to a 256-row ring texture and draws a fullscreen triangle with WGSL. Both experimental paths recover by rebuilding the current production renderer from retained source rows.

With Node 26, installed web dependencies and Chromium available locally, run `npm run test:renderer-lab` from `clients/web`. Set `CHROMIUM_PATH` if needed. Playwright builds and serves the standalone page on loopback and enables software Vulkan on Linux. The suite prints machine-readable measurements. To measure a physical graphics stack, run `npm run build && npm run preview` and open the route in the target browser with its normal graphics settings.

Each replay warms up for 12 frames and measures 60 animation-frame intervals. Draw times measure through Canvas API return, worker raster acknowledgement or GPU queue completion, as applicable. The independent frame-interval column includes animation scheduling. Raster checks run after timing and compare every RGBA byte of all source rows with the shared reference in newest-first order. Visible rows are read back from the active Canvas, transferred worker canvas or WebGPU canvas texture. The fixture unit test also checks the known transient RGBA value independently. Candidate selection requires matching source IDs and pixels and at least a 20% reduction in p95 frame interval on the actual target hardware class.

Linux Chromium 156 with SwiftShader executed all three paths on secure loopback. Both experimental renderers reproduced the complete raster and source IDs for full-band 1,024-pixel and zoomed/panned 512-pixel views. Baseline and worker frame p95s were near the display scheduling interval of 16.7 ms. WebGPU measured approximately 16.7–33.3 ms across repeated runs. The production renderer remains the default. Physical Raspberry Pi and Windows measurements remain open.

### MacBook Air M3

The same built page ran on a physical MacBook Air (Mac15,13), macOS 27.3 and Chrome 158.0.8127.88 in a fresh headless profile using loopback. Chrome reported hardware WebGL2 via ANGLE Metal Renderer Apple M3 and a WebGPU Apple metal-3 adapter with `isFallbackAdapter=false`. The browser reported GPU compositing and hardware rasterization enabled.

Across three repetitions per renderer and width, all 18 replays preserved every source ID and all 3,981,312 checked RGBA bytes. Median p95 frame intervals were 16.7 ms for the production WebGL2 renderer, worker and WebGPU at both widths. Individual p95s ranged from 16.7 to 16.8 ms. This M3/Chrome combination did not meet the 20% frame-interval improvement required to select either candidate. The comparison measures a single synthetic headless page on the Mac GPU. Visible display latency, live three-client traffic, Safari and SwiftUI require separate measurements.
