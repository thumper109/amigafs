#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
mount_amiga.py - Dolphin-friendly Linux FUSE bridge for AmigaOS (amigafsd).

Mounts a remote AmigaOS filesystem (mounted volumes + virtual DF0.adf..DF3.adf
raw floppy images) at ~/Amiga (or a custom mountpoint) over TCP using fusepy.

File-manager-friendly design:
  - READDIR returns full Attr records in a single RPC and primes the local
    metadata cache, avoiding per-file getattr storms on low-bandwidth links.
  - Short-TTL negative cache + instant ENOENT for desktop probe files at root
    (.directory, .Trash-*, .xdg-volume-info, autorun.inf, etc.).
  - Zero-RPC local ENODATA for extended attribute probes (getxattr/listxattr).
  - Exact offset/length reads & writes so MIME sniffing and thumbnailers only
    read a few kilobytes instead of downloading whole files or floppy images.
"""

from __future__ import annotations

import argparse
import errno
import logging
import os
import posixpath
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

# Desktop/file-manager probe names that can never exist at the Amiga virtual root.
_ROOT_PROBE_PREFIXES = (".Trash", ".directory", ".hidden", ".xdg-", "autorun.inf", ".DS_Store")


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


class AmigaFS(Operations):
    """FUSE filesystem implementation backed by AmigaClient."""

    def __init__(
        self,
        client: AmigaClient,
        cache_ttl: float = 3.0,
        filter_root_probes: bool = True,
    ) -> None:
        self.client = client
        self.cache_ttl = max(0.0, cache_ttl)
        self.filter_root_probes = filter_root_probes
        self.uid = os.getuid()
        self.gid = os.getgid()

        self._state_lock = threading.RLock()
        # path -> (expiry_monotonic, Optional[Attr]); None means cached ENOENT
        self._attr_cache: Dict[str, Tuple[float, Optional[Attr]]] = {}
        # dir_path -> (expiry_monotonic, List[str] child names)
        self._dir_cache: Dict[str, Tuple[float, List[str]]] = {}
        # local fh -> (remote_handle, path, writable)
        self._handles: Dict[int, Tuple[int, str, bool]] = {}
        self._next_fh = 1

    # --- Cache helpers ---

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

    def _invalidate_path(self, path: str) -> None:
        norm = _norm_path(path)
        parent = _parent_dir(norm)
        with self._state_lock:
            self._attr_cache.pop(norm, None)
            self._dir_cache.pop(norm, None)
            self._dir_cache.pop(parent, None)

    def _invalidate_tree(self, prefix: str) -> None:
        norm = _norm_path(prefix)
        parent = _parent_dir(norm)
        with self._state_lock:
            self._dir_cache.pop(parent, None)
            for k in [k for k in self._attr_cache if k == norm or k.startswith(norm + "/")]:
                del self._attr_cache[k]
            for k in [k for k in self._dir_cache if k == norm or k.startswith(norm + "/")]:
                del self._dir_cache[k]

    def _is_root_probe(self, path: str) -> bool:
        if not self.filter_root_probes:
            return False
        if _parent_dir(path) != "/":
            return False
        base = posixpath.basename(path)
        return any(base == p or base.startswith(p) for p in _ROOT_PROBE_PREFIXES)

    def _alloc_fh(self, remote_handle: int, path: str, writable: bool) -> int:
        with self._state_lock:
            fh = self._next_fh
            self._next_fh += 1
            self._handles[fh] = (remote_handle, path, writable)
            return fh

    def _get_handle(self, fh: int) -> Tuple[int, str, bool]:
        with self._state_lock:
            entry = self._handles.get(fh)
            if entry is None:
                raise FuseOSError(errno.EBADF)
            return entry

    # --- FUSE metadata operations ---

    def getattr(self, path: str, fh: Optional[int] = None) -> Dict[str, int]:
        norm = _norm_path(path)

        if self._is_root_probe(norm):
            raise FuseOSError(errno.ENOENT)

        hit, cached = self._cache_get_attr(norm)
        if hit:
            if cached is None:
                raise FuseOSError(errno.ENOENT)
            return cached.to_stat(self.uid, self.gid)

        # If we already have a fresh root listing, reject unknown root entries locally.
        if norm != "/" and _parent_dir(norm) == "/" and self.cache_ttl > 0:
            now = time.monotonic()
            with self._state_lock:
                root_hit = self._dir_cache.get("/")
                if root_hit is not None and now < root_hit[0]:
                    base_lower = posixpath.basename(norm).lower()
                    if all(name.lower() != base_lower for name in root_hit[1]):
                        raise FuseOSError(errno.ENOENT)

        try:
            attr = self.client.getattr(norm)
        except AmigaProtoError as exc:
            if exc.errno == errno.ENOENT:
                self._cache_set_attr(norm, None, ttl=min(self.cache_ttl, 2.0))
            raise FuseOSError(exc.errno) from exc

        self._cache_set_attr(norm, attr)
        return attr.to_stat(self.uid, self.gid)

    def readdir(self, path: str, fh: int) -> List[str]:
        norm = _norm_path(path)
        now = time.monotonic()

        if self.cache_ttl > 0:
            with self._state_lock:
                cached_dir = self._dir_cache.get(norm)
                if cached_dir is not None and now < cached_dir[0]:
                    return [".", ".."] + list(cached_dir[1])

        try:
            entries = self.client.readdir(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        names: List[str] = []
        exp = time.monotonic() + self.cache_ttl
        with self._state_lock:
            for name, attr in entries:
                names.append(name)
                if self.cache_ttl > 0:
                    child = f"/{name}" if norm == "/" else f"{norm}/{name}"
                    self._attr_cache[child] = (exp, attr)
            if self.cache_ttl > 0:
                self._dir_cache[norm] = (exp, list(names))

        return [".", ".."] + names

    def statfs(self, path: str) -> Dict[str, int]:
        norm = _norm_path(path)
        try:
            bsize, total, free_b = self.client.statfs(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        return {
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
        try:
            remote_h, attr = self.client.open(norm, proto_flags)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        self._cache_set_attr(norm, attr)
        if flags & (os.O_CREAT | os.O_TRUNC):
            self._invalidate_path(norm)
        return self._alloc_fh(remote_h, norm, writable)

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
        return self._alloc_fh(remote_h, norm, True)

    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        remote_h, _p, _w = self._get_handle(fh)
        try:
            return self.client.read(remote_h, offset, size)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        remote_h, norm, _w = self._get_handle(fh)
        try:
            written = self.client.write(remote_h, offset, data)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_path(norm)
        return written

    def flush(self, path: str, fh: int) -> int:
        remote_h, _p, writable = self._get_handle(fh)
        if writable:
            try:
                self.client.flush(remote_h)
            except AmigaProtoError as exc:
                raise FuseOSError(exc.errno) from exc
        return 0

    def fsync(self, path: str, datasync: int, fh: int) -> int:
        return self.flush(path, fh)

    def release(self, path: str, fh: int) -> int:
        with self._state_lock:
            entry = self._handles.pop(fh, None)
        if entry is None:
            return 0
        remote_h, norm, writable = entry
        try:
            self.client.close_handle(remote_h)
        except AmigaProtoError as exc:
            log.warning("close_handle(%s) failed: %s", norm, exc)
        finally:
            if writable:
                self._invalidate_path(norm)
                # Closing a written DFx.adf uninhibits the drive, so Workbench
                # may mount a new volume at root; refresh root soon.
                if _parent_dir(norm) == "/":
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
        self._invalidate_path(norm)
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
        self._invalidate_path(norm)
        return 0

    def chmod(self, path: str, mode: int) -> int:
        norm = _norm_path(path)
        try:
            self.client.setattr(norm, mode=mode & 0o777)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_path(norm)
        return 0

    def chown(self, path: str, uid: int, gid: int) -> int:
        # AmigaOS has no POSIX uid/gid; succeed cleanly so cp -a / Dolphin don't warn.
        return 0

    def destroy(self, path: str) -> None:
        with self._state_lock:
            pending = list(self._handles.values())
            self._handles.clear()
        for remote_h, _p, _w in pending:
            try:
                self.client.close_handle(remote_h)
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
        default=3.0,
        help="Metadata & directory cache TTL in seconds (default: 3.0)",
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
        help="Do not fast-reject desktop probe dotfiles (.directory, .Trash-*) at root",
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
        "Connected to %s (%s:%d, max_chunk=%d bytes)",
        client.server_name,
        args.host,
        args.port,
        client.max_chunk,
    )
    log.info("Mounting Amiga filesystem at %s (Ctrl-C or `fusermount -u %s` to unmount)", mountpoint, mountpoint)

    fs = AmigaFS(
        client,
        cache_ttl=args.cache_ttl,
        filter_root_probes=not args.no_filter_probes,
    )

    foreground = not args.background
    fuse_opts = {
        "foreground": foreground,
        "nothreads": False,
        "fsname": f"amigafs@{args.host}",
        "max_read": client.max_chunk,
        "big_writes": True,
        "debug": args.debug,
    }

    try:
        FUSE(fs, mountpoint, **fuse_opts)
    except KeyboardInterrupt:
        pass
    finally:
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
