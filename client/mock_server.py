#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
mock_server.py - Local Python implementation of the amigafsd wire protocol.

Used by automated tests and for testing mount_amiga.py + Dolphin/Finder on
Linux and macOS without needing a real Amiga powered on. Exposes a local
directory tree as virtual Amiga volumes (e.g. RAM/, Workbench/) plus in-memory
DD (880 KiB) or HD (1.76 MiB) DF0.adf..DF3.adf raw floppy disk images.
"""

from __future__ import annotations

import errno
import os
import posixpath
import socket
import stat
import struct
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

from proto_client import (
    HDR_STRUCT,
    HELLO_REQ_STRUCT,
    HELLO_RESP_STRUCT,
    PROTO,
    STATFS_STRUCT,
    Attr,
    decode_bytes,
    decode_str,
    encode_bytes,
    encode_str,
)


ERRNO_TO_STATUS = {
    errno.ENOENT: PROTO["AMIGAFS_ERR_NOENT"],
    errno.EACCES: PROTO["AMIGAFS_ERR_ACCES"],
    errno.EEXIST: PROTO["AMIGAFS_ERR_EXIST"],
    errno.ENOTDIR: PROTO["AMIGAFS_ERR_NOTDIR"],
    errno.EISDIR: PROTO["AMIGAFS_ERR_ISDIR"],
    errno.EINVAL: PROTO["AMIGAFS_ERR_INVAL"],
    errno.ENOSPC: PROTO["AMIGAFS_ERR_NOSPC"],
    errno.EROFS: PROTO["AMIGAFS_ERR_ROFS"],
    errno.ENOTEMPTY: PROTO["AMIGAFS_ERR_NOTEMPTY"],
    errno.EBUSY: PROTO["AMIGAFS_ERR_BUSY"],
    errno.ENOMEM: PROTO["AMIGAFS_ERR_NOMEM"],
    errno.EBADF: PROTO["AMIGAFS_ERR_BADF"],
    errno.EXDEV: PROTO["AMIGAFS_ERR_EXDEV"],
}


class MockAmigaServer:
    """In-process TCP mock of amigafsd speaking the exact v1 binary protocol."""

    def __init__(
        self,
        root_dir: Path,
        host: str = "127.0.0.1",
        port: int = 0,
        df0_present: bool = True,
        df1_present: bool = True,
        num_units: int = 2,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.host = host
        self.num_units = max(0, min(num_units, 4))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(4)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]

        self.disks: Dict[int, Optional[bytearray]] = {}
        self.disk_ro: Dict[int, bool] = {}
        for u in range(self.num_units):
            inserted = (df0_present if u == 0 else (df1_present if u == 1 else True))
            self.disks[u] = bytearray(PROTO["AMIGAFS_ADF_DD_DISK_SIZE"]) if inserted else None
            if self.disks[u] is not None:
                self.disks[u][0:4] = b"DOS" + bytes([u & 1])
            self.disk_ro[u] = False

        self.disk_read_ranges: list[Tuple[int, int, int]] = []  # (unit, offset, len)
        self.inhibit_events: list[Tuple[int, bool]] = []

        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._handles: Dict[int, Tuple[str, object, bool]] = {}
        self._next_hid = 1

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            try:
                csock, _addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            csock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                self._handle_client(csock)
            finally:
                self._close_all_handles()
                try:
                    csock.close()
                except OSError:
                    pass

    def _close_all_handles(self) -> None:
        for _hid, (kind, obj, writable) in list(self._handles.items()):
            if kind == "file":
                obj.close()  # type: ignore[attr-defined]
            elif kind == "disk" and writable:
                self.inhibit_events.append((int(obj), False))  # type: ignore[arg-type]
        self._handles.clear()

    def _recv_exact(self, csock: socket.socket, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            part = csock.recv(n - len(buf))
            if not part:
                return None
            buf.extend(part)
        return bytes(buf)

    def _handle_client(self, csock: socket.socket) -> None:
        while not self._stop.is_set():
            hdr = self._recv_exact(csock, PROTO["AMIGAFS_HEADER_LEN"])
            if hdr is None:
                return
            frame_len, op, _flags, req_id = HDR_STRUCT.unpack(hdr)
            body_len = frame_len - PROTO["AMIGAFS_INNER_HEADER_LEN"]
            body = self._recv_exact(csock, body_len) if body_len > 0 else b""
            if body is None:
                return
            status, resp_body = self._dispatch(op, body)
            out_hdr = HDR_STRUCT.pack(
                PROTO["AMIGAFS_INNER_HEADER_LEN"] + len(resp_body),
                status,
                0,
                req_id,
            )
            csock.sendall(out_hdr + resp_body)

    def _parse_virtual_disk(self, path: str) -> Optional[int]:
        low = path.lower()
        for u in range(self.num_units):
            if low == f"/df{u}.adf":
                return u
        return None

    def _resolve_local(self, path: str) -> Optional[Path]:
        norm = posixpath.normpath(path)
        if not norm.startswith("/") or ".." in norm.split("/"):
            return None
        rel = norm.lstrip("/")
        return self.root_dir / rel

    def _disk_attr(self, unit: int) -> Attr:
        disk = self.disks.get(unit)
        if disk is None:
            return Attr(
                type=PROTO["AMIGAFS_TYPE_RAW_DISK"],
                flags=PROTO["AMIGAFS_ATTR_VIRTUAL"]
                | PROTO["AMIGAFS_ATTR_NO_DISK"]
                | PROTO["AMIGAFS_ATTR_READONLY"],
                mode=0o444,
                size=0,
                mtime=PROTO["AMIGAFS_AMIGA_EPOCH_OFFSET"],
                blocks=0,
            )
        ro = self.disk_ro[unit]
        flags = PROTO["AMIGAFS_ATTR_VIRTUAL"] | (PROTO["AMIGAFS_ATTR_READONLY"] if ro else 0)
        return Attr(
            type=PROTO["AMIGAFS_TYPE_RAW_DISK"],
            flags=flags,
            mode=0o444 if ro else 0o664,
            size=len(disk),
            mtime=PROTO["AMIGAFS_AMIGA_EPOCH_OFFSET"],
            blocks=len(disk) // 512,
        )

    def _stat_to_attr(self, p: Path) -> Attr:
        st = p.stat()
        is_dir = stat.S_ISDIR(st.st_mode)
        return Attr(
            type=PROTO["AMIGAFS_TYPE_DIR"] if is_dir else PROTO["AMIGAFS_TYPE_FILE"],
            flags=0,
            mode=0o755 if is_dir else (st.st_mode & 0o777),
            size=0 if is_dir else st.st_size,
            mtime=int(st.st_mtime),
            blocks=0 if is_dir else (st.st_size + 511) // 512,
        )

    def _dispatch(self, op: int, body: bytes) -> Tuple[int, bytes]:
        try:
            if op == PROTO["AMIGAFS_OP_HELLO"]:
                magic, ver, chunk = HELLO_REQ_STRUCT.unpack_from(body, 0)
                if magic != PROTO["AMIGAFS_MAGIC"] or ver != PROTO["AMIGAFS_PROTO_VERSION"]:
                    return PROTO["AMIGAFS_ERR_PROTO"], b""
                neg = min(chunk or PROTO["AMIGAFS_MAX_CHUNK"], PROTO["AMIGAFS_MAX_CHUNK"])
                resp = HELLO_RESP_STRUCT.pack(
                    PROTO["AMIGAFS_MAGIC"],
                    PROTO["AMIGAFS_PROTO_VERSION"],
                    neg,
                    PROTO["AMIGAFS_CAP_RAW_ADF_RW"],
                ) + encode_str("mock-amigafsd 1.0")
                return PROTO["AMIGAFS_OK"], resp

            if op == PROTO["AMIGAFS_OP_PING"]:
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_GETATTR"]:
                path, _ = decode_str(body, 0)
                if path == "/":
                    return PROTO["AMIGAFS_OK"], Attr(
                        PROTO["AMIGAFS_TYPE_DIR"],
                        PROTO["AMIGAFS_ATTR_VIRTUAL"],
                        0o555,
                        0,
                        PROTO["AMIGAFS_AMIGA_EPOCH_OFFSET"],
                        0,
                    ).pack()
                unit = self._parse_virtual_disk(path)
                if unit is not None:
                    return PROTO["AMIGAFS_OK"], self._disk_attr(unit).pack()
                local = self._resolve_local(path)
                if local is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                return PROTO["AMIGAFS_OK"], self._stat_to_attr(local).pack()

            if op == PROTO["AMIGAFS_OP_READDIR"]:
                path, pos = decode_str(body, 0)
                (cursor,) = struct.unpack_from(">I", body, pos)
                items = []
                if path == "/":
                    for child in sorted(self.root_dir.iterdir()):
                        if child.is_dir():
                            items.append((child.name, self._stat_to_attr(child)))
                    for unit in range(self.num_units):
                        items.append((f"DF{unit}.adf", self._disk_attr(unit)))
                else:
                    local = self._resolve_local(path)
                    if local is None:
                        return PROTO["AMIGAFS_ERR_INVAL"], b""
                    if not local.is_dir():
                        return PROTO["AMIGAFS_ERR_NOTDIR"], b""
                    for child in sorted(local.iterdir()):
                        items.append((child.name, self._stat_to_attr(child)))

                out = bytearray()
                max_entries_bytes = PROTO["AMIGAFS_MAX_FRAME_LEN"] - PROTO["AMIGAFS_INNER_HEADER_LEN"] - 6
                count = 0
                next_cursor = 0
                for idx in range(cursor, len(items)):
                    name, attr = items[idx]
                    rec = attr.pack() + encode_str(name)
                    if len(out) + len(rec) > max_entries_bytes:
                        next_cursor = idx
                        break
                    out.extend(rec)
                    count += 1
                return PROTO["AMIGAFS_OK"], struct.pack(">IH", next_cursor, count) + bytes(out)

            if op == PROTO["AMIGAFS_OP_OPEN"]:
                path, pos = decode_str(body, 0)
                (flags,) = struct.unpack_from(">I", body, pos)
                acc = flags & PROTO["AMIGAFS_O_ACCMODE"]
                writable = acc in (PROTO["AMIGAFS_O_WRONLY"], PROTO["AMIGAFS_O_RDWR"])
                unit = self._parse_virtual_disk(path)
                if unit is not None:
                    if self.disks[unit] is None:
                        return PROTO["AMIGAFS_ERR_NOMEDIUM"], b""
                    if writable and self.disk_ro[unit]:
                        return PROTO["AMIGAFS_ERR_ROFS"], b""
                    if writable:
                        self.inhibit_events.append((unit, True))
                    hid = self._next_hid
                    self._next_hid += 1
                    self._handles[hid] = ("disk", unit, writable)
                    return PROTO["AMIGAFS_OK"], struct.pack(">I", hid) + self._disk_attr(unit).pack()

                local = self._resolve_local(path)
                if local is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                if local.exists() and local.is_dir():
                    return PROTO["AMIGAFS_ERR_ISDIR"], b""
                want_cr = bool(flags & PROTO["AMIGAFS_O_CREAT"])
                want_tr = bool(flags & PROTO["AMIGAFS_O_TRUNC"])
                want_ex = bool(flags & PROTO["AMIGAFS_O_EXCL"])
                if want_cr and want_ex and local.exists():
                    return PROTO["AMIGAFS_ERR_EXIST"], b""
                if not want_cr and not local.exists():
                    return PROTO["AMIGAFS_ERR_NOENT"], b""
                if want_tr:
                    fobj = open(local, "w+b")
                elif want_cr and not local.exists():
                    fobj = open(local, "w+b")
                elif writable:
                    fobj = open(local, "r+b")
                else:
                    fobj = open(local, "rb")
                hid = self._next_hid
                self._next_hid += 1
                self._handles[hid] = ("file", fobj, writable)
                return PROTO["AMIGAFS_OK"], struct.pack(">I", hid) + self._stat_to_attr(local).pack()

            if op == PROTO["AMIGAFS_OP_CLOSE"]:
                (hid,) = struct.unpack_from(">I", body, 0)
                entry = self._handles.pop(hid, None)
                if entry is None:
                    return PROTO["AMIGAFS_ERR_BADF"], b""
                kind, obj, writable = entry
                if kind == "file":
                    obj.close()  # type: ignore[attr-defined]
                elif kind == "disk" and writable:
                    self.inhibit_events.append((int(obj), False))  # type: ignore[arg-type]
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_READ"]:
                hid, offset, length = struct.unpack_from(">III", body, 0)
                entry = self._handles.get(hid)
                if entry is None:
                    return PROTO["AMIGAFS_ERR_BADF"], b""
                kind, obj, _w = entry
                length = min(length, PROTO["AMIGAFS_MAX_CHUNK"])
                if kind == "disk":
                    unit = int(obj)  # type: ignore[arg-type]
                    disk = self.disks[unit]
                    if disk is None:
                        return PROTO["AMIGAFS_ERR_NOMEDIUM"], b""
                    data = bytes(disk[offset : offset + length])
                    self.disk_read_ranges.append((unit, offset, len(data)))
                    return PROTO["AMIGAFS_OK"], encode_bytes(data)
                obj.seek(offset)  # type: ignore[attr-defined]
                data = obj.read(length)  # type: ignore[attr-defined]
                return PROTO["AMIGAFS_OK"], encode_bytes(data)

            if op == PROTO["AMIGAFS_OP_WRITE"]:
                hid, offset = struct.unpack_from(">II", body, 0)
                data, _ = decode_bytes(body, 8)
                entry = self._handles.get(hid)
                if entry is None:
                    return PROTO["AMIGAFS_ERR_BADF"], b""
                kind, obj, _w = entry
                if kind == "disk":
                    unit = int(obj)  # type: ignore[arg-type]
                    disk = self.disks[unit]
                    if disk is None:
                        return PROTO["AMIGAFS_ERR_NOMEDIUM"], b""
                    if self.disk_ro[unit]:
                        return PROTO["AMIGAFS_ERR_ROFS"], b""
                    if offset >= len(disk):
                        return PROTO["AMIGAFS_ERR_NOSPC"], b""
                    end = min(len(disk), offset + len(data))
                    disk[offset:end] = data[: end - offset]
                    return PROTO["AMIGAFS_OK"], struct.pack(">I", end - offset)
                obj.seek(offset)  # type: ignore[attr-defined]
                written = obj.write(data)  # type: ignore[attr-defined]
                return PROTO["AMIGAFS_OK"], struct.pack(">I", written)

            if op == PROTO["AMIGAFS_OP_FLUSH"]:
                (hid,) = struct.unpack_from(">I", body, 0)
                entry = self._handles.get(hid)
                if entry is None:
                    return PROTO["AMIGAFS_ERR_BADF"], b""
                kind, obj, _w = entry
                if kind == "file":
                    obj.flush()  # type: ignore[attr-defined]
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_TRUNCATE"]:
                path, pos = decode_str(body, 0)
                (size,) = struct.unpack_from(">I", body, pos)
                unit = self._parse_virtual_disk(path)
                if unit is not None:
                    disk = self.disks[unit]
                    if disk is None:
                        return PROTO["AMIGAFS_ERR_NOMEDIUM"], b""
                    if self.disk_ro[unit]:
                        return PROTO["AMIGAFS_ERR_ROFS"], b""
                    if size > len(disk):
                        return PROTO["AMIGAFS_ERR_NOSPC"], b""
                    return PROTO["AMIGAFS_OK"], b""
                local = self._resolve_local(path)
                if local is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                with open(local, "r+b") as fh:
                    fh.truncate(size)
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_MKDIR"]:
                path, _ = decode_str(body, 0)
                local = self._resolve_local(path)
                if local is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                local.mkdir()
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_UNLINK"]:
                path, _ = decode_str(body, 0)
                if self._parse_virtual_disk(path) is not None:
                    return PROTO["AMIGAFS_ERR_ROFS"], b""
                local = self._resolve_local(path)
                if local is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                local.unlink()
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_RMDIR"]:
                path, _ = decode_str(body, 0)
                local = self._resolve_local(path)
                if local is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                local.rmdir()
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_RENAME"]:
                old_p, pos = decode_str(body, 0)
                new_p, _ = decode_str(body, pos)
                old_l = self._resolve_local(old_p)
                new_l = self._resolve_local(new_p)
                if old_l is None or new_l is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                if not old_l.exists():
                    return PROTO["AMIGAFS_ERR_NOENT"], b""
                # Match real AmigaDOS Rename(): fails with EEXIST when target
                # already exists (unless it is a case-only rename of the same file).
                if new_l.exists() and old_p.lower() != new_p.lower():
                    return PROTO["AMIGAFS_ERR_EXIST"], b""
                old_l.rename(new_l)
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_SETATTR"]:
                path, pos = decode_str(body, 0)
                mask, mtime, mode, _pad, size = struct.unpack_from(">IIHHI", body, pos)
                unit = self._parse_virtual_disk(path)
                if unit is not None:
                    disk = self.disks[unit]
                    if disk is None:
                        return PROTO["AMIGAFS_ERR_NOMEDIUM"], b""
                    if (mask & PROTO["AMIGAFS_SETATTR_SIZE"]) and size > len(disk):
                        return PROTO["AMIGAFS_ERR_NOSPC"], b""
                    return PROTO["AMIGAFS_OK"], b""
                local = self._resolve_local(path)
                if local is None:
                    return PROTO["AMIGAFS_ERR_INVAL"], b""
                if mask & PROTO["AMIGAFS_SETATTR_SIZE"]:
                    with open(local, "r+b") as fh:
                        fh.truncate(size)
                if mask & PROTO["AMIGAFS_SETATTR_MTIME"]:
                    os.utime(local, (mtime, mtime))
                if mask & PROTO["AMIGAFS_SETATTR_MODE"]:
                    os.chmod(local, mode)
                return PROTO["AMIGAFS_OK"], b""

            if op == PROTO["AMIGAFS_OP_STATFS"]:
                return PROTO["AMIGAFS_OK"], STATFS_STRUCT.pack(512, 20480, 10240)

            return PROTO["AMIGAFS_ERR_NOSYS"], b""
        except OSError as exc:
            st = ERRNO_TO_STATUS.get(exc.errno or errno.EIO, PROTO["AMIGAFS_ERR_IO"])
            return st, b""


def main() -> int:
    import argparse
    import tempfile

    ap = argparse.ArgumentParser(description="Run local mock amigafsd server for testing")
    ap.add_argument("--root", help="Directory containing mock volume folders")
    ap.add_argument("--port", type=int, default=PROTO["AMIGAFS_DEFAULT_PORT"])
    args = ap.parse_args()

    tmp_ctx = None
    if args.root:
        root_path = Path(args.root)
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="amigafs_mock_")
        root_path = Path(tmp_ctx.name)
        (root_path / "RAM").mkdir()
        (root_path / "Workbench").mkdir()
        (root_path / "RAM" / "README.txt").write_text("Hello from mock Amiga!\n")

    srv = MockAmigaServer(root_path, port=args.port)
    srv.start()
    print(f"mock-amigafsd serving {root_path} on 127.0.0.1:{srv.port} (Ctrl-C to stop)")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
