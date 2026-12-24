#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
amigafs_gui.py - Desktop-agnostic PySide6 (Qt 6) multi-Amiga manager for Linux.

Provides a compact native desktop window (working across KDE Plasma, GNOME,
XFCE, Cinnamon, Sway, Hyprland, i3 on both Wayland and X11 without requiring
a system tray) to configure, mount, browse, flush cache, view logs, and cleanly
eject multiple Amigas running amigafsd.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from typing import Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Pure-Python profile model, paths, and mount helpers (headless-testable)
# ---------------------------------------------------------------------------

IS_FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
REPO_ROOT = BUNDLE_ROOT if IS_FROZEN else Path(__file__).resolve().parent.parent
ICON_PATH = (BUNDLE_ROOT / "amigafs.svg") if IS_FROZEN else (Path(__file__).resolve().parent / "amigafs.svg")


def xdg_config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "amigafs"


def xdg_state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return base / "amigafs"


def mounts_root_dir() -> Path:
    return Path.home() / "Amiga"


def sanitize_slug(name: str, port: int = 4100) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-.")
    safe = cleaned or "amiga"
    return safe if port == 4100 else f"{safe}-{port}"


@dataclass
class AmigaProfile:
    host: str
    name: str = ""
    port: int = 4100
    cache_ttl: float = 30.0
    subtype: str = "sshfs"
    open_on_mount: bool = True
    id: str = field(default_factory=lambda: str(uuid.uuid4()))

    @property
    def display_name(self) -> str:
        trimmed = self.name.strip()
        return trimmed if trimmed else self.host.strip()

    @property
    def slug(self) -> str:
        return sanitize_slug(self.display_name, self.port)

    @property
    def mount_point(self) -> str:
        return str(mounts_root_dir() / self.slug)

    @property
    def log_file(self) -> str:
        return str(xdg_state_dir() / f"{self.slug}.log")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "AmigaProfile":
        return cls(
            id=str(data.get("id") or uuid.uuid4()),
            name=str(data.get("name", "")),
            host=str(data.get("host", "")).strip(),
            port=int(data.get("port", 4100)),
            cache_ttl=float(data.get("cache_ttl", 30.0)),
            subtype=str(data.get("subtype", "sshfs")),
            open_on_mount=bool(data.get("open_on_mount", True)),
        )


