#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
mount_amiga.py - Cross-platform (Linux & macOS) FUSE bridge for AmigaOS (amigafsd).

Mounts a remote AmigaOS filesystem (mounted volumes + virtual DF0.adf..DF3.adf
raw floppy images) at ~/Amiga (or a custom mountpoint) over TCP using fusepy
(libfuse on Linux; macFUSE or kext-less FUSE-T on macOS).

File-manager-friendly design (Dolphin, Nautilus, Thunar, macOS Finder):
  - READDIR returns full Attr records in a single RPC, primes the local
    metadata cache, and supplies DT_DIR/DT_REG stat info to FUSE so file
    managers avoid per-file getattr storms on slow links.
  - Parent-directory-backed negative lookups answer missing-file probes in
    any cached directory with zero RPCs, and desktop/Finder probes
    (.directory, .hidden, .Trash-*, .xdg-*, autorun.inf, .DS_Store, ._*,
    .Spotlight-V100, .fseventsd, .TemporaryItems, Icon\\r, etc.) are
    fast-rejected.
  - Per-volume statfs caching eliminates constant status-bar free-space RPCs.
  - Lazy read-only open + bounded read-head LRU cache avoids repeated
    open/read/close round trips during MIME sniffing, QuickLook, and
    thumbnailing.
  - Kernel FUSE caching (entry_timeout, attr_timeout, negative_timeout,
    auto_cache on Linux/macFUSE) and macOS Finder suppression
    (noappledouble + noapplexattr on macFUSE; noappledouble + nonamedattr
    on FUSE-T) keep metadata traffic minimal.
  - NFC Unicode normalization maps macOS NFD paths cleanly onto AmigaOS
    Latin-1 filenames.
  - Exact offset/length reads & writes so MIME sniffing and thumbnailers only
    read a few kilobytes instead of downloading whole files or floppy images.
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
import ctypes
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
import unicodedata
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from proto_client import (
    PROTO,
    AmigaClient,
    AmigaProtoError,
    Attr,
    posix_flags_to_proto,
)


class FuseOSError(OSError):
    """Fallback FuseOSError used before fusepy is loaded (e.g. unit tests)."""

    def __init__(self, err: int) -> None:
        super().__init__(err, os.strerror(err))


log = logging.getLogger("mount_amiga")

# Desktop/file-manager probe names that rarely/never exist on Amiga volumes.
_PROBE_PREFIXES = (
    # Linux / freedesktop.org / KDE / Windows
    ".Trash",
    ".directory",
    ".hidden",
    ".xdg-",
    "autorun.inf",
    # macOS Finder / Spotlight / QuickLook / AppleDouble
    "._",
    ".DS_Store",
    ".Spotlight-V100",
    ".fseventsd",
    ".TemporaryItems",
    ".VolumeIcon.icns",
    ".DocumentRevisions-V100",
    ".metadata_never_index",
    ".ql_disable",
    ".com.apple.timemachine",
    ".PKInstallSandboxManager",
    "Backups.backupdb",
    "mach_kernel",
    "Icon\r",
)

# macOS getxattr(2) expects ENOATTR; Linux expects ENODATA.
_XATTR_MISSING_ERRNO = (
    getattr(errno, "ENOATTR", errno.ENOTSUP)
    if sys.platform == "darwin"
    else getattr(errno, "ENODATA", errno.ENOTSUP)
)

_MACFUSE_CANDIDATE_LIBS = (
    "/usr/local/lib/libfuse.2.dylib",
    "/usr/local/lib/libfuse.dylib",
    "/usr/local/lib/libosxfuse.2.dylib",
    "/opt/homebrew/lib/libfuse.2.dylib",
    "/opt/homebrew/lib/libfuse.dylib",
)

_FUSET_CANDIDATE_LIBS = (
    "/usr/local/lib/libfuse-t.dylib",
    "/opt/homebrew/lib/libfuse-t.dylib",
    "/Library/Application Support/fuse-t/lib/libfuse-t.dylib",
    "/Library/Frameworks/fuse-t.framework/fuse-t",
)

_READ_CACHE_MAX_ENTRIES = 256
_READ_CACHE_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB total client-side read-head cache


def _norm_path(path: str) -> str:
    if not path or path == "/":
        return "/"
    # Normalize NFD (macOS Finder) to NFC so cache keys match Amiga Latin-1 names.
    norm = posixpath.normpath(unicodedata.normalize("NFC", path))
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


