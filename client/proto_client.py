# SPDX-License-Identifier: GPL-3.0-or-later
"""
proto_client.py - Binary RPC client for amigafs.

Parses protocol constants directly from protocol/amigafs_proto.h so the
AmigaOS C server and cross-platform Python FUSE client (Linux & macOS)
always share a single source of truth.
"""

from __future__ import annotations

import errno
import os
import re
import socket
import stat
import struct
import sys
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Load shared constants from protocol/amigafs_proto.h
# ---------------------------------------------------------------------------

def _default_proto_header() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass_hdr = Path(getattr(sys, "_MEIPASS")) / "protocol" / "amigafs_proto.h"
        if meipass_hdr.is_file():
            return meipass_hdr
    return Path(__file__).resolve().parent.parent / "protocol" / "amigafs_proto.h"


_PROTO_HEADER = _default_proto_header()
_DEFINE_RE = re.compile(
    r"^\s*#define\s+(AMIGAFS_[A-Z0-9_]+)\s+(0x[0-9A-Fa-f]+|\d+)(?:UL|U|L)?\b"
)


def load_protocol_constants(header_path: Path = _PROTO_HEADER) -> Dict[str, int]:
    """Parse #define AMIGAFS_* integer constants from the shared C header."""
    constants: Dict[str, int] = {}
    with open(header_path, "r", encoding="utf-8") as fh:
        for line in fh:
            m = _DEFINE_RE.match(line)
            if m:
                name, raw_val = m.group(1), m.group(2)
                constants[name] = int(raw_val, 0)
    if not constants:
        raise RuntimeError(f"No AMIGAFS_* constants found in {header_path}")
    return constants


PROTO = load_protocol_constants()

# Expose constants at module level for clean imports
globals().update(PROTO)

# Wire struct formats (big-endian / network byte order)
HDR_STRUCT = struct.Struct(">IHHI")        # frame_len, op_or_status, flags, req_id (12 B)
ATTR_STRUCT = struct.Struct(">BBHIIII")    # type, flags, mode, size, mtime, blocks, reserved (20 B)
HELLO_REQ_STRUCT = struct.Struct(">IHH")   # magic, version, max_chunk
HELLO_RESP_STRUCT = struct.Struct(">IHHI") # magic, version, max_chunk, caps
STATFS_STRUCT = struct.Struct(">III")      # block_size, total_blocks, free_blocks

assert HDR_STRUCT.size == PROTO["AMIGAFS_HEADER_LEN"]
assert ATTR_STRUCT.size == PROTO["AMIGAFS_ATTR_LEN"]

# Map protocol status codes to POSIX errno values
STATUS_TO_ERRNO: Dict[int, int] = {
    PROTO["AMIGAFS_ERR_IO"]: errno.EIO,
    PROTO["AMIGAFS_ERR_NOENT"]: errno.ENOENT,
    PROTO["AMIGAFS_ERR_ACCES"]: errno.EACCES,
    PROTO["AMIGAFS_ERR_EXIST"]: errno.EEXIST,
    PROTO["AMIGAFS_ERR_NOTDIR"]: errno.ENOTDIR,
    PROTO["AMIGAFS_ERR_ISDIR"]: errno.EISDIR,
    PROTO["AMIGAFS_ERR_INVAL"]: errno.EINVAL,
    PROTO["AMIGAFS_ERR_NOSPC"]: errno.ENOSPC,
    PROTO["AMIGAFS_ERR_ROFS"]: errno.EROFS,
    PROTO["AMIGAFS_ERR_NOTEMPTY"]: errno.ENOTEMPTY,
    PROTO["AMIGAFS_ERR_BUSY"]: errno.EBUSY,
    PROTO["AMIGAFS_ERR_NOMEM"]: errno.ENOMEM,
    PROTO["AMIGAFS_ERR_BADF"]: errno.EBADF,
    PROTO["AMIGAFS_ERR_NOMEDIUM"]: getattr(errno, "ENOMEDIUM", errno.ENODEV),
    PROTO["AMIGAFS_ERR_EXDEV"]: errno.EXDEV,
    PROTO["AMIGAFS_ERR_NOSYS"]: errno.ENOSYS,
    PROTO["AMIGAFS_ERR_PROTO"]: errno.EPROTO,
}


class AmigaProtoError(OSError):
    """Protocol or remote AmigaOS error mapped to POSIX errno."""

    def __init__(self, err_no: int, status: int, msg: str = "") -> None:
        self.status = status
        super().__init__(err_no, msg or os.strerror(err_no))


