#!/usr/bin/env bash
set -euo pipefail

ARDUINO_CLI="${ARDUINO_CLI:-arduino-cli}"
FQBN="${FQBN:-esp32:esp32:makergo_c3_supermini}"
PORT="${PORT:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$SCRIPT_DIR/source"
BUILD_DIR="$SCRIPT_DIR/build"
TMP_SKETCH_DIR="$SCRIPT_DIR/.arduino-sketch/code"

if [[ ! -f "$SOURCE_DIR/code.ino" ]]; then
  echo "Missing firmware source: $SOURCE_DIR/code.ino" >&2
  exit 1
fi

rm -rf "$SCRIPT_DIR/.arduino-sketch"
mkdir -p "$TMP_SKETCH_DIR" "$BUILD_DIR"
cp "$SOURCE_DIR/code.ino" "$TMP_SKETCH_DIR/code.ino"
cp "$SOURCE_DIR/wifi_config.h" "$TMP_SKETCH_DIR/wifi_config.h"

"$ARDUINO_CLI" compile --fqbn "$FQBN" "$TMP_SKETCH_DIR" --output-dir "$BUILD_DIR"

if [[ -n "$PORT" ]]; then
  "$ARDUINO_CLI" upload -p "$PORT" --fqbn "$FQBN" --input-dir "$BUILD_DIR"
else
  echo "Build finished in: $BUILD_DIR"
  echo "Flash with:"
  echo "  PORT=/dev/cu.usbmodemXXXX $0"
fi