def _is_fuset_path(path: str, realpath: Callable[[str], str] = os.path.realpath) -> bool:
    try:
        resolved = realpath(path)
    except OSError:
        resolved = path
    return "fuse-t" in resolved.lower() or "fuse-t" in path.lower()


def detect_macos_fuse_library(
    backend: str = "auto",
    env: Optional[Mapping[str, str]] = None,
    exists: Callable[[str], bool] = os.path.exists,
    realpath: Callable[[str], str] = os.path.realpath,
) -> Tuple[Optional[str], str]:
    """Locate macFUSE or FUSE-T dynamic library on macOS.

    Returns (library_path_or_None, resolved_backend_name).
    Respects an explicit FUSE_LIBRARY_PATH environment variable if set.
    """
    env_map = os.environ if env is None else env
    env_lib = env_map.get("FUSE_LIBRARY_PATH")
    if env_lib:
        detected = "fuse-t" if _is_fuset_path(env_lib, realpath) else "macfuse"
        eff_backend = detected if backend == "auto" else backend
        return env_lib, eff_backend

    if backend == "fuse-t":
        for cand in _FUSET_CANDIDATE_LIBS:
            if exists(cand):
                return cand, "fuse-t"
        # Also support users who symlinked libfuse.2.dylib -> libfuse-t.dylib.
        for cand in _MACFUSE_CANDIDATE_LIBS:
            if exists(cand) and _is_fuset_path(cand, realpath):
                return cand, "fuse-t"
        return None, "fuse-t"

    if backend in ("macfuse", "macfuse-fskit"):
        for cand in _MACFUSE_CANDIDATE_LIBS:
            if exists(cand) and not _is_fuset_path(cand, realpath):
                return cand, backend
        return None, backend

    # auto: prefer kext-less FUSE-T if installed, then fall back to macFUSE
    # (also accurately classifying a libfuse.2.dylib symlinked to libfuse-t.dylib).
    for cand in _FUSET_CANDIDATE_LIBS:
        if exists(cand):
            return cand, "fuse-t"
    for cand in _MACFUSE_CANDIDATE_LIBS:
        if exists(cand):
            detected = "fuse-t" if _is_fuset_path(cand, realpath) else "macfuse"
            return cand, detected
    return None, "macfuse"


def build_fuse_options(
    host: str,
    max_chunk: int,
    cache_ttl: float,
    timeout: float,
    foreground: bool,
    debug: bool,
    subtype: Optional[str] = None,
    volname: Optional[str] = None,
    platform: str = sys.platform,
    backend: str = "libfuse",
) -> Dict[str, Any]:
    """Build platform- and backend-specific mount options for fusepy.FUSE."""
    ttl = max(0.0, cache_ttl)
    opts: Dict[str, Any] = {
        "foreground": foreground,
        "nothreads": False,
        "fsname": f"amigafs@{host}",
        "debug": debug,
    }

    if platform == "darwin":
        opts["volname"] = volname if volname else "Amiga"
        if backend == "fuse-t":
            # FUSE-T exposes an NFSv4/SMB loopback mount and accepts a focused
            # set of mount options; avoid macFUSE-only options that it rejects.
            opts["noappledouble"] = True
            opts["nonamedattr"] = True
            if ttl <= 0:
                opts["noattrcache"] = True
            if subtype:
                opts["subtype"] = subtype
        else:
            # macFUSE (kext or macFUSE 5+ FSKit) supports Finder suppression,
            # deferred permissions, and kernel caching. Leaving 'local' unset
            # marks the mount as remote network storage so Spotlight skips
            # background indexing.
            # Use single-threaded loop on macFUSE to avoid macFUSE 5.3.3+
            # deferred-mount fork-in-threaded-process warnings (amigafsd RPCs
            # are already serialized on a single TCP connection).
            opts["nothreads"] = True
            if backend == "macfuse-fskit":
                opts["backend"] = "fskit"
            opts["noappledouble"] = True
            opts["noapplexattr"] = True
            opts["defer_permissions"] = True
            opts["daemon_timeout"] = max(60, int(timeout * 4))
            opts["max_read"] = max_chunk
            opts["big_writes"] = True
            opts["entry_timeout"] = ttl
            opts["attr_timeout"] = ttl
            opts["negative_timeout"] = min(ttl, 30.0)
            if ttl > 0:
                opts["auto_cache"] = True
                opts["ac_attr_timeout"] = ttl
            if subtype:
                opts["subtype"] = subtype
    else:
        # Linux libfuse
        opts["max_read"] = max_chunk
        opts["big_writes"] = True
        opts["entry_timeout"] = ttl
        opts["attr_timeout"] = ttl
        opts["negative_timeout"] = min(ttl, 30.0)
        eff_subtype = "sshfs" if subtype is None else subtype
        if eff_subtype:
            opts["subtype"] = eff_subtype
        if ttl > 0:
            opts["auto_cache"] = True
            opts["ac_attr_timeout"] = ttl

    return opts