@dataclass(frozen=True)
class Attr:
    type: int
    flags: int
    mode: int
    size: int
    mtime: int
    blocks: int
    reserved: int = 0

    def pack(self) -> bytes:
        return ATTR_STRUCT.pack(
            self.type,
            self.flags,
            self.mode,
            self.size,
            self.mtime,
            self.blocks,
            self.reserved,
        )

    @classmethod
    def unpack_from(cls, buf: bytes, offset: int = 0) -> Tuple["Attr", int]:
        if offset + ATTR_STRUCT.size > len(buf):
            raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Truncated Attr")
        vals = ATTR_STRUCT.unpack_from(buf, offset)
        return cls(*vals), offset + ATTR_STRUCT.size

    @property
    def is_dir(self) -> bool:
        return self.type == PROTO["AMIGAFS_TYPE_DIR"]

    @property
    def is_raw_disk(self) -> bool:
        return self.type == PROTO["AMIGAFS_TYPE_RAW_DISK"]

    def to_stat(self, uid: int, gid: int) -> Dict[str, int]:
        if self.is_dir:
            st_mode = stat.S_IFDIR | (self.mode & 0o777)
            nlink = 2
        else:
            st_mode = stat.S_IFREG | (self.mode & 0o777)
            nlink = 1
        st = {
            "st_mode": st_mode,
            "st_nlink": nlink,
            "st_size": self.size,
            "st_mtime": self.mtime,
            "st_atime": self.mtime,
            "st_ctime": self.mtime,
            "st_blocks": self.blocks,
            "st_blksize": 512,
            "st_uid": uid,
            "st_gid": gid,
        }
        if sys.platform == "darwin":
            st["st_birthtime"] = self.mtime
        return st


# ---------------------------------------------------------------------------
# Wire encoding / decoding helpers
# ---------------------------------------------------------------------------

def encode_str(s: str) -> bytes:
    # Normalize NFD (macOS Finder/HFS+/APFS) to NFC so accented Latin-1
    # characters (e.g. "Café") encode losslessly for AmigaOS.
    normalized = unicodedata.normalize("NFC", s)
    raw = normalized.encode("latin-1", errors="replace")
    if len(raw) > 0xFFFF:
        raise AmigaProtoError(errno.ENAMETOOLONG, PROTO["AMIGAFS_ERR_INVAL"], "String too long")
    return struct.pack(">H", len(raw)) + raw


def decode_str(buf: bytes, offset: int = 0) -> Tuple[str, int]:
    if offset + 2 > len(buf):
        raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Truncated string length")
    (slen,) = struct.unpack_from(">H", buf, offset)
    offset += 2
    if offset + slen > len(buf):
        raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Truncated string body")
    s = buf[offset : offset + slen].decode("latin-1")
    return s, offset + slen


