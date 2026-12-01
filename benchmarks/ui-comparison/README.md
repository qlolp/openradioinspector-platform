# Same-archive automated WebUI comparison

The reference arm is the production WebUI at `0a0d75651253566ab2aa5cdbe823f9229dcaee4c`. The pilot is the three-instrument desk at `98c036b67cd4c97eb24aa9477b05cba6a44dac5e`. Both use the same replay-only core, browser, viewport, session and committed archive. The fixture is the existing held-out synthetic `eval-crosscheck-a` shift. Each run translates its UTC epoch once to the current clock so the real core's freshness checks operate during playback. It preserves relative intervals, IDs, frequencies, original levels and native units. Both builds read that same translated archive. The receipt records both archive hashes, the replay epoch, core and asset hashes and browser version.

## Run the prepared private bundle

Use Node.js 22+, Python 3.10+, local Google Chrome and an absolute path to the candidate's compatible ori-core executable. The runner starts its own replay process on an ephemeral loopback port, serves only GET requests to the browser and uses a fresh browser profile per arm. It takes about five minutes on a desktop. Choose a new output directory.

```sh
node /path/to/bundle/run.mjs /absolute/path/to/ori-core /path/to/new-results
```

Set `CHROME` if the executable is outside the standard macOS Chrome location. `PYTHON` overrides python3. Inspect `comparison.json`, `score.json` and `core.log`. A failed run exits nonzero and saves `partial.json` if available. No hardware, external endpoints, browser install or existing archive is required.

## Measurements

- **Follow-latest visibility.** With the duty desk open, submit originals when their synthetic intervals end at 1× wall time. The browser sees only its normal polling feed. Sample on two successive animation frames and match a displayed corroborated candidate by frequency and overlapping primary source interval against independent eligible interference events. Count each truth ID once. Elapsed milliseconds start at its scheduled truth onset. Report the detected sample count and missed eligible IDs alongside nearest-rank p95. The receipt includes maximum submission lateness. Headless rendering measures a presentation opportunity.
- **Archived review.** Apply every one of 360 prescribed UTC/frequency visits using trusted browser input. Match the displayed classification and exact cursor to the core response. The confirmed primary-source candidate must also qualify for the corroborated mode. Score displayed decisions with the repository's existing study scorer, using union coverage, matching source intervals, independent labels and episode grouping. The per-covered-hour denominator is recorded. Keep known real signals labeled as interference separate from false alarms. Recorded HTTP durations span the local proxy request to completion.
- **Open original.** At each corroborated review visit open all available source sheets. The timer starts at the trusted click and ends on the second animation frame displaying matching session, stream, measurement ID, native unit and source array or receiver value. The driver also checks receiver observed frequency. Report sample count and p95.
- **Resources.** The two foreground screens each have a ten-second idle window. Active archived review is a separate pilot window. CDP cumulative browser-process CPU seconds divided by elapsed wall seconds yields percent of one core. A process that exits before the final snapshot can undercount CPU. The receipt records the number of missing starting processes. Peak RSS is the largest 250-ms sample of summed Chrome process-tree RSS from `ps` in KiB. Shared pages can count multiple times. Core and harness are outside this scope. Frame counts are Chrome trace DrawFrame and DroppedFrame events across the browser. A window without any DrawFrame has unavailable drop counts. Results apply to the measured workload, not physical scan-out.
- **Historical routes.** The original application's RF Explorer workspace filters for single-stream sessions. Monitoring/Research opens sources through monitoring projects. This synthetic shift is a standalone three-stream session. The harness verifies the original application fetched that session, opened its RF Explorer workspace, and presented no eligible sessions. The historical arm has unavailable original-open, classification, recall and false-alarm results on this archive.

## Rebuild inputs

Use existing project JS build dependencies for both revisions, execute Vite's production build from each revision's `clients/web`, and place their outputs under `original/` and `pilot/` beside `run.mjs`. Copy the installed `playwright-core` package (including licenses) into the same directory. From the pilot source root, run `PYTHONPATH=. python3 benchmarks/ui-comparison/prepare.py /path/to/bundle/fixture.json`. Include `score.py` and `tools/operator_study.py` beside the runner.
