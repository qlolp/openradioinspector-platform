# Monitoring desk guidance

The web desk on Pi and Linux and the Windows webview share this UI. With no selected project, Quick start offers project selection or the preparation wizard. With an existing project the desk starts compact. An explicit Quick start or Pro selection persists in this client only. Both modes keep the same operator controls and alerts. Following a hint can focus a control, open preparation, or resume the local plot. It never arms a project, changes an instrument or writes to the archive.

The archive indicator requires an affirmative storage report. A full archive or failed write probe takes precedence. Saved data is labelled live only for a running acquisition with a matching, recent committed measurement. The core owns acquisition. Pausing the plot does not stop it. Changing project, connection, session or scan band clears the frozen plot.

On compact displays, the band selector uses the same height as the project selector. The panorama legend and collapsed window inspector share a row when space allows. Opening the inspector gives it the full width. The 1366 × 768 browser check measures the visible waterfall with an alert and the mode switch on screen.

Run `npm test`, `npm run build`, `npm run format:check` and `npm run test:e2e -- e2e/station-guide.spec.ts e2e/locale.spec.ts e2e/station.spec.ts` from `clients/web`. The browser fixture needs the core dependencies, a Chromium executable and a temporary directory without symlink ancestors. It uses a disposable synthetic archive. Hardware and installed Windows webview acceptance remain separate.
