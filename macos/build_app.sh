#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# build_app.sh - Build the native macOS AmigaFS.app menu bar launcher.
#
# Usage:
#   macos/build_app.sh [OPTIONS]
#
# Options:
#   --install            Copy AmigaFS.app to /Applications
#   --universal          Build Universal2 binary (arm64 + x86_64)
#   --release            Omit local repo/venv paths from Info.plist (for distribution)
#   --version <ver>      Set CFBundleShortVersionString (default: $VERSION or dev date)
#   --dmg <path>         Also package AmigaFS.app into a compressed .dmg

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_DIR="$SCRIPT_DIR/AmigaFS.app"
CONTENTS="$APP_DIR/Contents"
MACOS_DIR="$CONTENTS/MacOS"
RES_DIR="$CONTENTS/Resources"

INSTALL=0
UNIVERSAL=0
RELEASE_MODE=0
APP_VERSION="${VERSION:-$(date '+%Y-%m-%d')}"
DMG_PATH=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --install) INSTALL=1; shift ;;
        --universal) UNIVERSAL=1; shift ;;
        --release) RELEASE_MODE=1; shift ;;
        --version) APP_VERSION="${2:?--version requires a value}"; shift 2 ;;
        --dmg) DMG_PATH="${2:?--dmg requires a path}"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 [--install] [--universal] [--release] [--version VER] [--dmg OUT.dmg]"
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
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

echo "Building $APP_DIR (version: $APP_VERSION, universal: $UNIVERSAL) ..."
rm -rf "$APP_DIR"
mkdir -p "$MACOS_DIR" "$RES_DIR/client" "$RES_DIR/protocol"

TMP_DIR="$(mktemp -d "/tmp/amigafs_build.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
MODCACHE="$TMP_DIR/modcache"
mkdir -p "$MODCACHE"

# 1. Compile native Swift menu bar executable (native or Universal2 arm64 + x86_64)
if [[ "$UNIVERSAL" -eq 1 ]]; then
    swiftc -O -swift-version 5 \
        -target arm64-apple-macosx12.0 \
        -module-cache-path "$MODCACHE" \
        -framework Cocoa \
        "$SCRIPT_DIR/AmigaFSMenuBar.swift" \
        -o "$TMP_DIR/AmigaFS-arm64"
    swiftc -O -swift-version 5 \
        -target x86_64-apple-macosx12.0 \
        -module-cache-path "$MODCACHE" \
        -framework Cocoa \
        "$SCRIPT_DIR/AmigaFSMenuBar.swift" \
        -o "$TMP_DIR/AmigaFS-x86_64"
    lipo -create "$TMP_DIR/AmigaFS-arm64" "$TMP_DIR/AmigaFS-x86_64" -output "$MACOS_DIR/AmigaFS"
else
    swiftc -O -swift-version 5 \
        -module-cache-path "$MODCACHE" \
        -framework Cocoa \
        "$SCRIPT_DIR/AmigaFSMenuBar.swift" \
        -o "$MACOS_DIR/AmigaFS"
fi

# 2. Generate retro Boing-Ball AppIcon.icns
swift -swift-version 5 -module-cache-path "$MODCACHE" \
    "$SCRIPT_DIR/generate_icon.swift" "$RES_DIR/AppIcon.icns"

# 3. Bundle client scripts, protocol header, and pure-Python fusepy (fuse.py)
#    so AmigaFS.app works standalone with any macOS python3 without pip/venv.
cp "$REPO_ROOT/client/mount_amiga.py" "$RES_DIR/client/"
cp "$REPO_ROOT/client/proto_client.py" "$RES_DIR/client/"
cp "$REPO_ROOT/protocol/amigafs_proto.h" "$RES_DIR/protocol/"
chmod +x "$RES_DIR/client/mount_amiga.py"

if [[ -n "$PYTHON_PATH" ]]; then
    # Use importlib.util.find_spec so fuse.py is located without executing it
    # (importing fusepy fails on build hosts that don't have libfuse installed).
    FUSE_PY="$("$PYTHON_PATH" -c 'import importlib.util; s = importlib.util.find_spec("fuse"); print(s.origin if s and s.origin else "")' 2>/dev/null || true)"
    if [[ -n "$FUSE_PY" && -f "$FUSE_PY" ]]; then
        cp "$FUSE_PY" "$RES_DIR/client/fuse.py"
        echo "Bundled fusepy: $FUSE_PY"
    fi
fi

# 4. Write Info.plist
EXTRA_PLIST=""
if [[ "$RELEASE_MODE" -eq 0 ]]; then
    EXTRA_PLIST="    <key>AmigaFSRepoPath</key>
    <string>${REPO_ROOT}</string>
    <key>AmigaFSPythonPath</key>
    <string>${PYTHON_PATH}</string>"
fi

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
    <string>${APP_VERSION}</string>
    <key>CFBundleVersion</key>
    <string>${APP_VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>12.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
${EXTRA_PLIST}
</dict>
</plist>
EOF

# 5. Ad-hoc sign bundle for clean local launch
if command -v codesign >/dev/null 2>&1; then
    codesign --force --deep --sign - "$APP_DIR" >/dev/null 2>&1 || true
fi

echo "Built: $APP_DIR"

if [[ -n "$DMG_PATH" ]]; then
    DMG_STAGE="$TMP_DIR/dmg_stage"
    mkdir -p "$DMG_STAGE"
    cp -R "$APP_DIR" "$DMG_STAGE/"
    ln -s /Applications "$DMG_STAGE/Applications"
    cp "$REPO_ROOT/LICENSE" "$DMG_STAGE/LICENSE.txt"
    mkdir -p "$(dirname "$DMG_PATH")"
    rm -f "$DMG_PATH"
    hdiutil create \
        -volname "AmigaFS ${APP_VERSION}" \
        -srcfolder "$DMG_STAGE" \
        -ov -format UDZO \
        "$DMG_PATH"
    echo "Created DMG: $DMG_PATH"
fi

if [[ "$INSTALL" -eq 1 ]]; then
    echo "Installing to /Applications/AmigaFS.app ..."
    rm -rf /Applications/AmigaFS.app
    cp -R "$APP_DIR" /Applications/AmigaFS.app
    echo "Installed: /Applications/AmigaFS.app"
fi
