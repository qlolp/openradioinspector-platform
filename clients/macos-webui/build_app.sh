#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="${1:-$SCRIPT_DIR/dist}"
CORE_BIN="${2:-}"
APP_BUNDLE="$OUT_DIR/OpenRadioInspector.app"

mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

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

swiftc -O \
  -framework AppKit -framework WebKit \
  "$SCRIPT_DIR/main.swift" \
  -o "$APP_BUNDLE/Contents/MacOS/OpenRadioInspector"

if [[ -n "$CORE_BIN" && -f "$CORE_BIN" ]]; then
  mkdir -p "$APP_BUNDLE/Contents/Helpers"
  cp -f "$CORE_BIN" "$APP_BUNDLE/Contents/Helpers/ori-core"
  chmod 755 "$APP_BUNDLE/Contents/Helpers/ori-core"
fi

echo "Built unified WebUI macOS app: $APP_BUNDLE"
