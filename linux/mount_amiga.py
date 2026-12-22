#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
mount_amiga.py - Dolphin-friendly Linux FUSE bridge for AmigaOS (amigafsd).

Mounts a remote AmigaOS filesystem (mounted volumes + virtual DF0.adf..DF3.adf
raw floppy images) at ~/Amiga (or a custom mountpoint) over TCP using fusepy.

File-manager-friendly design:
  - READDIR returns full Attr records in a single RPC, primes the local
    metadata cache, and supplies DT_DIR/DT_REG stat info to FUSE so Dolphin
    avoids per-file getattr storms on slow links.
  - Parent-directory-backed negative lookups answer missing-file probes in
    any cached directory with zero RPCs, and desktop probes (.directory,
    .hidden, .Trash-*, .xdg-*, autorun.inf, .DS_Store) are fast-rejected.
  - Per-volume statfs caching eliminates constant status-bar free-space RPCs.
  - Lazy read-only open + bounded read-head LRU cache avoids repeated
    open/read/close round trips during Dolphin MIME sniffing and thumbnailing.
  - Kernel FUSE caching (entry_timeout, attr_timeout, negative_timeout,
    auto_cache) keeps repeated VFS lookups and reads inside the Linux kernel.
  - Exact offset/length reads & writes so MIME sniffing and thumbnailers only
    read a few kilobytes instead of downloading whole files or floppy images.
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import dataclass, field
import errno
import logging
import os
import posixpath
import signal
import stat
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from proto_client import (
    PROTO,
    AmigaClient,
    AmigaProtoError,
    Attr,
    posix_flags_to_proto,
)

try:
    from fuse import FUSE, FuseOSError, Operations
except ImportError:
    FUSE = None  # type: ignore[assignment]

    class FuseOSError(OSError):  # type: ignore[no-redef]
        def __init__(self, err: int) -> None:
            super().__init__(err, os.strerror(err))

    class Operations:  # type: ignore[no-redef]
        pass


log = logging.getLogger("mount_amiga")

# Desktop/file-manager probe names that rarely/never exist on Amiga volumes.
_PROBE_PREFIXES = (".Trash", ".directory", ".hidden", ".xdg-", "autorun.inf", ".DS_Store")

_READ_CACHE_MAX_ENTRIES = 256
_READ_CACHE_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB total client-side read-head cache


def _norm_path(path: str) -> str:
    if not path or path == "/":
        return "/"
    norm = posixpath.normpath(path)
    if not norm.startswith("/"):
        norm = "/" + norm
    return norm


def _parent_dir(path: str) -> str:
    norm = _norm_path(path)
    if norm == "/":
        return "/"
    return posixpath.dirname(norm) or "/"


def _volume_key(path: str) -> str:
    norm = _norm_path(path)
    if norm == "/":
        return "/"
    parts = norm.split("/")
    return f"/{parts[1]}" if len(parts) > 1 and parts[1] else "/"


@dataclass
class _OpenHandle:
    remote_handle: Optional[int]
    path: str
    writable: bool
    cached_attr: Optional[Attr] = None
    lock: threading.Lock = field(default_factory=threading.Lock)


