# Unified macOS WebUI Desktop Shell (`OpenRadioInspector.app`)

Lightweight native macOS `AppKit` + `WKWebView` wrapper around the unified **Modern WebUI (`clients/web`)** embedded in `ori-core`.

## Behaviour

1. If `ORI_WEBUI_URL` is set, opens that URL directly.
2. Otherwise checks if a local `ori-core` node is already serving `http://127.0.0.1:8770/api/v1/health` and connects to `http://127.0.0.1:8770/modern/`.
3. Otherwise launches the bundled `Contents/Helpers/ori-core --mode live --allow-serial --stdin-lifeline` on loopback and shuts it down cleanly (releasing all USB serial ports) when the window closes.

## Build

```bash
bash clients/macos-webui/build_app.sh ./dist /path/to/release/ori-core
```
