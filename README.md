# amigafs (`amigafsd` + `mount_amiga.py`)

A minimal, **file-manager-friendly** (Dolphin, Nautilus, Thunar, **macOS Finder**, CLI) network filesystem bridge between a **Linux or macOS** machine and any classic **Amiga** running **AmigaOS 2.04 through 3.2.2** over TCP/IP.

- **AmigaOS C server (`amiga/amigafsd`)**: Compiled for Motorola 68000 (runs on 68000–68060) and AmigaOS 2.04–3.2.2 (Kickstart V37–V47) using `bsdsocket.library` v3+, `dos.library`, and `trackdisk.device`. Exposes currently mounted Amiga volumes at `/` alongside virtual raw floppy disk files (`DF0.adf`–`DF3.adf`, both 880 KiB DD and 1.76 MiB HD).
- **Linux & macOS Python FUSE client (`client/mount_amiga.py`)**: Uses `fusepy` (`libfuse` on Linux; **FUSE-T** or **macFUSE** on macOS) to mount the Amiga at `~/Amiga` over TCP so you can browse, drag-and-drop files, and read/write floppy ADF images directly in **Dolphin**, **Finder**, or CLI tools (`cp`, `dd`, `ls`). Thin compatibility wrappers remain in `linux/` for existing scripts.
- **Shared binary RPC protocol (`protocol/amigafs_proto.h`)**: Length-prefixed big-endian frames with a single C header compiled into `amigafsd` and parsed directly by `client/proto_client.py`.

---

## Compatibility

### Amiga Hardware & OS

- **CPU:** Motorola 68000, 68010, 68020, 68030, 68040, 68060 (alignment-safe 68000 binary, Chip RAM DMA track buffer, ~50 KB total runtime RAM).
- **AmigaOS:** 2.04, 2.1, 3.0, 3.1, 3.1.4, 3.5, 3.9, 3.2, 3.2.1, 3.2.2 (any Kickstart/Workbench V37+).
- **Floppies:** Auto-detects `DF0:`–`DF3:` and queries `TD_GETGEOMETRY` per inserted disk to support both **880 KiB DD** and **1.76 MiB HD** floppies.
- **File size limit:** Individual files up to **2 GiB** (classic 32-bit `dos.library` `Seek`/`SetFileSize` limit).

### Amiga TCP/IP Stacks & Network Interfaces

- **Supported TCP/IP stacks (`bsdsocket.library` v3+):**
  - **Roadshow**
  - **AmiTCP** 3.0b2 and 4.x
  - **Miami** / **MiamiDX**
  - **Genesis** (AmigaOS 3.9)
  - **EasyNet**
  - **WinUAE / FS-UAE** built-in `bsdsocket.library`
- **Not natively supported:** Older stacks that do not provide `bsdsocket.library` (such as Commodore **AS225r2 / INet225** `socket.library` or **TermiteTCP** without a `bsdsocket.library` wrapper).
- **Network hardware:** Works over any SANA-II or TCP/IP-supported interface (Ethernet, PCMCIA Wi-Fi/Ethernet, Zorro NICs, serial SLIP/PPP, parallel-port adapters, accelerator networking, or emulator networking).

### Client Platforms

- **Linux:** Python 3 + `fusepy` + system `libfuse2`.
- **macOS (Apple Silicon & Intel):** Python 3 + `fusepy` + **macFUSE** (4.x kext or 5.x kext / kext-less **FSKit**) or **FUSE-T**.

---

## Why It Stays Fast Over Classic Amiga Links

