#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# build_appimage.sh - Build a distro-agnostic Linux AppImage for AmigaFS
# bundling Python, PySide6 (Qt 6), fusepy, client/mount_amiga.py, and
# linux/amigafs_gui.py using PyInstaller + appimagetool.
#
# Usage:
#   linux/build_appimage.sh [--version VER] [--out-dir DIR] [--python PY]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_VERSION="${VERSION:-$(date '+%Y-%m-%d')}"
OUT_DIR="$REPO_ROOT/dist"
ARCH="${ARCH:-$(uname -m)}"
BUILD_PY=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) APP_VERSION="${2:?--version requires a value}"; shift 2 ;;
        --out-dir) OUT_DIR="${2:?--out-dir requires a path}"; shift 2 ;;
        --python) BUILD_PY="${2:?--python requires a path}"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 [--version VER] [--out-dir DIR] [--python PY]"
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "Error: Linux AppImage can only be built on Linux." >&2
    exit 1
fi

if [[ -z "$BUILD_PY" ]]; then
    if [[ -x "$REPO_ROOT/.venv/bin/python3" ]]; then
        BUILD_PY="$REPO_ROOT/.venv/bin/python3"
    else
        BUILD_PY="$(command -v python3)"
    fi
fi

# Verify required Python build dependencies
for mod in PySide6 fuse PyInstaller; do
    if ! "$BUILD_PY" -c "import $mod" >/dev/null 2>&1; then
        echo "Error: Python module '$mod' not found in $BUILD_PY." >&2
        echo "Install with: $BUILD_PY -m pip install -r client/requirements.txt -r linux/requirements-gui.txt pyinstaller" >&2
        exit 1
    fi
done

TMP_DIR="$(mktemp -d "/tmp/amigafs_appimage.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

# Locate or download appimagetool
APPIMAGETOOL="$(command -v appimagetool 2>/dev/null || true)"
if [[ -z "$APPIMAGETOOL" ]]; then
    APPIMAGETOOL="$TMP_DIR/appimagetool-${ARCH}.AppImage"
    TOOL_URL="https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-${ARCH}.AppImage"
    echo "Downloading appimagetool from $TOOL_URL ..."
    curl -fsSL "$TOOL_URL" -o "$APPIMAGETOOL"
    chmod +x "$APPIMAGETOOL"
fi

echo "Freezing AmigaFS GUI + FUSE client with PyInstaller ($BUILD_PY) ..."
PYI_DIST="$TMP_DIR/pyi_dist"
PYI_WORK="$TMP_DIR/pyi_work"

"$BUILD_PY" -m PyInstaller \
    --noconfirm \
    --clean \
    --onedir \
    --name amigafs-gui \
    --distpath "$PYI_DIST" \
    --workpath "$PYI_WORK" \
    --specpath "$TMP_DIR" \
    --paths "$REPO_ROOT/client" \
    --paths "$REPO_ROOT/linux" \
    --add-data "$REPO_ROOT/linux/amigafs.svg:." \
    --add-data "$REPO_ROOT/protocol/amigafs_proto.h:protocol" \
    --add-data "$REPO_ROOT/client/mount_amiga.py:client" \
    --add-data "$REPO_ROOT/client/proto_client.py:client" \
    --hidden-import mount_amiga \
    --hidden-import proto_client \
    --hidden-import fuse \
    --hidden-import PySide6.QtSvg \
    --exclude-module PySide6.QtWebEngine \
    --exclude-module PySide6.QtWebEngineCore \
    --exclude-module PySide6.QtWebEngineWidgets \
    --exclude-module PySide6.Qt3DCore \
    --exclude-module PySide6.Qt3DRender \
    --exclude-module PySide6.QtQuick \
    --exclude-module PySide6.QtQml \
    --exclude-module PySide6.QtMultimedia \
    "$REPO_ROOT/linux/amigafs_gui.py"

# Assemble AppDir
APPDIR="$TMP_DIR/AppDir"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" "$APPDIR/usr/share/icons/hicolor/scalable/apps"

cp -a "$PYI_DIST/amigafs-gui" "$APPDIR/usr/bin/amigafs-gui"
cp "$REPO_ROOT/linux/amigafs.svg" "$APPDIR/usr/share/icons/hicolor/scalable/apps/amigafs.svg"

# AppImage spec requires .DirIcon to be PNG (not SVG); render 256x256 PNG via PySide6.
QT_QPA_PLATFORM=offscreen "$BUILD_PY" -c "
from PySide6.QtGui import QGuiApplication, QIcon
app = QGuiApplication([])
pm = QIcon('${REPO_ROOT}/linux/amigafs.svg').pixmap(256, 256)
assert not pm.isNull() and pm.save('${APPDIR}/amigafs.png', 'PNG')
"
ln -s amigafs.png "$APPDIR/.DirIcon"

cat > "$APPDIR/amigafs.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=AmigaFS
GenericName=Amiga Network Filesystem Manager
Comment=Mount and manage Amiga volumes and raw floppy ADFs over TCP/IP
Exec=amigafs-gui
Icon=amigafs
Terminal=false
Categories=Network;FileTools;Utility;
Keywords=Amiga;ADF;FUSE;AmigaOS;Network;
StartupWMClass=amigafs
EOF
cp "$APPDIR/amigafs.desktop" "$APPDIR/usr/share/applications/amigafs.desktop"

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
HERE="$(dirname "$(readlink -f "$0")")"
unset PYTHONHOME PYTHONPATH
exec "$HERE/usr/bin/amigafs-gui/amigafs-gui" "$@"
EOF
chmod +x "$APPDIR/AppRun"

mkdir -p "$OUT_DIR"
OUT_APPIMAGE="$OUT_DIR/AmigaFS-${APP_VERSION}-${ARCH}.AppImage"
rm -f "$OUT_APPIMAGE"

echo "Packing AppImage -> $OUT_APPIMAGE ..."
APPIMAGE_EXTRACT_AND_RUN=1 ARCH="$ARCH" "$APPIMAGETOOL" --no-appstream "$APPDIR" "$OUT_APPIMAGE"
chmod +x "$OUT_APPIMAGE"

echo "Created AppImage: $OUT_APPIMAGE"
