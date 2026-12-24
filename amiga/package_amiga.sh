#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# package_amiga.sh - Package amiga/amigafsd into an AmigaOS .lha archive
# (with Aminet-compatible readme, LICENSE, and C source for GPLv3 compliance).
#
# Usage:
#   amiga/package_amiga.sh [--version VER] [--out-dir DIR]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_VERSION="${VERSION:-$(date '+%Y-%m-%d')}"
OUT_DIR="$REPO_ROOT/dist"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) APP_VERSION="${2:?--version requires a value}"; shift 2 ;;
        --out-dir) OUT_DIR="${2:?--out-dir requires a path}"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 [--version VER] [--out-dir DIR]"
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

BINARY="$REPO_ROOT/amiga/amigafsd"
if [[ ! -f "$BINARY" ]]; then
    echo "Error: $BINARY not found. Build it first with 'make'." >&2
    exit 1
fi

mkdir -p "$OUT_DIR"
TMP_DIR="$(mktemp -d "/tmp/amigafs_amiga_pkg.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

STAGE="$TMP_DIR/amigafs"
mkdir -p "$STAGE/C" "$STAGE/src/amiga" "$STAGE/src/protocol"

cp "$BINARY" "$STAGE/C/amigafsd"
chmod 755 "$STAGE/C/amigafsd"
cp "$REPO_ROOT/LICENSE" "$STAGE/LICENSE"
cp "$REPO_ROOT/README.md" "$STAGE/README.md"
cp "$REPO_ROOT/Makefile" "$STAGE/src/Makefile"
cp "$REPO_ROOT"/amiga/*.c "$REPO_ROOT"/amiga/*.h "$STAGE/src/amiga/"
cp "$REPO_ROOT/protocol/amigafs_proto.h" "$STAGE/src/protocol/"

cat > "$STAGE/amigafs.readme" <<EOF
Short:        Network filesystem server for AmigaOS 2.04-3.2.2
Uploader:     thumper109
Author:       thumper109
Type:         comm/tcp
Version:      ${APP_VERSION}
Architecture: m68k-amigaos >= 2.0.4
License:      GPLv3

amigafsd is the AmigaOS server daemon for amigafs, a lightweight network
filesystem bridge exposing mounted AmigaDOS volumes and raw floppy disk
images (DF0.adf..DF3.adf, DD 880 KiB and HD 1.76 MiB) to Linux and macOS
FUSE clients over TCP/IP.

Requirements:
  - Any 68000-68060 Amiga running AmigaOS 2.04 through 3.2.2 (Kickstart V37+)
  - Any bsdsocket.library v3+ TCP/IP stack (Roadshow, AmiTCP 3.0b2/4.x,
    Miami/MiamiDX, Genesis, EasyNet, or WinUAE/FS-UAE)

Installation:
  Copy C/amigafsd C:
  Protect C:amigafsd +e

Usage (from AmigaDOS Shell):
  amigafsd [PORT=4100] [VERBOSE]
  Press Ctrl-C to flush disks, spin down motors, and exit cleanly.

Source code and Linux/macOS clients:
  https://github.com/thumper109/amigafs
EOF

OUT_LHA="$OUT_DIR/amigafs-${APP_VERSION}-amigaos.lha"
rm -f "$OUT_LHA"

if command -v jlha >/dev/null 2>&1; then
    (cd "$TMP_DIR" && jlha a "$OUT_LHA" amigafs)
    echo "Created AmigaOS archive: $OUT_LHA"
elif command -v lha >/dev/null 2>&1; then
    (cd "$TMP_DIR" && lha a "$OUT_LHA" amigafs)
    echo "Created AmigaOS archive: $OUT_LHA"
else
    OUT_TGZ="$OUT_DIR/amigafs-${APP_VERSION}-amigaos.tar.gz"
    tar -C "$TMP_DIR" -czf "$OUT_TGZ" amigafs
    echo "Warning: neither 'jlha' nor 'lha' found; created fallback tarball: $OUT_TGZ" >&2
fi
