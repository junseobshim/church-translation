#!/bin/bash
set -euo pipefail

# Wraps the SwiftPM executable into a real, minimal .app bundle (Info.plist +
# Contents/MacOS/Contents/Resources), ad-hoc signed. This exists mainly so
# macOS TCC (microphone permission) has a stable app identity to grant to —
# a bare Mach-O launched via raw exec has no Info.plist / NSMicrophoneUsageDescription
# and no stable identity across rebuilds, so permission grants don't reliably
# stick. See docs/native-macos-app-migration.md §3.3/§3.4.

CONFIG="${1:-debug}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(dirname "$SCRIPT_DIR")"   # app/
# Overridable so tests/app can build a side-by-side test copy the same way.
APP_NAME="${APP_NAME:-Church Translation}"
BUNDLE="${OUT_DIR:-$APP_DIR/build}/$APP_NAME.app"
SIGN_IDENTITY="${SIGN_IDENTITY:--}"   # "-" = ad-hoc
EXECUTABLE="$APP_DIR/.build/$CONFIG/ChurchTranslation"

# Always build: it's incremental, and skipping it when a binary already exists
# would silently package stale Swift code.
echo "[make_app_bundle] Building ($CONFIG)..."
(cd "$APP_DIR" && swift build -c "$CONFIG")

echo "[make_app_bundle] Assembling $BUNDLE..."
rm -rf "$BUNDLE"
mkdir -p "$BUNDLE/Contents/MacOS" "$BUNDLE/Contents/Resources"
cp "$EXECUTABLE" "$BUNDLE/Contents/MacOS/ChurchTranslation"
cp "$APP_DIR/Info.plist" "$BUNDLE/Contents/Info.plist"
plutil -replace CFBundleName -string "$APP_NAME" "$BUNDLE/Contents/Info.plist"
plutil -replace CFBundleDisplayName -string "$APP_NAME" "$BUNDLE/Contents/Info.plist"
[ -z "${BUNDLE_ID:-}" ] || plutil -replace CFBundleIdentifier -string "$BUNDLE_ID" "$BUNDLE/Contents/Info.plist"

if [ -d "$APP_DIR/Resources/python" ]; then
    echo "[make_app_bundle] Including staged Python runtime..."
    cp -R "$APP_DIR/Resources/python" "$BUNDLE/Contents/Resources/python"
fi
if [ -d "$APP_DIR/Resources/app" ]; then
    echo "[make_app_bundle] Including staged app sources..."
    cp -R "$APP_DIR/Resources/app" "$BUNDLE/Contents/Resources/app"
fi

# Ship the .pyc files, compiled before signing: the app runs Python with -B so
# it never adds files to the signed bundle. unchecked-hash because the default
# (source mtime) goes stale when the bundle is copied.
PY="$BUNDLE/Contents/Resources/python/bin/python3"
if [ -x "$PY" ]; then
    echo "[make_app_bundle] Precompiling Python..."
    DIRS=("$BUNDLE/Contents/Resources/python/lib")
    [ -d "$BUNDLE/Contents/Resources/app" ] && DIRS+=("$BUNDLE/Contents/Resources/app")
    "$PY" -m compileall -q -j 0 --invalidation-mode unchecked-hash "${DIRS[@]}" \
        || echo "[make_app_bundle] Some Python files didn't precompile (they still run)."
fi

echo "[make_app_bundle] Signing ($SIGN_IDENTITY)..."
# Inside-out: leaf Mach-Os first (matters for real Developer ID signing later;
# harmless no-op ordering for ad-hoc). --deep does not reliably descend into
# Resources, per the doc — sign explicitly instead of relying on it.
find "$BUNDLE/Contents/Resources" \( -name "*.so" -o -name "*.dylib" \) -exec \
    codesign --force --sign "$SIGN_IDENTITY" {} \; 2>/dev/null || true
[ -f "$BUNDLE/Contents/Resources/python/bin/python3.12" ] && \
    codesign --force --sign "$SIGN_IDENTITY" "$BUNDLE/Contents/Resources/python/bin/python3.12"
codesign --force --sign "$SIGN_IDENTITY" "$BUNDLE/Contents/MacOS/ChurchTranslation"
codesign --force --sign "$SIGN_IDENTITY" "$BUNDLE"

echo "[make_app_bundle] Done: $BUNDLE"
