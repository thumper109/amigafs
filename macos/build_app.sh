#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# build_app.sh - Build the native macOS AmigaFS.app menu bar launcher.
#
# Usage:
#   macos/build_app.sh             # Builds macos/AmigaFS.app
#   macos/build_app.sh --install   # Also copies to /Applications/AmigaFS.app

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_DIR="$SCRIPT_DIR/AmigaFS.app"
CONTENTS="$APP_DIR/Contents"
MACOS_DIR="$CONTENTS/MacOS"
RES_DIR="$CONTENTS/Resources"

INSTALL=0
for arg in "$@"; do
    case "$arg" in
        --install) INSTALL=1 ;;
        -h|--help)
            echo "Usage: $0 [--install]"
            exit 0
            ;;
        *)
            echo "Unknown argument: $arg" >&2
            exit 1
            ;;
    esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "Error: AmigaFS.app can only be built on macOS." >&2
    exit 1
fi

if ! command -v swiftc >/dev/null 2>&1; then
    echo "Error: swiftc not found. Install Xcode Command Line Tools: xcode-select --install" >&2
    exit 1
fi

# Resolve preferred Python interpreter (prefer repo .venv with fusepy)
PYTHON_PATH=""
if [[ -x "$REPO_ROOT/.venv/bin/python3" ]]; then
    PYTHON_PATH="$REPO_ROOT/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_PATH="$(command -v python3)"
fi

echo "Building $APP_DIR ..."
rm -rf "$APP_DIR"
mkdir -p "$MACOS_DIR" "$RES_DIR/client" "$RES_DIR/protocol"

TMP_DIR="$(mktemp -d "/tmp/amigafs_build.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
MODCACHE="$TMP_DIR/modcache"
mkdir -p "$MODCACHE"

# 1. Compile native Swift menu bar executable
swiftc -O -swift-version 5 \
    -module-cache-path "$MODCACHE" \
    -framework Cocoa \
    "$SCRIPT_DIR/AmigaFSMenuBar.swift" \
    -o "$MACOS_DIR/AmigaFS"

# 2. Generate retro Boing-Ball AppIcon.icns
swift -swift-version 5 -module-cache-path "$MODCACHE" \
    "$SCRIPT_DIR/generate_icon.swift" "$RES_DIR/AppIcon.icns"

# 3. Bundle client scripts & protocol header so AmigaFS.app works even when moved to /Applications
cp "$REPO_ROOT/client/mount_amiga.py" "$RES_DIR/client/"
cp "$REPO_ROOT/client/proto_client.py" "$RES_DIR/client/"
cp "$REPO_ROOT/protocol/amigafs_proto.h" "$RES_DIR/protocol/"
chmod +x "$RES_DIR/client/mount_amiga.py"

# 4. Write Info.plist
cat > "$CONTENTS/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleDisplayName</key>
    <string>AmigaFS</string>
    <key>CFBundleExecutable</key>
    <string>AmigaFS</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>org.amigafs.AmigaFS</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>AmigaFS</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSMinimumSystemVersion</key>
    <string>12.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>AmigaFSRepoPath</key>
    <string>${REPO_ROOT}</string>
    <key>AmigaFSPythonPath</key>
    <string>${PYTHON_PATH}</string>
</dict>
</plist>
EOF

# 5. Ad-hoc sign bundle for clean local launch
if command -v codesign >/dev/null 2>&1; then
    codesign --force --deep --sign - "$APP_DIR" >/dev/null 2>&1 || true
fi

echo "Built: $APP_DIR"
if [[ -n "$PYTHON_PATH" ]]; then
    echo "Configured Python: $PYTHON_PATH"
fi

if [[ "$INSTALL" -eq 1 ]]; then
    echo "Installing to /Applications/AmigaFS.app ..."
    rm -rf /Applications/AmigaFS.app
    cp -R "$APP_DIR" /Applications/AmigaFS.app
    echo "Installed: /Applications/AmigaFS.app"
fi