class _DarwinStatVFS(ctypes.Structure):
    """Correct 64-bit macOS <sys/statvfs.h> layout (fsblkcnt_t/fsfilcnt_t are uint32)."""

    _fields_ = [
        ("f_bsize", ctypes.c_ulong),
        ("f_frsize", ctypes.c_ulong),
        ("f_blocks", ctypes.c_uint32),
        ("f_bfree", ctypes.c_uint32),
        ("f_bavail", ctypes.c_uint32),
        ("f_files", ctypes.c_uint32),
        ("f_ffree", ctypes.c_uint32),
        ("f_favail", ctypes.c_uint32),
        ("f_fsid", ctypes.c_ulong),
        ("f_flag", ctypes.c_ulong),
        ("f_namemax", ctypes.c_ulong),
    ]


def _patch_fusepy_for_darwin(fuse_mod: Any, backend: str) -> None:
    """Work around two fusepy 3.0.1 ABI bugs on macOS / macFUSE 5+:

    1. fusepy defines c_fsblkcnt_t/c_fsfilcnt_t as c_ulong (8 bytes) on Darwin
       instead of uint32 (4 bytes), shifting statvfs fields so f_bfree/f_bavail
       read as 0 and Finder refuses to copy files ("not enough space").
    2. fusepy's fuse_operations ends at ioctl and omits macFUSE's Apple-specific
       tail callbacks (setcrtime, setchgtime, setbkuptime, chflags). Under
       macFUSE 5+ FSKit, missing setcrtime returns -ENOSYS and fails open(O_CREAT).
    """
    if getattr(fuse_mod, "_amigafs_darwin_patched", False):
        return

    # 1. Fix Darwin statvfs ABI layout
    if ctypes.sizeof(fuse_mod.c_statvfs) != ctypes.sizeof(_DarwinStatVFS):
        def _darwin_statfs(self, path, buf):
            stv = ctypes.cast(buf, ctypes.POINTER(_DarwinStatVFS)).contents
            attrs = self.operations("statfs", path.decode(self.encoding))
            for key, val in attrs.items():
                if hasattr(stv, key):
                    setattr(stv, key, val)
            return 0

        fuse_mod.FUSE.statfs = _darwin_statfs

    # 2. Extend fuse_operations with macFUSE Apple callbacks (for macFUSE 5+ FSKit)
    field_names = {f[0] for f in fuse_mod.fuse_operations._fields_}
    if backend in ("macfuse", "macfuse-fskit") and "setcrtime" not in field_names:
        timespec_ptr = ctypes.POINTER(fuse_mod.c_timespec)
        settime_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, timespec_ptr)
        chflags_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)

        class _DarwinFuseOperations(ctypes.Structure):
            _fields_ = list(fuse_mod.fuse_operations._fields_) + [
                ("poll", ctypes.c_voidp),
                ("write_buf", ctypes.c_voidp),
                ("read_buf", ctypes.c_voidp),
                ("flock", ctypes.c_voidp),
                ("fallocate", ctypes.c_voidp),
                # __APPLE__ macFUSE extensions (matches <fuse/fuse.h>)
                ("reserved00", ctypes.c_voidp),
                ("monitor", ctypes.c_voidp),
                ("renamex", ctypes.c_voidp),
                ("statfs_x", ctypes.c_voidp),
                ("setvolname", ctypes.c_voidp),
                ("exchange", ctypes.c_voidp),
                ("getxtimes", ctypes.c_voidp),
                ("setbkuptime", settime_t),
                ("setchgtime", settime_t),
                ("setcrtime", settime_t),
                ("chflags", chflags_t),
                ("setattr_x", ctypes.c_voidp),
                ("fsetattr_x", ctypes.c_voidp),
            ]

        fuse_mod.fuse_operations = _DarwinFuseOperations
        fuse_mod.FUSE.setbkuptime = lambda self, path, tv: 0
        fuse_mod.FUSE.setchgtime = lambda self, path, tv: 0
        fuse_mod.FUSE.setcrtime = lambda self, path, tv: 0
        fuse_mod.FUSE.chflags = lambda self, path, flags: 0

    fuse_mod._amigafs_darwin_patched = True