- **`READDIR` returns full metadata (`Attr`) + `DT_DIR`/`DT_REG`**: One RPC lists a directory, supplies file types directly to FUSE, and primes the metadata cache (30 s default TTL), eliminating per-file `getattr` storms.
- **Remote/network storage hints**: Defaults to FUSE subtype `sshfs` on Linux (so KDE/Dolphin classifies the mount as slow network storage) and mounts as a remote volume with `noappledouble` + `noapplexattr`/`nonamedattr` on macOS (stopping Finder and Spotlight from creating `._*` AppleDouble clutter or indexing the Amiga).
- **Kernel FUSE caching + per-volume `statfs` cache**: Enables kernel `entry_timeout`, `attr_timeout`, `negative_timeout`, and `auto_cache` (Linux & macFUSE), plus caches `statfs` per volume so file-manager status bars stop polling the Amiga.
- **Lazy read-only open + read-head LRU cache**: Repeated MIME-type sniffs, QuickLook probes, `O_EVTONLY` watches, and thumbnail opens on regular files are answered locally with zero RPCs while keeping raw floppy (`DFx.adf`) checks live.
- **Exact offset/length `READ` and `WRITE`**: Desktop MIME sniffing and thumbnailers only read the requested byte range (e.g. 512–4096 bytes) instead of pulling whole files or entire floppy images.
- **Motor-free floppy status & safe writes**: Listing `~/Amiga` checks `TD_CHANGESTATE` / `TD_PROTSTATUS` without spinning the floppy drive motor. Reads and writes use an 11 KiB Chip RAM track cache, `ETD_*` change-count-guarded I/O (aborting safely if a disk is swapped mid-transfer), `Inhibit("DFx:", DOSTRUE/DOSFALSE)` coordination with AmigaDOS during writes, and automatic motor spin-down on close or after 2 seconds idle.
- **Zero-RPC local handling of desktop & Finder probes**: `getxattr`/`listxattr` (`ENOATTR` on macOS, `ENODATA` on Linux), missing-file lookups inside any cached directory, and desktop/Finder probe dotfiles (`.directory`, `.hidden`, `.Trash-*`, `.xdg-*`, `.DS_Store`, `._*`, `.Spotlight-V100`, `.fseventsd`, `.TemporaryItems`, `Icon\r`, etc.) are answered locally without hitting the Amiga.
- **macOS NFD → NFC Unicode normalization**: Translates macOS decomposed filenames (e.g. `Cafe\u0301`) to precomposed NFC so accented filenames map cleanly to AmigaOS Latin-1.
- **`TCP_NODELAY` + requester suppression**: Disables Nagle delay on both sides and sets `pr_WindowPtr = -1` on AmigaOS so ejected disks never freeze the server with a Workbench requester.

---

## Project Layout

```text
amigafs/
├── LICENSE                     # GNU General Public License v3.0
├── Makefile                    # Cross-compiles amiga/amigafsd and runs tests
├── protocol/
│   ├── amigafs_proto.h         # Shared canonical protocol header (C + Python)
│   └── PROTOCOL.md             # Wire-format reference
├── amiga/
│   ├── main.c                  # CLI args, bsdsocket.library TCP loop, Ctrl-C
│   ├── proto_io.c / .h         # Alignment-safe big-endian framing (68000-safe)
│   ├── handler.c / .h          # RPC dispatcher & virtual root
│   ├── dos_ops.c / .h          # V37+ dos.library operations
│   ├── disk_ops.c / .h         # trackdisk.device DF0.adf..DF3.adf DD/HD R/W
│   └── open_files.c / .h       # Bounded handle table (16 slots)
├── client/
│   ├── mount_amiga.py          # Cross-platform Linux & macOS FUSE client
│   ├── proto_client.py         # Binary RPC client parsing amigafs_proto.h
│   ├── mock_server.py          # Local mock server for testing without an Amiga
│   └── requirements.txt        # fusepy
├── macos/
│   ├── AmigaFSMenuBar.swift    # Native macOS menu bar launcher & multi-mount manager
│   ├── generate_icon.swift     # Generates Boing-Ball AppIcon.icns
│   └── build_app.sh            # Builds macos/AmigaFS.app (optional --install)
├── linux/
│   ├── amigafs_gui.py          # Desktop-agnostic PySide6 (Qt 6) multi-Amiga GUI
│   ├── amigafs.svg             # Boing-Ball vector app icon
│   ├── install_desktop.sh      # Installs ~/.local/bin/amigafs-gui & .desktop entry
│   ├── requirements-gui.txt    # PySide6 (optional GUI dependency)
│   └── *.py                    # Thin CLI compatibility wrappers pointing to client/
└── tests/
    └── test_protocol.py        # Protocol, ADF I/O, FUSE cache, macOS & GUI tests
```