def encode_bytes(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def decode_bytes(buf: bytes, offset: int = 0) -> Tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Truncated bytes length")
    (blen,) = struct.unpack_from(">I", buf, offset)
    offset += 4
    if offset + blen > len(buf):
        raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Truncated bytes body")
    return buf[offset : offset + blen], offset + blen


def posix_flags_to_proto(flags: int) -> int:
    """Convert POSIX os.O_* open flags to AMIGAFS_O_* wire flags."""
    acc = flags & os.O_ACCMODE
    if acc == os.O_WRONLY:
        out = PROTO["AMIGAFS_O_WRONLY"]
    elif acc == os.O_RDWR:
        out = PROTO["AMIGAFS_O_RDWR"]
    else:
        out = PROTO["AMIGAFS_O_RDONLY"]

    if flags & os.O_CREAT:
        out |= PROTO["AMIGAFS_O_CREAT"]
    if flags & os.O_TRUNC:
        out |= PROTO["AMIGAFS_O_TRUNC"]
    if flags & os.O_EXCL:
        out |= PROTO["AMIGAFS_O_EXCL"]
    return out


# ---------------------------------------------------------------------------
# Thread-safe TCP RPC client
# ---------------------------------------------------------------------------

class AmigaClient:
    """Persistent, thread-safe TCP RPC client for amigafsd."""

    def __init__(
        self,
        host: str,
        port: int = PROTO["AMIGAFS_DEFAULT_PORT"],
        timeout: float = 15.0,
        max_chunk: int = PROTO["AMIGAFS_MAX_CHUNK"],
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.requested_chunk = min(max_chunk, PROTO["AMIGAFS_MAX_CHUNK"])
        self.max_chunk = self.requested_chunk
        self.server_caps = 0
        self.server_name = ""

        self._lock = threading.RLock()
        self._sock: Optional[socket.socket] = None
        self._req_id = 0

    def connect(self) -> None:
        with self._lock:
            self._close_locked()
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self._sock = sock
            try:
                self._hello_locked()
            except Exception:
                self._close_locked()
                raise

    def disconnect(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        chunks = bytearray()
        while len(chunks) < n:
            part = self._sock.recv(n - len(chunks))
            if not part:
                raise ConnectionError("Amiga server closed connection")
            chunks.extend(part)
        return bytes(chunks)

    def _rpc_locked(self, op: int, body: bytes = b"") -> bytes:
        if self._sock is None:
            self.connect()
        assert self._sock is not None

        self._req_id = (self._req_id + 1) & 0xFFFFFFFF
        if self._req_id == 0:
            self._req_id = 1
        req_id = self._req_id

        frame_len = PROTO["AMIGAFS_INNER_HEADER_LEN"] + len(body)
        if frame_len > PROTO["AMIGAFS_MAX_FRAME_LEN"]:
            raise AmigaProtoError(errno.EMSGSIZE, PROTO["AMIGAFS_ERR_INVAL"], "Request frame too large")

        header = HDR_STRUCT.pack(frame_len, op, 0, req_id)
        self._sock.sendall(header + body)

        resp_hdr = self._recv_exact(PROTO["AMIGAFS_HEADER_LEN"])
        r_len, status, _flags, r_id = HDR_STRUCT.unpack(resp_hdr)
        if r_len < PROTO["AMIGAFS_INNER_HEADER_LEN"] or r_len > PROTO["AMIGAFS_MAX_FRAME_LEN"]:
            raise ConnectionError(f"Invalid response frame length {r_len}")

        resp_body_len = r_len - PROTO["AMIGAFS_INNER_HEADER_LEN"]
        resp_body = self._recv_exact(resp_body_len) if resp_body_len else b""

        if r_id != req_id:
            raise ConnectionError(f"Mismatched req_id: expected {req_id}, got {r_id}")

        if status != PROTO["AMIGAFS_OK"]:
            err_no = STATUS_TO_ERRNO.get(status, errno.EIO)
            raise AmigaProtoError(err_no, status)

        return resp_body

    def _call(self, op: int, body: bytes = b"", retry_on_disconnect: bool = False) -> bytes:
        with self._lock:
            for attempt in range(2 if retry_on_disconnect else 1):
                try:
                    return self._rpc_locked(op, body)
                except (OSError, ConnectionError) as exc:
                    if isinstance(exc, AmigaProtoError):
                        raise
                    self._close_locked()
                    if attempt == 0 and retry_on_disconnect:
                        try:
                            self.connect()
                            continue
                        except OSError:
                            pass
                    raise AmigaProtoError(errno.EIO, PROTO["AMIGAFS_ERR_IO"], str(exc)) from exc
        raise AmigaProtoError(errno.EIO, PROTO["AMIGAFS_ERR_IO"])

    def _hello_locked(self) -> None:
        req = HELLO_REQ_STRUCT.pack(
            PROTO["AMIGAFS_MAGIC"],
            PROTO["AMIGAFS_PROTO_VERSION"],
            self.requested_chunk,
        )
        resp = self._rpc_locked(PROTO["AMIGAFS_OP_HELLO"], req)
        if len(resp) < HELLO_RESP_STRUCT.size:
            raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Short HELLO reply")
        magic, ver, neg_chunk, caps = HELLO_RESP_STRUCT.unpack_from(resp, 0)
        if magic != PROTO["AMIGAFS_MAGIC"] or ver != PROTO["AMIGAFS_PROTO_VERSION"]:
            raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Protocol version mismatch")
        name, _ = decode_str(resp, HELLO_RESP_STRUCT.size)
        self.max_chunk = max(512, min(neg_chunk, PROTO["AMIGAFS_MAX_CHUNK"]))
        self.server_caps = caps
        self.server_name = name

    # --- High-level RPC methods ---

    def ping(self) -> None:
        self._call(PROTO["AMIGAFS_OP_PING"], retry_on_disconnect=True)

    def getattr(self, path: str) -> Attr:
        resp = self._call(PROTO["AMIGAFS_OP_GETATTR"], encode_str(path), retry_on_disconnect=True)
        attr, _ = Attr.unpack_from(resp, 0)
        return attr

    def readdir(self, path: str) -> List[Tuple[str, Attr]]:
        entries: List[Tuple[str, Attr]] = []
        cursor = 0
        seen_cursors = set()
        while True:
            req = encode_str(path) + struct.pack(">I", cursor)
            resp = self._call(
                PROTO["AMIGAFS_OP_READDIR"],
                req,
                retry_on_disconnect=(cursor == 0),
            )
            if len(resp) < 6:
                raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Short READDIR reply")
            next_cursor, count = struct.unpack_from(">IH", resp, 0)
            pos = 6
            for _ in range(count):
                attr, pos = Attr.unpack_from(resp, pos)
                name, pos = decode_str(resp, pos)
                entries.append((name, attr))
            if next_cursor == 0:
                break
            if next_cursor in seen_cursors:
                raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "READDIR cursor loop")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return entries

    def open(self, path: str, open_flags: int) -> Tuple[int, Attr]:
        req = encode_str(path) + struct.pack(">I", open_flags)
        resp = self._call(PROTO["AMIGAFS_OP_OPEN"], req)
        if len(resp) < 4 + ATTR_STRUCT.size:
            raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Short OPEN reply")
        (handle,) = struct.unpack_from(">I", resp, 0)
        attr, _ = Attr.unpack_from(resp, 4)
        return handle, attr

    def close_handle(self, handle: int) -> None:
        self._call(PROTO["AMIGAFS_OP_CLOSE"], struct.pack(">I", handle))

    def read(self, handle: int, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        out = bytearray()
        cur_off = offset
        remaining = length
        while remaining > 0:
            chunk = min(remaining, self.max_chunk)
            req = struct.pack(">III", handle, cur_off, chunk)
            resp = self._call(PROTO["AMIGAFS_OP_READ"], req)
            data, _ = decode_bytes(resp, 0)
            if not data:
                break
            out.extend(data)
            cur_off += len(data)
            remaining -= len(data)
            if len(data) < chunk:
                break
        return bytes(out)

    def write(self, handle: int, offset: int, data: bytes) -> int:
        if not data:
            return 0
        total_written = 0
        cur_off = offset
        view = memoryview(data)
        while total_written < len(data):
            chunk = bytes(view[total_written : total_written + self.max_chunk])
            req = struct.pack(">II", handle, cur_off) + encode_bytes(chunk)
            resp = self._call(PROTO["AMIGAFS_OP_WRITE"], req)
            if len(resp) < 4:
                raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Short WRITE reply")
            (written,) = struct.unpack_from(">I", resp, 0)
            total_written += written
            cur_off += written
            if written < len(chunk):
                break
        return total_written

    def flush(self, handle: int) -> None:
        self._call(PROTO["AMIGAFS_OP_FLUSH"], struct.pack(">I", handle))

    def truncate(self, path: str, length: int) -> None:
        req = encode_str(path) + struct.pack(">I", length)
        self._call(PROTO["AMIGAFS_OP_TRUNCATE"], req)

    def mkdir(self, path: str) -> None:
        self._call(PROTO["AMIGAFS_OP_MKDIR"], encode_str(path))

    def unlink(self, path: str) -> None:
        self._call(PROTO["AMIGAFS_OP_UNLINK"], encode_str(path))

    def rmdir(self, path: str) -> None:
        self._call(PROTO["AMIGAFS_OP_RMDIR"], encode_str(path))

    def rename(self, old_path: str, new_path: str) -> None:
        self._call(PROTO["AMIGAFS_OP_RENAME"], encode_str(old_path) + encode_str(new_path))

    def setattr(
        self,
        path: str,
        *,
        mtime: Optional[int] = None,
        mode: Optional[int] = None,
        size: Optional[int] = None,
    ) -> None:
        mask = 0
        m_val = 0
        mode_val = 0
        size_val = 0
        if mtime is not None:
            mask |= PROTO["AMIGAFS_SETATTR_MTIME"]
            m_val = max(0, int(mtime))
        if mode is not None:
            mask |= PROTO["AMIGAFS_SETATTR_MODE"]
            mode_val = int(mode) & 0o777
        if size is not None:
            mask |= PROTO["AMIGAFS_SETATTR_SIZE"]
            size_val = max(0, int(size))
        if mask == 0:
            return
        req = encode_str(path) + struct.pack(">IIHHI", mask, m_val, mode_val, 0, size_val)
        self._call(PROTO["AMIGAFS_OP_SETATTR"], req)

    def statfs(self, path: str = "/") -> Tuple[int, int, int]:
        resp = self._call(PROTO["AMIGAFS_OP_STATFS"], encode_str(path), retry_on_disconnect=True)
        if len(resp) < STATFS_STRUCT.size:
            raise AmigaProtoError(errno.EPROTO, PROTO["AMIGAFS_ERR_PROTO"], "Short STATFS reply")
        return STATFS_STRUCT.unpack_from(resp, 0)