class ProfileStore:
    """Atomic JSON persistence for saved Amiga profiles."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or (xdg_config_dir() / "profiles.json")

    def load(self) -> List[AmigaProfile]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, list):
            return []
        profiles: List[AmigaProfile] = []
        for item in raw:
            if isinstance(item, dict) and str(item.get("host", "")).strip():
                try:
                    profiles.append(AmigaProfile.from_dict(item))
                except (TypeError, ValueError):
                    continue
        return profiles

    def save(self, profiles: List[AmigaProfile]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps([p.to_dict() for p in profiles], indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".profiles-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def _in_proc_mounts(path: str) -> bool:
    """True if `path` appears as an active mount target in /proc/mounts."""
    norm = os.path.abspath(path).rstrip("/") or "/"
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split(" ")
                if len(parts) < 2:
                    continue
                target = parts[1].replace("\\040", " ").rstrip("/") or "/"
                if target == norm:
                    return True
    except OSError:
        pass
    return False


def is_stale_mount_point(path: str) -> bool:
    """True if `path` is a dead/stale FUSE mountpoint (e.g. ENOTCONN)."""
    try:
        os.lstat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOTCONN, errno.EIO, errno.ESTALE):
            return True
        return False
    return False


def is_mount_point(path: str) -> bool:
    """True if `path` is currently a mounted filesystem root (different st_dev than parent)."""
    try:
        st_path = os.lstat(path)
        parent = os.path.dirname(os.path.abspath(path))
        st_parent = os.lstat(parent)
    except OSError:
        return False
    return st_path.st_dev != st_parent.st_dev


def _has_installed_desktop_entry(app_id: str = "amigafs") -> bool:
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    candidates = [
        xdg_data / "applications" / f"{app_id}.desktop",
        Path("/usr/local/share/applications") / f"{app_id}.desktop",
        Path("/usr/share/applications") / f"{app_id}.desktop",
    ]
    return any(p.is_file() for p in candidates)


def find_mount_script(repo_root: Path = REPO_ROOT) -> Optional[Path]:
    for rel in ("client/mount_amiga.py", "linux/mount_amiga.py"):
        candidate = repo_root / rel
        if candidate.is_file():
            return candidate
    return None


_MOUNT_PYTHON_CACHE: Optional[str] = None


def find_mount_python(repo_root: Path = REPO_ROOT, *, use_cache: bool = True) -> str:
    """Locate a Python 3 interpreter that has `fusepy` importable."""
    global _MOUNT_PYTHON_CACHE
    if use_cache and _MOUNT_PYTHON_CACHE:
        return _MOUNT_PYTHON_CACHE

    candidates: List[str] = []
    env_py = os.environ.get("AMIGAFS_PYTHON")
    if env_py:
        candidates.append(env_py)
    candidates.append(str(repo_root / ".venv" / "bin" / "python3"))
    candidates.append(sys.executable)
    which_py = shutil.which("python3")
    if which_py:
        candidates.append(which_py)
    candidates.append("/usr/bin/python3")

    seen = set()
    first_valid: Optional[str] = None
    for cand in candidates:
        if not cand:
            continue
        norm = os.path.abspath(cand)
        if norm in seen or not os.access(norm, os.X_OK):
            continue
        seen.add(norm)
        if first_valid is None:
            first_valid = norm
        try:
            res = subprocess.run(
                [norm, "-c", "import fuse"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            if res.returncode == 0:
                if use_cache:
                    _MOUNT_PYTHON_CACHE = norm
                return norm
        except (OSError, subprocess.SubprocessError):
            continue

    result = first_valid or sys.executable
    if use_cache:
        _MOUNT_PYTHON_CACHE = result
    return result


def build_mount_args(profile: AmigaProfile, mount_script: Optional[Path]) -> List[str]:
    common = [
        profile.host,
        profile.mount_point,
        "--port",
        str(profile.port),
        "--cache-ttl",
        f"{profile.cache_ttl:g}",
        "--subtype",
        profile.subtype,
        "--foreground",
    ]
    if mount_script is None:
        return ["--run-mount"] + common
    return [str(mount_script)] + common


def resolve_mount_command(profile: AmigaProfile, repo_root: Path = REPO_ROOT) -> Tuple[Optional[str], List[str]]:
    """Return (executable, args) to launch mount_amiga for both frozen AppImage and source runs."""
    if IS_FROZEN:
        return sys.executable, build_mount_args(profile, None)
    script = find_mount_script(repo_root)
    if script is None:
        return None, []
    return find_mount_python(repo_root), build_mount_args(profile, script)


def unmount_path(mount_point: str) -> bool:
    """Unmount a Linux FUSE mountpoint cleanly (including stale ENOTCONN mounts)."""
    def _still_mounted() -> bool:
        return (
            is_mount_point(mount_point)
            or is_stale_mount_point(mount_point)
            or _in_proc_mounts(mount_point)
        )

    if not _still_mounted():
        return True

    cmds: List[List[str]] = []
    for tool in ("fusermount3", "fusermount"):
        exe = shutil.which(tool)
        if exe:
            cmds.append([exe, "-u", mount_point])
    umount_exe = shutil.which("umount")
    if umount_exe:
        cmds.append([umount_exe, mount_point])
    for tool in ("fusermount3", "fusermount"):
        exe = shutil.which(tool)
        if exe:
            cmds.append([exe, "-uz", mount_point])

    for cmd in cmds:
        try:
            subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if not _still_mounted():
            return True
    return not _still_mounted()


def tail_log(path: str, max_lines: int = 200) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[-max_lines:])


# ---------------------------------------------------------------------------
# PySide6 (Qt 6) Desktop UI
# ---------------------------------------------------------------------------

try:
    from PySide6.QtCore import QProcess, Qt, QTimer, QUrl, Signal
    from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QIcon, QPainter, QColor
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QDoubleSpinBox,
        QFormLayout,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMenu,
        QMessageBox,
        QPlainTextEdit,
        QPushButton,
        QScrollArea,
        QSizePolicy,
        QSpinBox,
        QSystemTrayIcon,
        QToolButton,
        QVBoxLayout,
        QWidget,
    )

    HAS_PYSIDE6 = True
except ImportError:
    HAS_PYSIDE6 = False


if HAS_PYSIDE6:

    class StatusDot(QWidget):
        """Compact painted status indicator dot."""

        COLORS = {
            "mounted": "#2ecc71",
            "external": "#27ae60",
            "connecting": "#f39c12",
            "error": "#e74c3c",
            "idle": "#888888",
        }

        def __init__(self, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self._state = "idle"
            self.setFixedSize(12, 12)

        def set_state(self, state: str) -> None:
            if state != self._state:
                self._state = state
                self.update()

        def paintEvent(self, _event) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            color = QColor(self.COLORS.get(self._state, "#888888"))
            if self._state == "idle":
                pen = painter.pen()
                pen.setColor(color)
                pen.setWidthF(1.5)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(2, 2, 8, 8)
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(1, 1, 10, 10)
            painter.end()


    class ProfileDialog(QDialog):
        """Dialog to add or edit an Amiga connection profile."""

        SUBTYPE_CHOICES: List[Tuple[str, str]] = [
            ("sshfs — Remote/slow hint (recommended for Dolphin)", "sshfs"),
            ("amigafs — Local filesystem", "amigafs"),
            ("(none) — Plain FUSE", ""),
        ]

        def __init__(
            self,
            profile: Optional[AmigaProfile] = None,
            parent: Optional[QWidget] = None,
        ) -> None:
            super().__init__(parent)
            self._editing = profile
            self.setWindowTitle("Edit Amiga" if profile else "Add Amiga")
            self.setMinimumWidth(420)

            layout = QVBoxLayout(self)
            form = QFormLayout()
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

            self.name_edit = QLineEdit(profile.name if profile else "")
            self.name_edit.setPlaceholderText("e.g. Amiga 1000, A500++, Amiga 1200")
            form.addRow("Friendly Name:", self.name_edit)

            self.host_edit = QLineEdit(profile.host if profile else "")
            self.host_edit.setPlaceholderText("e.g. 192.168.1.50 or amiga.local")
            form.addRow("Host / IP Address:", self.host_edit)

            self.port_spin = QSpinBox()
            self.port_spin.setRange(1, 65535)
            self.port_spin.setValue(profile.port if profile else 4100)
            form.addRow("TCP Port:", self.port_spin)

            self.ttl_spin = QDoubleSpinBox()
            self.ttl_spin.setRange(0.0, 3600.0)
            self.ttl_spin.setDecimals(1)
            self.ttl_spin.setSingleStep(5.0)
            self.ttl_spin.setSuffix(" s")
            self.ttl_spin.setValue(profile.cache_ttl if profile else 30.0)
            form.addRow("Metadata Cache TTL:", self.ttl_spin)

            self.subtype_combo = QComboBox()
            for label, val in self.SUBTYPE_CHOICES:
                self.subtype_combo.addItem(label, val)
            cur_sub = profile.subtype if profile else "sshfs"
            idx = self.subtype_combo.findData(cur_sub)
            if idx >= 0:
                self.subtype_combo.setCurrentIndex(idx)
            else:
                self.subtype_combo.addItem(cur_sub, cur_sub)
                self.subtype_combo.setCurrentIndex(self.subtype_combo.count() - 1)
            form.addRow("FUSE Subtype:", self.subtype_combo)

            self.open_check = QCheckBox("Open in file manager after mounting")
            self.open_check.setChecked(profile.open_on_mount if profile else True)
            form.addRow("", self.open_check)

            self.mount_preview = QLabel()
            self.mount_preview.setStyleSheet("color: gray;")
            form.addRow("Mount Point:", self.mount_preview)

            layout.addLayout(form)

            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
            )
            buttons.accepted.connect(self._on_accept)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)

            self.name_edit.textChanged.connect(self._update_preview)
            self.host_edit.textChanged.connect(self._update_preview)
            self.port_spin.valueChanged.connect(self._update_preview)
            self._update_preview()
            self.host_edit.setFocus()

        def _update_preview(self) -> None:
            label = self.name_edit.text().strip() or self.host_edit.text().strip() or "amiga"
            slug = sanitize_slug(label, self.port_spin.value())
            self.mount_preview.setText(f"~/Amiga/{slug}")

        def _on_accept(self) -> None:
            if not self.host_edit.text().strip():
                QMessageBox.warning(self, "Host Required", "Please enter your Amiga's IP address or hostname.")
                self.host_edit.setFocus()
                return
            self.accept()

        def build_profile(self) -> AmigaProfile:
            return AmigaProfile(
                id=self._editing.id if self._editing else str(uuid.uuid4()),
                name=self.name_edit.text().strip(),
                host=self.host_edit.text().strip(),
                port=self.port_spin.value(),
                cache_ttl=self.ttl_spin.value(),
                subtype=str(self.subtype_combo.currentData()),
                open_on_mount=self.open_check.isChecked(),
            )


    class LogViewerDialog(QDialog):
        """Live log viewer for an Amiga mount."""

        def __init__(self, profile: AmigaProfile, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self.profile = profile
            self.setWindowTitle(f"Log — {profile.display_name}")
            self.resize(680, 420)

            layout = QVBoxLayout(self)
            path_lbl = QLabel(profile.log_file)
            path_lbl.setStyleSheet("color: gray;")
            path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(path_lbl)

            self.text = QPlainTextEdit()
            self.text.setReadOnly(True)
            font = self.text.font()
            font.setFamily("monospace")
            self.text.setFont(font)
            layout.addWidget(self.text)

            btn_row = QHBoxLayout()
            refresh_btn = QPushButton("Refresh")
            refresh_btn.clicked.connect(self.reload_log)
            clear_btn = QPushButton("Clear Log")
            clear_btn.clicked.connect(self._clear_log)
            close_btn = QPushButton("Close")
            close_btn.clicked.connect(self.accept)
            btn_row.addWidget(refresh_btn)
            btn_row.addWidget(clear_btn)
            btn_row.addStretch(1)
            btn_row.addWidget(close_btn)
            layout.addLayout(btn_row)

            self._timer = QTimer(self)
            self._timer.setInterval(1000)
            self._timer.timeout.connect(self.reload_log)
            self._timer.start()
            self.reload_log()

        def reload_log(self) -> None:
            content = tail_log(self.profile.log_file, max_lines=400) or "(no log output yet)"
            if content != self.text.toPlainText():
                self.text.setPlainText(content)
                sb = self.text.verticalScrollBar()
                sb.setValue(sb.maximum())

        def _clear_log(self) -> None:
            try:
                Path(self.profile.log_file).write_text("", encoding="utf-8")
            except OSError:
                pass
            self.reload_log()


    class ProfileCard(QFrame):
        """One saved Amiga row with live status and quick action buttons."""

        mount_toggled = Signal(str)
        open_requested = Signal(str)
        flush_requested = Signal(str)
        log_requested = Signal(str)
        edit_requested = Signal(str)
        delete_requested = Signal(str)

        def __init__(self, profile: AmigaProfile, parent: Optional[QWidget] = None) -> None:
            super().__init__(parent)
            self.profile = profile
            self.setFrameShape(QFrame.Shape.StyledPanel)
            self.setFrameShadow(QFrame.Shadow.Plain)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

            outer = QHBoxLayout(self)
            outer.setContentsMargins(12, 10, 12, 10)
            outer.setSpacing(10)

            self.dot = StatusDot()
            outer.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignTop)

            info = QVBoxLayout()
            info.setSpacing(2)
            self.title_lbl = QLabel()
            title_font = self.title_lbl.font()
            title_font.setBold(True)
            title_font.setPointSize(title_font.pointSize() + 1)
            self.title_lbl.setFont(title_font)

            self.detail_lbl = QLabel()
            self.detail_lbl.setStyleSheet("color: gray;")

            self.status_lbl = QLabel()
            self.status_lbl.setStyleSheet("font-size: 11px; color: gray;")

            info.addWidget(self.title_lbl)
            info.addWidget(self.detail_lbl)
            info.addWidget(self.status_lbl)
            outer.addLayout(info, 1)

            actions = QHBoxLayout()
            actions.setSpacing(6)

            self.mount_btn = QPushButton("Mount")
            self.mount_btn.setMinimumWidth(78)
            self.mount_btn.clicked.connect(lambda: self.mount_toggled.emit(self.profile.id))

            self.open_btn = QPushButton("Open")
            self.open_btn.setToolTip("Open mounted folder in your default file manager")
            self.open_btn.clicked.connect(lambda: self.open_requested.emit(self.profile.id))

            self.flush_btn = QPushButton("Flush")
            self.flush_btn.setToolTip("Flush metadata & directory cache (SIGUSR1)")
            self.flush_btn.clicked.connect(lambda: self.flush_requested.emit(self.profile.id))

            self.more_btn = QToolButton()
            self.more_btn.setText("⋯")
            self.more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = QMenu(self.more_btn)
            act_log = QAction("View Log…", menu)
            act_log.triggered.connect(lambda: self.log_requested.emit(self.profile.id))
            act_edit = QAction("Edit…", menu)
            act_edit.triggered.connect(lambda: self.edit_requested.emit(self.profile.id))
            act_copy = QAction("Copy Mount Path", menu)
            act_copy.triggered.connect(self._copy_mount_path)
            act_del = QAction("Delete", menu)
            act_del.triggered.connect(lambda: self.delete_requested.emit(self.profile.id))
            menu.addAction(act_log)
            menu.addAction(act_edit)
            menu.addAction(act_copy)
            menu.addSeparator()
            menu.addAction(act_del)
            self.more_btn.setMenu(menu)

            actions.addWidget(self.mount_btn)
            actions.addWidget(self.open_btn)
            actions.addWidget(self.flush_btn)
            actions.addWidget(self.more_btn)
            outer.addLayout(actions)

            self.update_state("idle", "")

        def _copy_mount_path(self) -> None:
            QApplication.clipboard().setText(self.profile.mount_point)

        def update_state(self, state: str, note: str = "") -> None:
            self.title_lbl.setText(self.profile.display_name)
            self.detail_lbl.setText(f"{self.profile.host}:{self.profile.port}  •  ~/Amiga/{self.profile.slug}")
            self.dot.set_state(state)

            if state == "mounted":
                self.status_lbl.setText(note or "Mounted")
                self.mount_btn.setText("Eject")
                self.mount_btn.setEnabled(True)
                self.open_btn.setEnabled(True)
                self.flush_btn.setEnabled(True)
            elif state == "external":
                self.status_lbl.setText(note or "Mounted externally")
                self.mount_btn.setText("Eject")
                self.mount_btn.setEnabled(True)
                self.open_btn.setEnabled(True)
                self.flush_btn.setEnabled(False)
            elif state == "connecting":
                self.status_lbl.setText(note or "Connecting…")
                self.mount_btn.setText("Cancel")
                self.mount_btn.setEnabled(True)
                self.open_btn.setEnabled(False)
                self.flush_btn.setEnabled(False)
            elif state == "error":
                self.status_lbl.setText(note or "Connection failed (see Log)")
                self.mount_btn.setText("Mount")
                self.mount_btn.setEnabled(True)
                self.open_btn.setEnabled(False)
                self.flush_btn.setEnabled(False)
            else:
                self.status_lbl.setText(note or "Not mounted")
                self.mount_btn.setText("Mount")
                self.mount_btn.setEnabled(True)
                self.open_btn.setEnabled(False)
                self.flush_btn.setEnabled(False)


    class ActiveMount:
        def __init__(self, profile: AmigaProfile, proc: QProcess, log_fh) -> None:
            self.profile = profile
            self.proc = proc
            self.log_fh = log_fh
            self.mounted = False
            self.stopping = False
            self.ticks = 0


    class AmigaFSWindow(QMainWindow):
        """Main desktop-agnostic AmigaFS manager window."""

        def __init__(self, store: Optional[ProfileStore] = None) -> None:
            super().__init__()
            self.store = store or ProfileStore()
            self.profiles: List[AmigaProfile] = self.store.load()
            self.active: Dict[str, ActiveMount] = {}
            self.last_errors: Dict[str, str] = {}
            self.cards: Dict[str, ProfileCard] = {}
            self._force_quit = False
            self._tray: Optional[QSystemTrayIcon] = None

            self.setWindowTitle("AmigaFS")
            self.setMinimumSize(540, 360)
            self.resize(600, 440)
            if ICON_PATH.is_file():
                self.setWindowIcon(QIcon(str(ICON_PATH)))

            self._build_ui()
            self._setup_optional_tray()
            self._rebuild_cards()

            # Periodic sync for mount readiness & external unmounts.
            self._poll_timer = QTimer(self)
            self._poll_timer.setInterval(300)
            self._poll_timer.timeout.connect(self._poll_mounts)
            self._poll_timer.start()

            self._refresh_all_states()

        def _build_ui(self) -> None:
            central = QWidget()
            root = QVBoxLayout(central)
            root.setContentsMargins(14, 14, 14, 10)
            root.setSpacing(10)

            # Header
            header = QHBoxLayout()
            header.setSpacing(10)
            icon_lbl = QLabel()
            if ICON_PATH.is_file():
                icon_lbl.setPixmap(QIcon(str(ICON_PATH)).pixmap(36, 36))
            header.addWidget(icon_lbl)

            title_col = QVBoxLayout()
            title_col.setSpacing(0)
            title = QLabel("AmigaFS")
            tfont = title.font()
            tfont.setBold(True)
            tfont.setPointSize(tfont.pointSize() + 4)
            title.setFont(tfont)
            self.subtitle_lbl = QLabel("No Amigas mounted")
            self.subtitle_lbl.setStyleSheet("color: gray;")
            title_col.addWidget(title)
            title_col.addWidget(self.subtitle_lbl)
            header.addLayout(title_col, 1)

            add_btn = QPushButton("+ Add Amiga")
            add_btn.clicked.connect(self._add_profile)
            header.addWidget(add_btn)
            root.addLayout(header)

            # Scrollable card container
            self.scroll = QScrollArea()
            self.scroll.setWidgetResizable(True)
            self.scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.list_host = QWidget()
            self.list_layout = QVBoxLayout(self.list_host)
            self.list_layout.setContentsMargins(0, 2, 0, 2)
            self.list_layout.setSpacing(8)
            self.scroll.setWidget(self.list_host)
            root.addWidget(self.scroll, 1)

            # Footer
            footer = QHBoxLayout()
            footer.setSpacing(8)

            open_root_btn = QPushButton("Open ~/Amiga")
            open_root_btn.clicked.connect(self._open_mounts_root)
            footer.addWidget(open_root_btn)

            self.eject_all_btn = QPushButton("Eject All")
            self.eject_all_btn.clicked.connect(self._eject_all)
            footer.addWidget(self.eject_all_btn)

            footer.addStretch(1)

            self.tray_check = QCheckBox("Minimize to tray on close")
            self.tray_check.setChecked(False)
            self.tray_check.setVisible(False)
            footer.addWidget(self.tray_check)

            quit_btn = QPushButton("Quit")
            quit_btn.clicked.connect(self._quit_app)
            footer.addWidget(quit_btn)
            root.addLayout(footer)

            self.setCentralWidget(central)
            self.statusBar().showMessage("Ready")

        def _setup_optional_tray(self) -> None:
            # Never assume a systray exists (GNOME / tiling WMs); only expose
            # an opt-in checkbox when the current desktop actually provides one.
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return
            self.tray_check.setVisible(True)
            tray = QSystemTrayIcon(self)
            if ICON_PATH.is_file():
                tray.setIcon(QIcon(str(ICON_PATH)))
            tray.setToolTip("AmigaFS")
            menu = QMenu(self)
            show_act = QAction("Show AmigaFS", menu)
            show_act.triggered.connect(self._restore_window)
            eject_act = QAction("Eject All", menu)
            eject_act.triggered.connect(self._eject_all)
            quit_act = QAction("Quit", menu)
            quit_act.triggered.connect(self._quit_app)
            menu.addAction(show_act)
            menu.addAction(eject_act)
            menu.addSeparator()
            menu.addAction(quit_act)
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            self._tray = tray

        def _on_tray_activated(self, reason) -> None:
            if reason == QSystemTrayIcon.ActivationReason.Trigger:
                self._restore_window()

        def _restore_window(self) -> None:
            self.showNormal()
            self.raise_()
            self.activateWindow()

        def _profile_by_id(self, pid: str) -> Optional[AmigaProfile]:
            for p in self.profiles:
                if p.id == pid:
                    return p
            return None

        def _rebuild_cards(self) -> None:
            while self.list_layout.count():
                item = self.list_layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()
            self.cards.clear()

            if not self.profiles:
                empty = QFrame()
                empty.setFrameShape(QFrame.Shape.StyledPanel)
                el = QVBoxLayout(empty)
                el.setContentsMargins(24, 32, 24, 32)
                el.setSpacing(10)
                msg = QLabel("No Amigas configured yet.")
                mfont = msg.font()
                mfont.setBold(True)
                msg.setFont(mfont)
                msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
                hint = QLabel(
                    "Start amigafsd on your Amiga, then click below to add its IP address."
                )
                hint.setStyleSheet("color: gray;")
                hint.setWordWrap(True)
                hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
                btn = QPushButton("Add Your First Amiga…")
                btn.clicked.connect(self._add_profile)
                el.addWidget(msg)
                el.addWidget(hint)
                el.addWidget(btn, 0, Qt.AlignmentFlag.AlignCenter)
                self.list_layout.addWidget(empty)
                self.list_layout.addStretch(1)
                return

            for profile in self.profiles:
                card = ProfileCard(profile)
                card.mount_toggled.connect(self._toggle_mount)
                card.open_requested.connect(self._open_profile)
                card.flush_requested.connect(self._flush_profile)
                card.log_requested.connect(self._view_log)
                card.edit_requested.connect(self._edit_profile)
                card.delete_requested.connect(self._delete_profile)
                self.cards[profile.id] = card
                self.list_layout.addWidget(card)
            self.list_layout.addStretch(1)

        def _profile_state(self, profile: AmigaProfile) -> Tuple[str, str]:
            act = self.active.get(profile.id)
            mounted_now = is_mount_point(profile.mount_point)
            if act is not None:
                if act.mounted or mounted_now:
                    return "mounted", f"Mounted (cache {profile.cache_ttl:g}s)"
                return "connecting", f"Connecting to {profile.host}:{profile.port}…"
            if mounted_now:
                return "external", "Mounted externally"
            err = self.last_errors.get(profile.id)
            if err:
                return "error", err
            return "idle", "Not mounted"

        def _refresh_all_states(self) -> None:
            mounted_count = 0
            for p in self.profiles:
                state, note = self._profile_state(p)
                if state in ("mounted", "external"):
                    mounted_count += 1
                card = self.cards.get(p.id)
                if card is not None:
                    card.update_state(state, note)

            if mounted_count == 0:
                self.subtitle_lbl.setText("No Amigas mounted")
            elif mounted_count == 1:
                self.subtitle_lbl.setText("1 Amiga mounted")
            else:
                self.subtitle_lbl.setText(f"{mounted_count} Amigas mounted")

            self.eject_all_btn.setEnabled(mounted_count > 0 or bool(self.active))

        # --- Profile CRUD ---

        def _add_profile(self) -> None:
            dlg = ProfileDialog(parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            prof = dlg.build_profile()
            self.profiles.append(prof)
            self.store.save(self.profiles)
            self._rebuild_cards()
            self._refresh_all_states()
            self.statusBar().showMessage(f"Added {prof.display_name}", 4000)

        def _edit_profile(self, pid: str) -> None:
            prof = self._profile_by_id(pid)
            if prof is None:
                return
            if pid in self.active or is_mount_point(prof.mount_point):
                QMessageBox.information(
                    self,
                    "Amiga Mounted",
                    f"Please eject {prof.display_name} before editing its connection settings.",
                )
                return
            dlg = ProfileDialog(profile=prof, parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            updated = dlg.build_profile()
            for idx, existing in enumerate(self.profiles):
                if existing.id == pid:
                    self.profiles[idx] = updated
                    break
            self.last_errors.pop(pid, None)
            self.store.save(self.profiles)
            self._rebuild_cards()
            self._refresh_all_states()
            self.statusBar().showMessage(f"Saved {updated.display_name}", 4000)

        def _delete_profile(self, pid: str) -> None:
            prof = self._profile_by_id(pid)
            if prof is None:
                return
            reply = QMessageBox.question(
                self,
                "Delete Amiga Profile",
                f"Remove '{prof.display_name}' ({prof.host}:{prof.port}) from saved Amigas?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            if pid in self.active or is_mount_point(prof.mount_point):
                self._unmount_profile(prof)
            self.profiles = [p for p in self.profiles if p.id != pid]
            self.last_errors.pop(pid, None)
            self.store.save(self.profiles)
            self._rebuild_cards()
            self._refresh_all_states()
            self.statusBar().showMessage(f"Deleted {prof.display_name}", 4000)

        # --- Mount / Unmount / Flush / Open ---

        def _toggle_mount(self, pid: str) -> None:
            prof = self._profile_by_id(pid)
            if prof is None:
                return
            if pid in self.active or is_mount_point(prof.mount_point):
                self._unmount_profile(prof)
            else:
                self._mount_profile(prof)

        def _mount_profile(self, profile: AmigaProfile) -> None:
            py, args = resolve_mount_command(profile)
            if py is None:
                QMessageBox.critical(
                    self,
                    "Missing mount_amiga.py",
                    "Could not locate client/mount_amiga.py in the repository.",
                )
                return

            root_mp = str(mounts_root_dir())
            if is_mount_point(root_mp) or is_stale_mount_point(root_mp):
                QMessageBox.warning(
                    self,
                    "~/Amiga Already Mounted",
                    f"{root_mp} is currently mounted directly (likely from a CLI session).\n\n"
                    f"Please unmount it first (e.g. `fusermount -u {root_mp}`), then try again.",
                )
                return

            if is_stale_mount_point(profile.mount_point) or _in_proc_mounts(profile.mount_point):
                unmount_path(profile.mount_point)

            mp = Path(profile.mount_point)
            try:
                mp.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(
                    self,
                    "Mount Point Unavailable",
                    f"Could not prepare mount directory:\n{profile.mount_point}\n\n"
                    f"Reason: {exc}\n\n"
                    f"If a regular file exists at this path or a stale FUSE mount is stuck, "
                    f"remove or unmount it (e.g. `fusermount -uz \"{profile.mount_point}\"`) "
                    f"or change the profile's friendly name.",
                )
                self.last_errors[profile.id] = f"Mount point error: {exc}"
                self._refresh_all_states()
                return
            log_path = Path(profile.log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_path, "w", encoding="utf-8", buffering=1)

            proc = QProcess(self)
            proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
            proc.readyReadStandardOutput.connect(lambda pid=profile.id: self._read_proc_output(pid))
            proc.finished.connect(
                lambda code, status, pid=profile.id: self._on_proc_finished(pid, code, status)
            )
            proc.errorOccurred.connect(
                lambda err, pid=profile.id: self._on_proc_error(pid, err)
            )

            log_fh.write(f"$ {py} {' '.join(args)}\n")

            self.last_errors.pop(profile.id, None)
            self.active[profile.id] = ActiveMount(profile, proc, log_fh)
            proc.start(py, args)

            self.statusBar().showMessage(f"Connecting to {profile.display_name} ({profile.host})…")
            self._refresh_all_states()

        def _read_proc_output(self, pid: str) -> None:
            act = self.active.get(pid)
            if act is None:
                return
            raw = bytes(act.proc.readAllStandardOutput()).decode("utf-8", errors="replace")
            if raw and act.log_fh and not act.log_fh.closed:
                act.log_fh.write(raw)

        def _on_proc_error(self, pid: str, err) -> None:
            act = self.active.get(pid)
            if act is None or act.stopping:
                return
            self.last_errors[pid] = f"Failed to start mount process ({err})"
            self._refresh_all_states()

        def _on_proc_finished(self, pid: str, exit_code: int, _exit_status) -> None:
            act = self.active.pop(pid, None)
            if act is None:
                return
            # Drain any trailing output
            raw = bytes(act.proc.readAllStandardOutput()).decode("utf-8", errors="replace")
            if raw and act.log_fh and not act.log_fh.closed:
                act.log_fh.write(raw)
            if act.log_fh and not act.log_fh.closed:
                act.log_fh.close()

            if not act.stopping and (exit_code != 0 or not act.mounted):
                last_lines = [ln.strip() for ln in tail_log(act.profile.log_file, 6).splitlines() if ln.strip()]
                summary = last_lines[-1] if last_lines else f"Exited with status {exit_code}"
                self.last_errors[pid] = summary
                self.statusBar().showMessage(f"{act.profile.display_name}: {summary}", 8000)
            else:
                self._cleanup_empty_mountpoint(act.profile.mount_point)
                self.statusBar().showMessage(f"Ejected {act.profile.display_name}", 4000)

            self._refresh_all_states()

        def _poll_mounts(self) -> None:
            changed = False
            for pid, act in list(self.active.items()):
                if act.stopping:
                    continue
                if not act.mounted:
                    act.ticks += 1
                    if is_mount_point(act.profile.mount_point):
                        act.mounted = True
                        changed = True
                        self.statusBar().showMessage(
                            f"Mounted {act.profile.display_name} at {act.profile.mount_point}",
                            5000,
                        )
                        if act.profile.open_on_mount:
                            self._open_path(act.profile.mount_point)
                    elif act.ticks > 50:  # 15 seconds
                        self.last_errors[pid] = "Timed out waiting for FUSE mount (see Log)"
                        self._unmount_profile(act.profile)
                        changed = True
                else:
                    if not is_mount_point(act.profile.mount_point):
                        act.mounted = False
                        changed = True
            if changed:
                self._refresh_all_states()

        def _cleanup_empty_mountpoint(self, mount_point: str) -> None:
            if is_mount_point(mount_point):
                return
            try:
                os.rmdir(mount_point)
            except OSError:
                pass

        def _unmount_profile(self, profile: AmigaProfile) -> None:
            act = self.active.get(profile.id)
            if act is not None:
                act.stopping = True

            unmount_path(profile.mount_point)

            if act is not None and act.proc.state() != QProcess.ProcessState.NotRunning:
                act.proc.terminate()
                if not act.proc.waitForFinished(2500):
                    act.proc.kill()
                    act.proc.waitForFinished(1000)

            self._cleanup_empty_mountpoint(profile.mount_point)
            self._refresh_all_states()

        def _eject_all(self) -> None:
            for prof in list(self.profiles):
                if prof.id in self.active or is_mount_point(prof.mount_point):
                    self._unmount_profile(prof)
            self.statusBar().showMessage("Ejected all Amigas", 4000)

        def _open_path(self, path: str) -> None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

        def _open_profile(self, pid: str) -> None:
            prof = self._profile_by_id(pid)
            if prof is not None and is_mount_point(prof.mount_point):
                self._open_path(prof.mount_point)

        def _open_mounts_root(self) -> None:
            root = mounts_root_dir()
            root.mkdir(parents=True, exist_ok=True)
            self._open_path(str(root))

        def _flush_profile(self, pid: str) -> None:
            act = self.active.get(pid)
            if act is None:
                return
            os_pid = act.proc.processId()
            if os_pid <= 0:
                return
            try:
                os.kill(int(os_pid), signal.SIGUSR1)
                self.statusBar().showMessage(
                    f"Flushed metadata cache for {act.profile.display_name}", 4000
                )
            except OSError as exc:
                self.statusBar().showMessage(f"Cache flush failed: {exc}", 5000)

        def _view_log(self, pid: str) -> None:
            prof = self._profile_by_id(pid)
            if prof is None:
                return
            dlg = LogViewerDialog(prof, parent=self)
            dlg.exec()

        def _quit_app(self) -> None:
            self._force_quit = True
            self.close()

        def closeEvent(self, event: QCloseEvent) -> None:
            if not self._force_quit and self._tray is not None and self.tray_check.isChecked():
                self._tray.show()
                self.hide()
                event.ignore()
                return

            has_active = bool(self.active)
            if has_active and not self._force_quit:
                reply = QMessageBox.question(
                    self,
                    "Eject Active Amigas?",
                    "One or more Amigas are currently mounted.\n"
                    "Eject all active mounts and quit AmigaFS?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Yes,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return

            self._eject_all()
            if self._tray is not None:
                self._tray.hide()
            event.accept()


def _run_embedded_mount(mount_argv: List[str]) -> int:
    """Subprocess entrypoint used by frozen AppImage builds to run client/mount_amiga.py."""
    client_dir = str(REPO_ROOT / "client")
    if client_dir not in sys.path:
        sys.path.insert(0, client_dir)
    import mount_amiga  # type: ignore[import-not-found]

    return int(mount_amiga.main(mount_argv))


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv[1:])
    if raw_argv and raw_argv[0] == "--run-mount":
        return _run_embedded_mount(raw_argv[1:])

    if not HAS_PYSIDE6:
        print(
            "Error: 'PySide6' is not installed in this Python interpreter.\n"
            "Install it via your distro package manager (e.g. `python3-pyside6`)\n"
            "or into a virtual environment:\n"
            "  .venv/bin/pip install -r linux/requirements-gui.txt",
            file=sys.stderr,
        )
        return 1

    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("AmigaFS")
    app.setApplicationDisplayName("AmigaFS")
    if _has_installed_desktop_entry("amigafs"):
        app.setDesktopFileName("amigafs")
    if ICON_PATH.is_file():
        app.setWindowIcon(QIcon(str(ICON_PATH)))

    win = AmigaFSWindow()
    win.show()

    # Let Ctrl-C in a launching terminal trigger a clean shutdown.
    def _handle_sigint(_sig, _frame) -> None:
        win._quit_app()

    signal.signal(signal.SIGINT, _handle_sigint)
    signal.signal(signal.SIGTERM, _handle_sigint)
    sig_pump = QTimer()
    sig_pump.setInterval(250)
    sig_pump.timeout.connect(lambda: None)
    sig_pump.start()

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