---

## Downloads (GitHub Releases)

Pre-built release packages are built automatically on every tagged release:

- **AmigaOS (`amigafs-<ver>-amigaos.lha`):** Extract and copy `C/amigafsd` to `C:` (`Protect C:amigafsd +e`), then run `amigafsd` from an AmigaDOS Shell.
- **Linux (`AmigaFS-<ver>-x86_64.AppImage`):** Self-contained, distro-agnostic PySide6 GUI + FUSE client (only requires system `libfuse2` / `fuse-libs`). Make executable (`chmod +x`) and run directly.
- **macOS (`AmigaFS-<ver>-macOS-universal.dmg`):** Universal (Apple Silicon + Intel) menu bar app with bundled `fusepy` (requires **macFUSE 5+** or **FUSE-T**; run `xattr -cr /Applications/AmigaFS.app` once if Gatekeeper prompts on first launch).

---

## Building the AmigaOS Server (`amigafsd`)

Requires `m68k-amigaos-gcc` (e.g. `/opt/amiga/bin` in `PATH`):

```bash
make
```

This builds `amiga/amigafsd` (~20 KB standalone binary, `-noixemul -m68000`, ~50 KB total runtime RAM including the Chip RAM track buffer).

### Running on the Amiga

Start your TCP/IP stack (`Roadshow`, `AmiTCP`, `Miami`, `Genesis`, etc.), then run from an AmigaDOS Shell/CLI:

```text
amigafsd
```

Optional CLI arguments:

```text
amigafsd PORT=4100 VERBOSE
```

Press **Ctrl-C** at any time to flush pending floppy writes, uninhibit drives, spin down motors, and exit cleanly.

> **Security note:** `amigafsd` listens on TCP port `4100` without authentication and provides full read/write access to mounted volumes and floppy drives. Run it only on trusted local networks or point-to-point links—never expose it directly to the internet.

---

## Setting Up & Running the FUSE Client

### Linux

Install system `libfuse2` (e.g. `sudo apt install libfuse2` or `sudo dnf install fuse-libs`) and `fusepy`:

```bash
python3 -m venv .venv
.venv/bin/pip install -r client/requirements.txt
```

