# amigafs (`amigafsd` + `mount_amiga.py`)

A minimal, **file-manager-friendly** (Dolphin, Nautilus, Thunar, CLI) network filesystem bridge between a Linux PC and any classic **Amiga** running **AmigaOS 2.04 through 3.2.2** over TCP/IP.

- **AmigaOS C server (`amiga/amigafsd`)**: Compiled for Motorola 68000 (runs on 68000–68060) and AmigaOS 2.04–3.2.2 (Kickstart V37–V47) using `bsdsocket.library` v3+, `dos.library`, and `trackdisk.device`. Exposes currently mounted Amiga volumes at `/` alongside virtual raw floppy disk files (`DF0.adf`–`DF3.adf`, both 880 KiB DD and 1.76 MiB HD).
- **Linux Python FUSE client (`linux/mount_amiga.py`)**: Uses `fusepy` to mount the Amiga at `~/Amiga` over TCP so you can browse, drag-and-drop files, and read/write floppy ADF images directly in **Dolphin** (or CLI tools like `cp`, `dd`, `ls`).
- **Shared binary RPC protocol (`protocol/amigafs_proto.h`)**: Length-prefixed big-endian frames with a single C header compiled into `amigafsd` and parsed directly by `linux/proto_client.py`.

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

---

## Why It Stays Fast Over Classic Amiga Links

- **`READDIR` returns full metadata (`Attr`) + `DT_DIR`/`DT_REG`**: One RPC lists a directory, supplies file types directly to FUSE, and primes the metadata cache (30 s default TTL), eliminating per-file `getattr` storms.
- **Remote/network storage hint (`subtype=sshfs`)**: Defaults to FUSE subtype `sshfs` (configurable via `--subtype`) so KDE/Dolphin automatically classifies the mount as slow network storage and throttles background previews and MIME sniffing.
- **Kernel FUSE caching + per-volume `statfs` cache**: Enables Linux kernel `entry_timeout`, `attr_timeout`, `negative_timeout`, and `auto_cache`, plus caches `statfs` per volume so file-manager status bars stop polling the Amiga.
- **Lazy read-only open + read-head LRU cache**: Repeated MIME-type sniffs and thumbnail opens on regular files are answered locally with zero RPCs while keeping raw floppy (`DFx.adf`) checks live.
- **Exact offset/length `READ` and `WRITE`**: Desktop MIME sniffing and thumbnailers only read the requested byte range (e.g. 512–4096 bytes) instead of pulling whole files or entire floppy images.
- **Motor-free floppy status & safe writes**: Listing `~/Amiga` checks `TD_CHANGESTATE` / `TD_PROTSTATUS` without spinning the floppy drive motor. Reads and writes use an 11 KiB Chip RAM track cache, `ETD_*` change-count-guarded I/O (aborting safely if a disk is swapped mid-transfer), `Inhibit("DFx:", DOSTRUE/DOSFALSE)` coordination with AmigaDOS during writes, and automatic motor spin-down on close or after 2 seconds idle.
- **Zero-RPC local handling of desktop probes**: `getxattr`/`listxattr`, missing-file lookups inside any cached directory, and desktop probe dotfiles (`.directory`, `.hidden`, `.Trash-*`, `.xdg-*`) are answered locally without hitting the Amiga.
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
├── linux/
│   ├── mount_amiga.py          # FUSE mount script (defaults to ~/Amiga)
│   ├── proto_client.py         # Binary RPC client parsing amigafs_proto.h
│   ├── mock_server.py          # Local mock server for testing on Linux
│   └── requirements.txt        # fusepy
└── tests/
    └── test_protocol.py        # Protocol, ADF I/O, and FUSE cache tests
```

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

## Setting Up & Running the Linux FUSE Client

Install `fusepy` (system `libfuse2` is required by `fusepy`):

```bash
python3 -m venv .venv
.venv/bin/pip install -r linux/requirements.txt
```

Mount your Amiga (replace `<amiga-ip>` with your Amiga's IP address):

```bash
.venv/bin/python3 linux/mount_amiga.py <amiga-ip>
```

By default this mounts at `~/Amiga` in the foreground (press `Ctrl-C` or run `fusermount -u ~/Amiga` to unmount). Open `~/Amiga` in **Dolphin** or any file manager.

### Useful Options

```bash
# Custom mountpoint and port
.venv/bin/python3 linux/mount_amiga.py 192.168.1.50 ~/Amiga --port 4100

# Increase metadata/directory cache TTL (default is 30 s) for slower links
.venv/bin/python3 linux/mount_amiga.py 192.168.1.50 --cache-ttl 120

# Override FUSE subtype if you want Dolphin to treat the mount as local instead of remote
.venv/bin/python3 linux/mount_amiga.py 192.168.1.50 --subtype amigafs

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

Or launch the local mock server and mount it via FUSE to test Dolphin behavior on Linux:

```bash
python3 linux/mock_server.py
# In another terminal:
.venv/bin/python3 linux/mount_amiga.py 127.0.0.1 ~/Amiga
```

---

## License

This project is free software, licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [LICENSE](LICENSE) for the full text.