def load_fuse(
    backend: str = "auto",
    platform: str = sys.platform,
) -> Tuple[Any, Any, str, Optional[str]]:
    """Configure FUSE_LIBRARY_PATH (on macOS) and import fusepy lazily.

    Returns (FUSE_cls, Operations_cls, resolved_backend, lib_path).
    Updates module-level FuseOSError to fuse.FuseOSError once loaded.
    """
    global FuseOSError

    lib_path: Optional[str] = None
    resolved_backend = "libfuse"

    if platform == "darwin":
        lib_path, resolved_backend = detect_macos_fuse_library(backend=backend)
        if lib_path and not os.environ.get("FUSE_LIBRARY_PATH"):
            os.environ["FUSE_LIBRARY_PATH"] = lib_path
        elif not lib_path and backend in ("macfuse", "macfuse-fskit", "fuse-t"):
            raise OSError(f"Could not locate {backend} dynamic library on macOS")

    import fuse as _fuse  # type: ignore[import-not-found]

    if platform == "darwin":
        _patch_fusepy_for_darwin(_fuse, resolved_backend)

    FuseOSError = _fuse.FuseOSError
    return _fuse.FUSE, _fuse.Operations, resolved_backend, lib_path


@dataclass
class _OpenHandle:
    remote_handle: Optional[int]
    path: str
    writable: bool
    cached_attr: Optional[Attr] = None
    lock: threading.Lock = field(default_factory=threading.Lock)