Mount your Amiga (replace `<amiga-ip>` with your Amiga's IP address):

```bash
.venv/bin/python3 client/mount_amiga.py <amiga-ip>
```

By default this mounts at `~/Amiga` in the foreground (press `Ctrl-C` or run `fusermount -u ~/Amiga` to unmount). Open `~/Amiga` in **Dolphin** or any file manager.

#### Linux Desktop App (`amigafs-gui`, PySide6)

For a compact, desktop-agnostic Qt 6 window (works across KDE Plasma, GNOME, XFCE, Cinnamon, Sway, Hyprland, and i3 on Wayland and X11 without requiring a system tray):

1. Install **PySide6** via your distro package manager (e.g. `sudo dnf install python3-pyside6` or `sudo apt install python3-pyside6`) or into `.venv`:

```bash
.venv/bin/pip install -r linux/requirements-gui.txt
```

2. Run directly or install the application-menu launcher and Boing-Ball icon:

```bash
# Run directly:
python3 linux/amigafs_gui.py

# Or install ~/.local/bin/amigafs-gui, desktop entry, and icon:
make linux-app
# (Remove later with: linux/install_desktop.sh --uninstall)
```

Features:

- Manages **multiple simultaneous Amigas** with saved profiles (`~/.config/amigafs/profiles.json`), each mounted under `~/Amiga/<name>`.
- One-click **Mount / Eject**, **Open** (opens Dolphin, Nautilus, Thunar, etc. via `xdg-open`), **Flush** cache (`SIGUSR1`), and live **View Log** (`~/.local/state/amigafs/<name>.log`).
- Optional *"Minimize to tray on close"* toggle only shown when your desktop supports a system tray (off by default).

### macOS

1. Install a macOS FUSE backend — either **macFUSE 5+** (supports both kernel and kext-less **FSKit** backends) or **FUSE-T** (kext-less):

```bash
# Option A: macFUSE 5+ (supports kext and user-space FSKit via --fuse-backend macfuse-fskit)
brew install --cask macfuse

# Option B: FUSE-T (no kernel extension required)
brew tap macos-fuse-t/homebrew-cask
brew install fuse-t
```

2. Install `fusepy` in a virtual environment:

```bash
python3 -m venv .venv
.venv/bin/pip install -r client/requirements.txt
```

3. Mount your Amiga from the CLI (auto-detects FUSE-T or macFUSE):

```bash
.venv/bin/python3 client/mount_amiga.py <amiga-ip>
```

By default this mounts at `~/Amiga` with Finder volume name `Amiga` (press `Ctrl-C` or run `umount ~/Amiga` / `diskutil unmount ~/Amiga` to unmount). Open `~/Amiga` in **Finder** (`open ~/Amiga`).

#### macOS Menu Bar App (`AmigaFS.app`)

For one-click mounting and managing multiple Amigas simultaneously from the macOS menu bar (requires Xcode Command Line Tools):

```bash
make macos-app
# Or also install into /Applications:
macos/build_app.sh --install
```

Double-click `macos/AmigaFS.app` (or `/Applications/AmigaFS.app`):

- Adds a Boing-Ball icon to your menu bar and prompts for your Amiga's IP/hostname (with optional friendly label, port, cache TTL, and backend selector).
- Mounts each Amiga under `~/Amiga/<name>` and opens a Finder window automatically.
- Supports **multiple simultaneous Amigas**, saved profiles (`~/Library/Application Support/amigafs/profiles.json`), one-click cache flush (`SIGUSR1`), log viewing, and clean unmount on Eject or Quit.

> **Tip for macOS Finder over slow links:** In Finder's View Options (`Cmd+J`), disable **Show icon preview** and **Calculate all sizes** to prevent Finder from opening files and walking subdirectories in the background.

### Useful Options

```bash
# Custom mountpoint and port
.venv/bin/python3 client/mount_amiga.py 192.168.1.50 ~/Amiga --port 4100

# Increase metadata/directory cache TTL (default is 30 s) for slower links
.venv/bin/python3 client/mount_amiga.py 192.168.1.50 --cache-ttl 120

# macOS: custom Finder volume name and explicit FUSE backend selection
#   (macfuse, macfuse-fskit for macFUSE 5+ FSKit, or fuse-t)
.venv/bin/python3 client/mount_amiga.py 192.168.1.50 --volname "Amiga 1200" --fuse-backend macfuse-fskit

# Linux: override FUSE subtype if you want Dolphin to treat the mount as local instead of remote
.venv/bin/python3 client/mount_amiga.py 192.168.1.50 --subtype amigafs

# Immediately flush cached listings if you changed files directly on the Amiga
pkill -USR1 -f mount_amiga.py

# Read or write raw floppy ADF images directly
cp ~/Amiga/DF0.adf ~/backup_disk.adf
cp ~/games/demo.adf ~/Amiga/DF0.adf
```

> **Tip for Dolphin over slow links:** Turn off **Previews** in Dolphin (toolbar toggle) and avoid showing recursive folder item counts in Details view—Dolphin otherwise opens every file and subfolder in the background just to draw previews and counts.

---

## Testing Locally (Without an Amiga Connected)

Run the unit & integration test suite:

```bash
make test
```

Or launch the local mock server and mount it via FUSE to test Dolphin or Finder behavior locally:

```bash
python3 client/mock_server.py
# In another terminal:
.venv/bin/python3 client/mount_amiga.py 127.0.0.1 ~/Amiga
```

---

## License

This project is free software, licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [LICENSE](LICENSE) for the full text.
