#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# install_desktop.sh - Install (or uninstall) the AmigaFS Linux desktop entry,
# Boing Ball icon, and ~/.local/bin/amigafs-gui launcher.
#
# Usage:
#   linux/install_desktop.sh             # Install for current user
#   linux/install_desktop.sh --uninstall # Remove installed launcher/icon/entry

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BIN_DIR="${HOME}/.local/bin"
APPS_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/applications"
ICON_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/icons/hicolor/scalable/apps"

LAUNCHER="${BIN_DIR}/amigafs-gui"
DESKTOP_FILE="${APPS_DIR}/amigafs.desktop"
ICON_DEST="${ICON_DIR}/amigafs.svg"

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -f "${LAUNCHER}" "${DESKTOP_FILE}" "${ICON_DEST}"
    command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "${APPS_DIR}" >/dev/null 2>&1 || true
    command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t "${XDG_DATA_HOME:-${HOME}/.local/share}/icons/hicolor" >/dev/null 2>&1 || true
    echo "Uninstalled AmigaFS desktop launcher."
    exit 0
fi

find_gui_python() {
    local cand
    for cand in \
        "${AMIGAFS_GUI_PYTHON:-}" \
        "${REPO_ROOT}/.venv/bin/python3" \
        "$(command -v python3 2>/dev/null || true)" \
        "/usr/bin/python3"; do
        if [[ -n "${cand}" && -x "${cand}" ]]; then
            if "${cand}" -c "import PySide6" >/dev/null 2>&1; then
                echo "${cand}"
                return 0
            fi
        fi
    done
    return 1
}

if ! GUI_PYTHON="$(find_gui_python)"; then
    echo "Error: PySide6 was not found in .venv or system python3." >&2
    echo "Install it via your distro package manager (e.g. python3-pyside6) or:" >&2
    echo "  .venv/bin/pip install -r linux/requirements-gui.txt" >&2
    exit 1
fi

mkdir -p "${BIN_DIR}" "${APPS_DIR}" "${ICON_DIR}"

install -m 644 "${SCRIPT_DIR}/amigafs.svg" "${ICON_DEST}"

cat > "${LAUNCHER}" <<EOF
#!/usr/bin/env bash
exec "${GUI_PYTHON}" "${SCRIPT_DIR}/amigafs_gui.py" "\$@"
EOF
chmod +x "${LAUNCHER}"

cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=AmigaFS
GenericName=Amiga Network Filesystem Manager
Comment=Mount and manage Amiga volumes and raw floppy ADFs over TCP/IP
Exec=${LAUNCHER}
Icon=amigafs
Terminal=false
Categories=Network;FileTools;Utility;
Keywords=Amiga;ADF;FUSE;AmigaOS;Network;
StartupWMClass=amigafs
EOF

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "${APPS_DIR}" >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t "${XDG_DATA_HOME:-${HOME}/.local/share}/icons/hicolor" >/dev/null 2>&1 || true

echo "Installed AmigaFS Linux desktop app:"
echo "  Launcher : ${LAUNCHER} (using ${GUI_PYTHON})"
echo "  Desktop  : ${DESKTOP_FILE}"
echo "  Icon     : ${ICON_DEST}"