class AmigaFS:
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
        # Lowercased paths matching _PROBE_PREFIXES that were explicitly created
        # (e.g. /RAM/.TemporaryItems during macOS NSDocument atomic saves).
        self._created_probes: set[str] = set()

    # --- Cache helpers ---

    def clear_caches(self) -> None:
        """Drop all cached metadata, directory listings, statfs, and read heads."""
        with self._state_lock:
            self._attr_cache.clear()
            self._dir_cache.clear()
            self._statfs_cache.clear()
            self._read_cache.clear()
            self._read_cache_bytes = 0
            self._created_probes.clear()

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

    def _is_probe_name(self, path: str) -> bool:
        if path == "/":
            return False
        base = posixpath.basename(path)
        return any(base == p or base.startswith(p) for p in _PROBE_PREFIXES)

    def _is_desktop_probe(self, path: str) -> bool:
        if not self.filter_root_probes or not self._is_probe_name(path):
            return False
        with self._state_lock:
            if path.lower() in self._created_probes:
                return False
        return True

    def _track_created_probe(self, path: str) -> None:
        if self._is_probe_name(path):
            with self._state_lock:
                self._created_probes.add(path.lower())

    def _untrack_created_probe(self, path: str) -> None:
        low = path.lower()
        with self._state_lock:
            self._created_probes.discard(low)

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

        # Fast-reject known desktop/Finder probe files in any directory without an RPC.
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
                norm_name = unicodedata.normalize("NFC", name)
                child_map[norm_name.lower()] = attr
                if self.cache_ttl > 0:
                    child = f"/{norm_name}" if norm == "/" else f"{norm}/{norm_name}"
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

    # --- Fast local xattr responses (prevents desktop/Finder RPC storms) ---

    def getxattr(self, path: str, name: str, position: int = 0) -> bytes:
        raise FuseOSError(_XATTR_MISSING_ERRNO)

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
        # read (very common during Dolphin/Finder MIME sniffing, QuickLook, and
        # O_EVTONLY watches). Never defer raw floppy disks (DFx.adf) so
        # ENOMEDIUM/change checks stay live.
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
            if flags & os.O_CREAT:
                self._track_created_probe(norm)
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
        self._track_created_probe(norm)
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
        self._track_created_probe(norm)
        return 0

    def unlink(self, path: str) -> int:
        norm = _norm_path(path)
        try:
            self.client.unlink(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_path(norm)
        self._untrack_created_probe(norm)
        return 0

    def rmdir(self, path: str) -> int:
        norm = _norm_path(path)
        try:
            self.client.rmdir(norm)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc
        self._invalidate_tree(norm)
        self._untrack_created_probe(norm)
        return 0

    def _rename_overwrite(self, old_n: str, new_n: str) -> None:
        """Emulate POSIX overwrite-on-rename safely on AmigaOS.

        AmigaDOS Rename() fails with EEXIST when the destination already exists,
        breaking atomic saves in macOS NSDocument apps (CotEditor, TextEdit),
        Vim, and `mv`. Uses a 2-phase backup swap with a short sibling name
        (< 30 chars for classic OFS/FFS) so the original file is restored if
        the second rename fails.
        """
        if _volume_key(old_n).lower() != _volume_key(new_n).lower():
            raise FuseOSError(errno.EXDEV)

        try:
            old_attr = self.client.getattr(old_n)
            new_attr = self.client.getattr(new_n)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        if old_attr.is_raw_disk or new_attr.is_raw_disk:
            raise FuseOSError(errno.EROFS)
        if old_attr.is_dir and not new_attr.is_dir:
            raise FuseOSError(errno.ENOTDIR)
        if not old_attr.is_dir and new_attr.is_dir:
            raise FuseOSError(errno.EISDIR)
        if new_attr.is_dir:
            try:
                if self.client.readdir(new_n):
                    raise FuseOSError(errno.ENOTEMPTY)
            except AmigaProtoError as exc:
                raise FuseOSError(exc.errno) from exc

        parent = _parent_dir(new_n)
        backup_name = f".amfs_{os.urandom(3).hex()}"
        backup_path = f"/{backup_name}" if parent == "/" else f"{parent}/{backup_name}"

        try:
            self.client.rename(new_n, backup_path)
        except AmigaProtoError as exc:
            raise FuseOSError(exc.errno) from exc

        try:
            self.client.rename(old_n, new_n)
        except AmigaProtoError as exc:
            # Restore original target so the user's file is never lost.
            try:
                self.client.rename(backup_path, new_n)
            except AmigaProtoError as restore_exc:
                log.error(
                    "Failed to restore rename backup %s -> %s: %s",
                    backup_path,
                    new_n,
                    restore_exc,
                )
            raise FuseOSError(exc.errno) from exc

        try:
            if new_attr.is_dir:
                self.client.rmdir(backup_path)
            else:
                self.client.unlink(backup_path)
        except AmigaProtoError as exc:
            log.warning("Failed to remove temporary rename backup %s: %s", backup_path, exc)

    def rename(self, old: str, new: str) -> int:
        old_n = _norm_path(old)
        new_n = _norm_path(new)
        if old_n == new_n:
            return 0
        try:
            self.client.rename(old_n, new_n)
        except AmigaProtoError as exc:
            if exc.errno != errno.EEXIST or old_n.lower() == new_n.lower():
                raise FuseOSError(exc.errno) from exc
            self._rename_overwrite(old_n, new_n)
        self._invalidate_tree(old_n)
        self._invalidate_tree(new_n)
        self._untrack_created_probe(old_n)
        self._track_created_probe(new_n)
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
        # AmigaOS has no POSIX uid/gid; succeed cleanly so cp -a / Dolphin / Finder don't warn.
        return 0

    # macOS macFUSE Apple-specific metadata hooks (required as no-ops for macFUSE 5+ FSKit)
    def setcrtime(self, path: str, tv: Any = None) -> int:
        return 0

    def setchgtime(self, path: str, tv: Any = None) -> int:
        return 0

    def setbkuptime(self, path: str, tv: Any = None) -> int:
        return 0

    def chflags(self, path: str, flags: int = 0) -> int:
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
        description="Mount an Amiga running amigafsd via FUSE (Linux & macOS)."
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
        help="Do not fast-reject desktop/Finder probe dotfiles (.directory, .DS_Store, ._*, etc.)",
    )
    p.add_argument(
        "--no-read-cache",
        action="store_true",
        help="Disable lazy read-only open and client-side read-head cache",
    )
    p.add_argument(
        "--subtype",
        default=None,
        help=(
            "FUSE mount subtype (Linux default: 'sshfs' so KDE/Dolphin classifies the "
            "mount as slow/remote storage; pass '' or 'amigafs' to override; omitted "
            "by default on macOS in favor of --volname)"
        ),
    )
    p.add_argument(
        "--volname",
        default=None,
        help="Volume name displayed in macOS Finder (macOS only; default: 'Amiga')",
    )
    p.add_argument(
        "--fuse-backend",
        choices=("auto", "macfuse", "macfuse-fskit", "fuse-t"),
        default="auto",
        help=(
            "FUSE library backend on macOS: auto (default), macfuse, "
            "macfuse-fskit (macFUSE 5+ user-space FSKit), or fuse-t"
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


def _print_fuse_install_help(exc: BaseException, backend: str) -> None:
    if isinstance(exc, ImportError):
        print(
            "Error: 'fusepy' is not installed.\n"
            "Install it with:\n"
            "  python3 -m venv .venv && .venv/bin/pip install -r client/requirements.txt\n"
            "  # or: pip install --user fusepy",
            file=sys.stderr,
        )
        return

    if sys.platform == "darwin":
        print(
            f"Error: could not load macOS FUSE library ({exc}).\n"
            "Install either FUSE-T (no kernel extension required):\n"
            "  brew tap macos-fuse-t/homebrew-cask && brew install fuse-t\n"
            "or macFUSE:\n"
            "  brew install --cask macfuse\n"
            "Or point FUSE_LIBRARY_PATH to your libfuse / libfuse-t dylib.",
            file=sys.stderr,
        )
    else:
        print(
            f"Error: could not load system libfuse ({exc}).\n"
            "Install libfuse2 (e.g. 'sudo apt install libfuse2' or 'sudo dnf install fuse-libs').",
            file=sys.stderr,
        )


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        fuse_cls, operations_cls, fuse_backend, lib_path = load_fuse(args.fuse_backend)
    except (ImportError, OSError) as exc:
        _print_fuse_install_help(exc, args.fuse_backend)
        return 1

    mountpoint = os.path.abspath(os.path.expanduser(args.mountpoint))
    try:
        os.makedirs(mountpoint, exist_ok=True)
    except OSError as exc:
        hint = (
            f" (if a stale mount exists, try: umount {mountpoint})"
            if sys.platform == "darwin"
            else f" (if a stale mount exists, try: fusermount -u {mountpoint})"
        )
        print(
            f"Error: could not prepare mountpoint {mountpoint}: {exc}{hint}",
            file=sys.stderr,
        )
        return 1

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
        "Connected to %s (%s:%d, max_chunk=%d bytes, cache_ttl=%.1fs, backend=%s%s)",
        client.server_name,
        args.host,
        args.port,
        client.max_chunk,
        args.cache_ttl,
        fuse_backend,
        f" [{lib_path}]" if lib_path else "",
    )
    unmount_cmd = (
        f"umount {mountpoint}" if sys.platform == "darwin" else f"fusermount -u {mountpoint}"
    )
    log.info(
        "Mounting Amiga filesystem at %s (Ctrl-C or `%s` to unmount; "
        "`kill -USR1 %d` flushes metadata caches)",
        mountpoint,
        unmount_cmd,
        os.getpid(),
    )

    class _MountedAmigaFS(AmigaFS, operations_cls):
        pass

    fs = _MountedAmigaFS(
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

    fuse_opts = build_fuse_options(
        host=args.host,
        max_chunk=client.max_chunk,
        cache_ttl=args.cache_ttl,
        timeout=args.timeout,
        foreground=not args.background,
        debug=args.debug,
        subtype=args.subtype,
        volname=args.volname,
        platform=sys.platform,
        backend=fuse_backend,
    )

    try:
        fuse_cls(fs, mountpoint, **fuse_opts)
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError) as exc:
        print(f"Error: FUSE mount failed at {mountpoint}: {exc}", file=sys.stderr)
        if sys.platform == "darwin" and fuse_backend == "macfuse":
            print(
                "Hint: On Apple Silicon / modern macOS, macFUSE's kernel backend requires "
                "approval in System Settings -> Privacy & Security. Alternatively, use "
                "macFUSE 5+'s user-space FSKit backend (--fuse-backend macfuse-fskit) or "
                "FUSE-T (--fuse-backend fuse-t).",
                file=sys.stderr,
            )
        elif sys.platform == "darwin" and fuse_backend == "macfuse-fskit":
            print(
                "Hint: Ensure macFUSE 5+ is installed and enabled in "
                "System Settings -> General -> Login Items & Extensions -> File System Extensions.",
                file=sys.stderr,
            )
        return 1
    finally:
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