class AmigaFS(Operations):
    """FUSE filesystem implementation backed by AmigaClient."""

    def __init__(
        self,
        client: AmigaClient,
        cache_ttl: float = 30.0,
        filter_root_probes: bool = True,
        read_cache: bool = True,
    ) -> None:
        self.client = client
        self.cache_ttl = max(0.0, cache_ttl)
        self.filter_root_probes = filter_root_probes
        self.read_cache_enabled = read_cache and self.cache_ttl > 0
        self.uid = os.getuid()
        self.gid = os.getgid()

        self._state_lock = threading.RLock()
        # path -> (expiry_monotonic, Optional[Attr]); None means cached ENOENT
        self._attr_cache: Dict[str, Tuple[float, Optional[Attr]]] = {}
        # dir_path -> (expiry_monotonic, List[(name, Attr)], Dict[lower_name, Attr])
        self._dir_cache: Dict[str, Tuple[float, List[Tuple[str, Attr]], Dict[str, Attr]]] = {}
        # volume_key -> (expiry_monotonic, statfs_dict)
        self._statfs_cache: Dict[str, Tuple[float, Dict[str, int]]] = {}
        # path -> (expiry_monotonic, file_size, file_mtime, head_bytes)
        self._read_cache: "OrderedDict[str, Tuple[float, int, int, bytes]]" = OrderedDict()
        self._read_cache_bytes = 0
        # local fh -> _OpenHandle
        self._handles: Dict[int, _OpenHandle] = {}
        self._next_fh = 1

    # --- Cache helpers ---

    def clear_caches(self) -> None:
        """Drop all cached metadata, directory listings, statfs, and read heads."""
        with self._state_lock:
            self._attr_cache.clear()
            self._dir_cache.clear()
            self._statfs_cache.clear()
            self._read_cache.clear()
            self._read_cache_bytes = 0

    def _cache_get_attr(self, path: str) -> Tuple[bool, Optional[Attr]]:
        if self.cache_ttl <= 0:
            return False, None
        now = time.monotonic()
        with self._state_lock:
            hit = self._attr_cache.get(path)
            if hit is not None:
                exp, attr = hit
                if now < exp:
                    return True, attr
                del self._attr_cache[path]
        return False, None

    def _cache_set_attr(self, path: str, attr: Optional[Attr], ttl: Optional[float] = None) -> None:
        eff_ttl = self.cache_ttl if ttl is None else ttl
        if eff_ttl <= 0:
            return
        exp = time.monotonic() + eff_ttl
        with self._state_lock:
            self._attr_cache[path] = (exp, attr)

    def _read_cache_evict(self, path: str) -> None:
        with self._state_lock:
            old = self._read_cache.pop(path, None)
            if old is not None:
                self._read_cache_bytes -= len(old[3])

    def _read_cache_get(
        self, path: str, expected_size: int, expected_mtime: int
    ) -> Optional[bytes]:
        if not self.read_cache_enabled:
            return None
        now = time.monotonic()
        with self._state_lock:
            entry = self._read_cache.get(path)
            if entry is None:
                return None
            exp, sz, mt, data = entry
            if now >= exp or sz != expected_size or mt != expected_mtime:
                del self._read_cache[path]
                self._read_cache_bytes -= len(data)
                return None
            self._read_cache.move_to_end(path)
            return data

    def _read_cache_put(self, path: str, file_size: int, file_mtime: int, data: bytes) -> None:
        if not self.read_cache_enabled or not data:
            return
        if len(data) > _READ_CACHE_MAX_BYTES // 4:
            return
        exp = time.monotonic() + self.cache_ttl
        with self._state_lock:
            old = self._read_cache.pop(path, None)
            if old is not None:
                self._read_cache_bytes -= len(old[3])
            # Keep the longer prefix if an equally fresh entry existed.
            if old is not None and old[1] == file_size and old[2] == file_mtime and len(old[3]) > len(data):
                data = old[3]
            self._read_cache[path] = (exp, file_size, file_mtime, data)
            self._read_cache_bytes += len(data)
            while (
                len(self._read_cache) > _READ_CACHE_MAX_ENTRIES
                or self._read_cache_bytes > _READ_CACHE_MAX_BYTES
            ):
                _k, evicted = self._read_cache.popitem(last=False)
                self._read_cache_bytes -= len(evicted[3])

    def _invalidate_attr_only(self, path: str) -> None:
        norm = _norm_path(path)
        with self._state_lock:
            self._attr_cache.pop(norm, None)
            self._read_cache_evict(norm)

    def _invalidate_statfs(self, path: str) -> None:
        vkey = _volume_key(path)
        with self._state_lock:
            self._statfs_cache.pop(vkey, None)
            self._statfs_cache.pop("/", None)

    def _invalidate_path(self, path: str) -> None:
        norm = _norm_path(path)
        parent = _parent_dir(norm)
        with self._state_lock:
            self._attr_cache.pop(norm, None)
            self._dir_cache.pop(norm, None)
            self._dir_cache.pop(parent, None)
            self._read_cache_evict(norm)
            self._invalidate_statfs(norm)

    def _invalidate_tree(self, prefix: str) -> None:
        norm = _norm_path(prefix)
        parent = _parent_dir(norm)
        with self._state_lock:
            self._dir_cache.pop(parent, None)
            self._invalidate_statfs(norm)
            for k in [k for k in self._attr_cache if k == norm or k.startswith(norm + "/")]:
                del self._attr_cache[k]
            for k in [k for k in self._dir_cache if k == norm or k.startswith(norm + "/")]:
                del self._dir_cache[k]
            for k in [k for k in self._read_cache if k == norm or k.startswith(norm + "/")]:
                self._read_cache_evict(k)

    def _is_desktop_probe(self, path: str) -> bool:
        if not self.filter_root_probes or path == "/":
            return False
        base = posixpath.basename(path)
        return any(base == p or base.startswith(p) for p in _PROBE_PREFIXES)

    def _alloc_fh(
        self,
        remote_handle: Optional[int],
        path: str,
        writable: bool,
        cached_attr: Optional[Attr] = None,
    ) -> int:
        with self._state_lock:
            fh = self._next_fh
            self._next_fh += 1
            self._handles[fh] = _OpenHandle(
                remote_handle=remote_handle,
                path=path,
                writable=writable,
                cached_attr=cached_attr,
            )
            return fh

    def _get_handle(self, fh: int) -> _OpenHandle:
        with self._state_lock:
            entry = self._handles.get(fh)
            if entry is None:
                raise FuseOSError(errno.EBADF)
            return entry

    # --- FUSE metadata operations ---

    def getattr(self, path: str, fh: Optional[int] = None) -> Dict[str, int]:
        norm = _norm_path(path)

        # Positive or negative direct cache hit first (so a real dotfile returned
        # by readdir is still accessible even when desktop probe filtering is on).
        hit, cached = self._cache_get_attr(norm)
        if hit:
            if cached is None:
                raise FuseOSError(errno.ENOENT)
            return cached.to_stat(self.uid, self.gid)

        # Fast-reject known desktop probe files in any directory without an RPC.
        if self._is_desktop_probe(norm):
            raise FuseOSError(errno.ENOENT)

        # If we have a fresh listing of the parent directory, answer lookups
        # (including case-insensitive matches and missing files) with zero RPCs.
        if norm != "/" and self.cache_ttl > 0:
            parent = _parent_dir(norm)
            now = time.monotonic()
            with self._state_lock:
                parent_hit = self._dir_cache.get(parent)
                if parent_hit is not None and now < parent_hit[0]:
                    base_lower = posixpath.basename(norm).lower()
                    child_attr = parent_hit[2].get(base_lower)
                    if child_attr is None:
                        raise FuseOSError(errno.ENOENT)
                    return child_attr.to_stat(self.uid, self.gid)

        try:
            attr = self.client.getattr(norm)
        except AmigaProtoError as exc:
            if exc.errno == errno.ENOENT:
                self._cache_set_attr(norm, None, ttl=min(self.cache_ttl, 10.0))
            raise FuseOSError(exc.errno) from exc

        self._cache_set_attr(norm, attr)
        return attr.to_stat(self.uid, self.gid)

    def _format_readdir(
        self, entries: List[Tuple[str, Attr]]
    ) -> List[Tuple[str, Dict[str, int], int]]:
        dir_stub = {"st_mode": stat.S_IFDIR | 0o755, "st_nlink": 2, "st_uid": self.uid, "st_gid": self.gid}
        out: List[Tuple[str, Dict[str, int], int]] = [
            (".", dir_stub, 0),
            ("..", dir_stub, 0),
        ]
        for name, attr in entries:
            out.append((name, attr.to_stat(self.uid, self.gid), 0))
        return out

    def readdir(self, path: str, fh: int) -> List[Tuple[str, Dict[str, int], int]]:
        norm = _norm_path(path)
        now = time.monotonic()

        if self.cache_ttl > 0:
            with self._state_lock:
                cached_dir = self._dir_cache.get(norm)
                if cached_dir is not None and now < cached_dir[0]:
                    return self._format_readdir(cached_dir[1])

        try:
            entries = self.client.readdir(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        exp = time.monotonic() + self.cache_ttl
        child_map: Dict[str, Attr] = {}
        with self._state_lock:
            for name, attr in entries:
                child_map[name.lower()] = attr
                if self.cache_ttl > 0:
                    child = f"/{name}" if norm == "/" else f"{norm}/{name}"
                    self._attr_cache[child] = (exp, attr)
            if self.cache_ttl > 0:
                self._dir_cache[norm] = (exp, list(entries), child_map)

        return self._format_readdir(entries)

    def statfs(self, path: str) -> Dict[str, int]:
        norm = _norm_path(path)
        vkey = _volume_key(norm)
        now = time.monotonic()

        if self.cache_ttl > 0:
            with self._state_lock:
                cached = self._statfs_cache.get(vkey)
                if cached is not None and now < cached[0]:
                    return dict(cached[1])

        try:
            bsize, total, free_b = self.client.statfs(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        res = {
            "f_bsize": bsize,
            "f_frsize": bsize,
            "f_blocks": total,
            "f_bfree": free_b,
            "f_bavail": free_b,
            "f_files": 65536,
            "f_ffree": 65536,
            "f_favail": 65536,
            "f_namemax": PROTO["AMIGAFS_MAX_NAME"] - 1,
        }
        if self.cache_ttl > 0:
            with self._state_lock:
                self._statfs_cache[vkey] = (time.monotonic() + self.cache_ttl, res)
        return dict(res)

    # --- Fast local xattr responses (prevents desktop/file-manager RPC storms) ---

    def getxattr(self, path: str, name: str, position: int = 0) -> bytes:
        raise FuseOSError(getattr(errno, "ENODATA", errno.ENOTSUP))

    def listxattr(self, path: str) -> List[str]:
        return []

    def setxattr(self, path: str, name: str, value: bytes, options: int, position: int = 0) -> int:
        raise FuseOSError(errno.ENOTSUP)

    def removexattr(self, path: str, name: str) -> int:
        raise FuseOSError(errno.ENOTSUP)

    # --- File I/O operations (offset/length reads & writes) ---

    def open(self, path: str, flags: int) -> int:
        norm = _norm_path(path)
        proto_flags = posix_flags_to_proto(flags)
        writable = (flags & os.O_ACCMODE) != os.O_RDONLY

        # Lazy open for cached read-only regular files: avoids remote OPEN+CLOSE
        # round trips when the kernel page cache or read-head cache serves the
        # read (very common during Dolphin MIME sniffing and thumbnailing).
        # Never defer raw floppy disks (DFx.adf) so ENOMEDIUM/change checks stay live.
        if (
            self.read_cache_enabled
            and not writable
            and not (flags & (os.O_CREAT | os.O_TRUNC | os.O_EXCL))
        ):
            hit, cached_attr = self._cache_get_attr(norm)
            if (
                hit
                and cached_attr is not None
                and not cached_attr.is_dir
                and not cached_attr.is_raw_disk
                and (cached_attr.mode & 0o444) != 0
            ):
                return self._alloc_fh(None, norm, False, cached_attr=cached_attr)

        try:
            remote_h, attr = self.client.open(norm, proto_flags)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        self._cache_set_attr(norm, attr)
        if flags & (os.O_CREAT | os.O_TRUNC):
            self._invalidate_path(norm)
        elif writable:
            self._read_cache_evict(norm)
        return self._alloc_fh(remote_h, norm, writable, cached_attr=attr)

    def create(self, path: str, mode: int, fi=None) -> int:
        norm = _norm_path(path)
        proto_flags = (
            PROTO["AMIGAFS_O_RDWR"]
            | PROTO["AMIGAFS_O_CREAT"]
            | PROTO["AMIGAFS_O_TRUNC"]
        )
        try:
            remote_h, attr = self.client.open(norm, proto_flags)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        self._invalidate_path(norm)
        self._cache_set_attr(norm, attr)
        return self._alloc_fh(remote_h, norm, True, cached_attr=attr)

    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        handle = self._get_handle(fh)
        if size <= 0:
            return b""

        with handle.lock:
            attr = handle.cached_attr
            if (
                not handle.writable
                and attr is not None
                and not attr.is_raw_disk
                and self.read_cache_enabled
            ):
                if offset >= attr.size:
                    return b""
                cached_head = self._read_cache_get(handle.path, attr.size, attr.mtime)
                if cached_head is not None:
                    need_end = min(attr.size, offset + size)
                    if need_end <= len(cached_head):
                        return cached_head[offset:need_end]

            if handle.remote_handle is None:
                try:
                    remote_h, fresh_attr = self.client.open(handle.path, PROTO["AMIGAFS_O_RDONLY"])
                except AmigaProtoError as exc:
                    raise FuseOSError(exc.errno) from exc
                handle.remote_handle = remote_h
                handle.cached_attr = fresh_attr
                self._cache_set_attr(handle.path, fresh_attr)
                attr = fresh_attr

            try:
                data = self.client.read(handle.remote_handle, offset, size)
            except AmigaProtoError as exc:
                raise FuseOSError(exc.errno) from exc

            if (
                offset == 0
                and not handle.writable
                and attr is not None
                and not attr.is_raw_disk
                and data
            ):
                self._read_cache_put(handle.path, attr.size, attr.mtime, data)

            return data

    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        handle = self._get_handle(fh)
        with handle.lock:
            if handle.remote_handle is None:
                raise FuseOSError(errno.EBADF)
            try:
                written = self.client.write(handle.remote_handle, offset, data)
            except AmigaProtoError as exc:
                raise FuseOSError(exc.errno) from exc
            # Invalidate only this file's attr/read cache during chunked writes;
            # keep parent directory listing intact to avoid readdir churn mid-copy.
            self._invalidate_attr_only(handle.path)
            return written

    def flush(self, path: str, fh: int) -> int:
        handle = self._get_handle(fh)
        with handle.lock:
            if handle.writable and handle.remote_handle is not None:
                try:
                    self.client.flush(handle.remote_handle)
                except AmigaProtoError as exc:
                    raise FuseOSError(exc.errno) from exc
        return 0

    def fsync(self, path: str, datasync: int, fh: int) -> int:
        return self.flush(path, fh)

    def release(self, path: str, fh: int) -> int:
        with self._state_lock:
            handle = self._handles.pop(fh, None)
        if handle is None:
            return 0
        with handle.lock:
            remote_h = handle.remote_handle
            handle.remote_handle = None
        if remote_h is not None:
            try:
                self.client.close_handle(remote_h)
            except AmigaProtoError as exc:
                log.warning("close_handle(%s) failed: %s", handle.path, exc)
        if handle.writable:
            self._invalidate_attr_only(handle.path)
            self._invalidate_statfs(handle.path)
            # Closing a written DFx.adf uninhibits the drive, so Workbench
            # may mount a new volume at root; refresh root soon.
            if _parent_dir(handle.path) == "/":
                with self._state_lock:
                    self._dir_cache.pop("/", None)
        return 0

    # --- Namespace & attribute mutation ---

    def truncate(self, path: str, length: int, fh: Optional[int] = None) -> int:
        norm = _norm_path(path)
        try:
            self.client.truncate(norm, length)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_attr_only(norm)
        self._invalidate_statfs(norm)
        return 0

    def mkdir(self, path: str, mode: int) -> int:
        norm = _norm_path(path)
        try:
            self.client.mkdir(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_path(norm)
        return 0

    def unlink(self, path: str) -> int:
        norm = _norm_path(path)
        try:
            self.client.unlink(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_path(norm)
        return 0

    def rmdir(self, path: str) -> int:
        norm = _norm_path(path)
        try:
            self.client.rmdir(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_tree(norm)
        return 0

    def rename(self, old: str, new: str) -> int:
        old_n = _norm_path(old)
        new_n = _norm_path(new)
        try:
            self.client.rename(old_n, new_n)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_tree(old_n)
        self._invalidate_tree(new_n)
        return 0

    def utimens(self, path: str, times=None) -> int:
        norm = _norm_path(path)
        mtime = int(time.time()) if times is None else int(times[1])
        try:
            self.client.setattr(norm, mtime=mtime)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_attr_only(norm)
        return 0

    def chmod(self, path: str, mode: int) -> int:
        norm = _norm_path(path)
        try:
            self.client.setattr(norm, mode=mode & 0o777)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_attr_only(norm)
        return 0

    def chown(self, path: str, uid: int, gid: int) -> int:
        # AmigaOS has no POSIX uid/gid; succeed cleanly so cp -a / Dolphin don't warn.
        return 0

    def destroy(self, path: str) -> None:
        with self._state_lock:
            pending = list(self._handles.values())
            self._handles.clear()
        for handle in pending:
            if handle.remote_handle is not None:
                try:
                    self.client.close_handle(handle.remote_handle)
                except Exception:
                    pass
        self.client.disconnect()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Mount an Amiga running amigafsd via FUSE (Dolphin-friendly)."
    )
    p.add_argument("host", help="IP address or hostname of the Amiga")
    p.add_argument(
        "mountpoint",
        nargs="?",
        default=os.path.expanduser("~/Amiga"),
        help="Local mount directory (default: ~/Amiga)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=PROTO["AMIGAFS_DEFAULT_PORT"],
        help=f"TCP port on Amiga (default: {PROTO['AMIGAFS_DEFAULT_PORT']})",
    )
    p.add_argument(
        "--cache-ttl",
        type=float,
        default=30.0,
        help="Metadata, directory, statfs & kernel FUSE cache TTL in seconds (default: 30.0)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="TCP socket timeout in seconds (default: 15.0)",
    )
    p.add_argument(
        "--no-filter-probes",
        action="store_true",
        help="Do not fast-reject desktop probe dotfiles (.directory, .hidden, .Trash-*)",
    )
    p.add_argument(
        "--no-read-cache",
        action="store_true",
        help="Disable lazy read-only open and client-side read-head cache",
    )
    p.add_argument(
        "--subtype",
        default="sshfs",
        help=(
            "FUSE mount subtype (default: 'sshfs' so KDE/Dolphin classifies the mount "
            "as slow/remote network storage; pass '' or 'amigafs' to override)"
        ),
    )
    p.add_argument(
        "--foreground",
        "-f",
        action="store_true",
        help="Stay in foreground (default runs foreground with Ctrl-C unmount)",
    )
    p.add_argument(
        "--background",
        "-b",
        action="store_true",
        help="Daemonize into background after mounting",
    )
    p.add_argument(
        "--debug",
        "-d",
        action="store_true",
        help="Enable verbose FUSE and client debug logging",
    )
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if FUSE is None:
        print(
            "Error: 'fusepy' is not installed.\n"
            "Install it with:\n"
            "  python3 -m venv .venv && .venv/bin/pip install -r linux/requirements.txt\n"
            "  # or: pip install --user fusepy",
            file=sys.stderr,
        )
        return 1

    mountpoint = os.path.abspath(os.path.expanduser(args.mountpoint))
    os.makedirs(mountpoint, exist_ok=True)

    client = AmigaClient(args.host, port=args.port, timeout=args.timeout)
    try:
        client.connect()
    except OSError as exc:
        print(
            f"Error: could not connect to amigafsd at {args.host}:{args.port}: {exc}",
            file=sys.stderr,
        )
        return 1

    log.info(
        "Connected to %s (%s:%d, max_chunk=%d bytes, cache_ttl=%.1fs)",
        client.server_name,
        args.host,
        args.port,
        client.max_chunk,
        args.cache_ttl,
    )
    log.info(
        "Mounting Amiga filesystem at %s (Ctrl-C or `fusermount -u %s` to unmount; "
        "`kill -USR1 %d` flushes metadata caches)",
        mountpoint,
        mountpoint,
        os.getpid(),
    )

    fs = AmigaFS(
        client,
        cache_ttl=args.cache_ttl,
        filter_root_probes=not args.no_filter_probes,
        read_cache=not args.no_read_cache,
    )

    def _handle_sigusr1(_signum, _frame) -> None:
        fs.clear_caches()
        log.info("Cleared all amigafs metadata and read caches (SIGUSR1)")

    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, _handle_sigusr1)

    foreground = not args.background
    ttl = max(0.0, args.cache_ttl)
    fuse_opts = {
        "foreground": foreground,
        "nothreads": False,
        "fsname": f"amigafs@{args.host}",
        "max_read": client.max_chunk,
        "big_writes": True,
        "entry_timeout": ttl,
        "attr_timeout": ttl,
        "negative_timeout": min(ttl, 30.0),
        "debug": args.debug,
    }
    if args.subtype:
        fuse_opts["subtype"] = args.subtype
    if ttl > 0:
        fuse_opts["auto_cache"] = True
        fuse_opts["ac_attr_timeout"] = ttl

    try:
        FUSE(fs, mountpoint, **fuse_opts)
    except KeyboardInterrupt:
        pass
    finally:
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
