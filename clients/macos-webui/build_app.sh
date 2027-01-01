#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="${1:-$SCRIPT_DIR/dist}"
CORE_BIN="${2:-}"
APP_BUNDLE="$OUT_DIR/OpenRadioInspector.app"

if [[ -z "$CORE_BIN" || ! -f "$CORE_BIN" || ! -x "$CORE_BIN" ]]; then
  echo "usage: build_app.sh OUT_DIR /path/to/ori-core (an executable ori-core is required)" >&2
  exit 2
fi
if ! "$CORE_BIN" --help 2>&1 | grep -- '--stdin-lifeline' >/dev/null; then
  echo "$CORE_BIN does not look like ori-core" >&2
  exit 2
fi

swift build --package-path "$SCRIPT_DIR" -c release --product OpenRadioInspector
BIN_DIR="$(swift build --package-path "$SCRIPT_DIR" -c release --show-bin-path)"

rm -rf "$APP_BUNDLE"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources" "$APP_BUNDLE/Contents/Helpers"

cat > "$APP_BUNDLE/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDisplayName</key>
  <string>OpenRadioInspector</string>
  <key>CFBundleExecutable</key>
  <string>OpenRadioInspector</string>
  <key>CFBundleIdentifier</key>
  <string>org.openradioinspector.desktop.webui</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>OpenRadioInspector</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>0.4.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
PLIST

cp "$BIN_DIR/OpenRadioInspector" "$APP_BUNDLE/Contents/MacOS/OpenRadioInspector"
cp "$CORE_BIN" "$APP_BUNDLE/Contents/Helpers/ori-core"
chmod 755 "$APP_BUNDLE/Contents/MacOS/OpenRadioInspector" "$APP_BUNDLE/Contents/Helpers/ori-core"

# Ad-hoc signature only seals the bundle; Developer ID signing is out of scope here.
codesign --force --sign - "$APP_BUNDLE/Contents/Helpers/ori-core"
codesign --force --sign - "$APP_BUNDLE"

echo "Built unified WebUI macOS app: $APP_BUNDLE"
