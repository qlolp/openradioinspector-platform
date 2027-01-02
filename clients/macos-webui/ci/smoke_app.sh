#!/usr/bin/env bash
# Smoke test of the packaged app against a real ori-core with serial access disabled.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CORE_BIN="$1"
WORK="$2"
PORT="${3:-18770}"
APP="$WORK/OpenRadioInspector.app"
APP_PID=""
mkdir -p "$WORK"

cleanup() { if [[ -n "$APP_PID" ]]; then kill -9 "$APP_PID" 2>/dev/null || true; fi; }
trap cleanup EXIT

fail() { echo "FAIL: $*" >&2; cat "$WORK/app.log" >&2 || true; exit 1; }
healthy() { curl -fsS --max-time 2 "http://127.0.0.1:$PORT/api/v1/health" >/dev/null 2>&1; }
wait_for() {
  local want="$1"
  for _ in $(seq 1 60); do
    if healthy; then [[ "$want" == up ]] && return 0; else [[ "$want" == down ]] && return 0; fi
    sleep 0.5
  done
  fail "core did not go $want"
}
launch() {
  ORI_WEBUI_PORT="$PORT" ORI_WEBUI_DATA_DIR="$WORK/data" ORI_WEBUI_NO_SERIAL=1 \
    "$APP/Contents/MacOS/OpenRadioInspector" >>"$WORK/app.log" 2>&1 &
  APP_PID=$!
}

if bash "$SCRIPT_DIR/build_app.sh" "$WORK/none" 2>/dev/null; then fail "build without core succeeded"; fi
if bash "$SCRIPT_DIR/build_app.sh" "$WORK/none" /bin/echo 2>/dev/null; then fail "build with a wrong binary succeeded"; fi

bash "$SCRIPT_DIR/build_app.sh" "$WORK" "$CORE_BIN"
plutil -lint "$APP/Contents/Info.plist"
codesign --verify --deep --strict "$APP"

# Graceful quit releases the port.
launch
wait_for up
sleep 3
kill -0 "$APP_PID" || fail "app exited"
kill -TERM "$APP_PID"
wait_for down
for _ in $(seq 1 40); do kill -0 "$APP_PID" 2>/dev/null || break; sleep 0.5; done
if kill -0 "$APP_PID" 2>/dev/null; then fail "app did not exit"; fi
wait "$APP_PID" || fail "app exited abnormally"
APP_PID=""

# Relaunch reuses the same port; a crash of the app also stops the core.
launch
wait_for up
kill -9 "$APP_PID"
wait "$APP_PID" 2>/dev/null || true
APP_PID=""
wait_for down
echo "macOS shell smoke test passed"
