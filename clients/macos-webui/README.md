# Unified macOS WebUI Desktop Shell (`OpenRadioInspector.app`)

Native macOS 13+ `AppKit` + `WKWebView` wrapper around the unified **Modern WebUI (`clients/web`)** embedded in `ori-core`.

## Layout

- `Sources/ShellCore`: Foundation-only navigation policy, configuration, download staging and `ori-core` supervision.
- `Sources/ShellUI`: the confined `WKWebView`, native panels, window and menus.
- `Sources/OpenRadioInspector`: entry point.
- `Tests/`, `ci/smoke_app.sh`: unit, WebKit integration and packaged-app checks.

## Core lifecycle

1. The bundle must contain `Contents/Helpers/ori-core`. `build_app.sh` refuses to build without it, and the app refuses to start without it.
2. The shell always uses `http://127.0.0.1:8770`. A fixed origin keeps `localStorage` settings between launches.
3. If an OpenRadioInspector node already answers `/api/v1/health` there, the shell attaches to it and never stops it.
4. Otherwise it starts `ori-core --mode live --allow-serial --stdin-lifeline` with data in `~/Library/Application Support/OpenRadioInspector`. The ready endpoint must match the requested address and `/modern/` must be served.
5. If another program holds the port, the shell shows an error with a Retry button. It does not fall back to a random port.
6. Quitting closes the lifeline and waits for the core to exit before escalating to `SIGTERM` and `SIGKILL`. An unexpected exit of the core is shown with the tail of its stderr.

## Web content

- Only the connected origin is displayed. User-clicked external `http`, `https` and `mailto` links open in the default browser; other cross-origin navigations and redirects are blocked. Same-origin new-window links open in the same window.
- `<input type="file">` opens `NSOpenPanel`; `alert`, `confirm` and `prompt` use native dialogs. These are served only to frames of the trusted origin.
- Downloads (`blob:`, `data:`, `Content-Disposition: attachment`, undisplayable types) ask for a destination. Data goes to a staging file and replaces an existing file only after success.
- A crashed WebContent process is reloaded up to three times a minute.

## Environment overrides

| Variable | Effect |
| --- | --- |
| `ORI_WEBUI_URL` | Open this URL without a local core. `https`, or `http` on loopback. |
| `ORI_WEBUI_PORT` | Use another fixed port (1024–65535). Settings are per origin. |
| `ORI_WEBUI_DATA_DIR` | Absolute data directory for the owned core. |
| `ORI_WEBUI_NO_SERIAL=1` | Start the core without `--allow-serial`. |
| `ORI_WEBUI_DEVTOOLS=1` | Allow Safari Web Inspector (macOS 13.3+). |

## Build

```bash
npm ci --prefix clients/web && npm --prefix clients/web run build
python3 tools/build_modern_web.py
cargo build --locked --release -p ori-core --features serial
bash clients/macos-webui/build_app.sh ./dist target/release/ori-core
```

The bundle is ad-hoc signed only.

## Tests

```bash
ORI_TEST_CORE="$PWD/target/debug/ori-core" swift test --package-path clients/macos-webui
bash clients/macos-webui/ci/smoke_app.sh "$PWD/target/debug/ori-core" "$(mktemp -d)"
```

`.github/workflows/macos-webui.yml` runs both on macOS. On Linux only `ShellCore` is built and tested. Without `ORI_TEST_CORE` the real-core tests are skipped.

## Status

Implemented and covered by automated tests with synthetic pages and a real `ori-core` without serial devices. Not verified: real instruments, manual use of the native panels, `localStorage` persistence across a full app restart, and macOS versions older than the CI runner. Background service, node selection, Keychain, microphone permission and signed distribution are not part of this shell yet.
