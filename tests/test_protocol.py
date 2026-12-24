# SPDX-License-Identifier: GPL-3.0-or-later
"""
Automated tests for the amigafs binary RPC protocol, client, and FUSE layer
(covering both Linux libfuse and macOS macFUSE / FUSE-T).
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "client"))

from mock_server import MockAmigaServer  # noqa: E402
from mount_amiga import (  # noqa: E402
    AmigaFS,
    FuseOSError,
    _DarwinStatVFS,
    build_fuse_options,
    detect_macos_fuse_library,
    parse_args,
)
from proto_client import (  # noqa: E402
    PROTO,
    AmigaClient,
    AmigaProtoError,
    Attr,
    decode_str,
    encode_str,
    load_protocol_constants,
)


class ProtocolHeaderTests(unittest.TestCase):
    def test_constants_parsed_from_c_header(self) -> None:
        consts = load_protocol_constants(ROOT / "protocol" / "amigafs_proto.h")
        self.assertEqual(consts["AMIGAFS_MAGIC"], 0x414D4653)
        self.assertEqual(consts["AMIGAFS_PROTO_VERSION"], 1)
        self.assertEqual(consts["AMIGAFS_ADF_DD_DISK_SIZE"], 901120)
        self.assertEqual(consts["AMIGAFS_ADF_DD_TRACK_SIZE"], 5632)
        self.assertEqual(consts["AMIGAFS_ADF_HD_DISK_SIZE"], 1802240)
        self.assertEqual(consts["AMIGAFS_ADF_HD_TRACK_SIZE"], 11264)
        self.assertEqual(consts["AMIGAFS_OP_STATFS"], 16)
        self.assertEqual(consts["AMIGAFS_ERR_NOMEDIUM"], 14)

    def test_attr_roundtrip_big_endian(self) -> None:
        a = Attr(
            type=PROTO["AMIGAFS_TYPE_FILE"],
            flags=PROTO["AMIGAFS_ATTR_READONLY"],
            mode=0o644,
            size=901120,
            mtime=1700000000,
            blocks=1760,
            reserved=0,
        )
        raw = a.pack()
        self.assertEqual(len(raw), PROTO["AMIGAFS_ATTR_LEN"])
        decoded, end = Attr.unpack_from(raw, 0)
        self.assertEqual(end, len(raw))
        self.assertEqual(decoded, a)
        st = decoded.to_stat(1000, 1000)
        if sys.platform == "darwin":
            self.assertEqual(st["st_birthtime"], 1700000000)

    def test_latin1_string_roundtrip_and_macos_nfd_normalization(self) -> None:
        s = "/Workbench/Café_Amiga"
        raw = encode_str(s)
        decoded, end = decode_str(raw, 0)
        self.assertEqual(end, len(raw))
        self.assertEqual(decoded, s)

        # macOS Finder / APFS often passes decomposed NFD ("Cafe\u0301");
        # encode_str must normalize to NFC so it maps losslessly to Latin-1.
        nfd = "/Workbench/Cafe\u0301_Amiga"
        self.assertEqual(encode_str(nfd), raw)


class MacOSFuseConfigTests(unittest.TestCase):
    def test_detect_macos_fuse_library_backends(self) -> None:
        # 1. Standard macFUSE install
        files = {"/usr/local/lib/libfuse.2.dylib"}
        lib, backend = detect_macos_fuse_library(
            backend="auto",
            env={},
            exists=lambda p: p in files,
            realpath=lambda p: p,
        )
        self.assertEqual(lib, "/usr/local/lib/libfuse.2.dylib")
        self.assertEqual(backend, "macfuse")

        # 2. FUSE-T only install (Homebrew / Library path)
        fuset_files = {"/Library/Application Support/fuse-t/lib/libfuse-t.dylib"}
        lib, backend = detect_macos_fuse_library(
            backend="auto",
            env={},
            exists=lambda p: p in fuset_files,
            realpath=lambda p: p,
        )
        self.assertEqual(lib, "/Library/Application Support/fuse-t/lib/libfuse-t.dylib")
        self.assertEqual(backend, "fuse-t")

        # 3. Symlinked libfuse.2.dylib -> libfuse-t.dylib detected accurately as fuse-t
        symlink_files = {"/usr/local/lib/libfuse.2.dylib"}
        lib, backend = detect_macos_fuse_library(
            backend="auto",
            env={},
            exists=lambda p: p in symlink_files,
            realpath=lambda p: "/usr/local/lib/libfuse-t.dylib",
        )
        self.assertEqual(lib, "/usr/local/lib/libfuse.2.dylib")
        self.assertEqual(backend, "fuse-t")

        # 4. Both installed: auto prefers kext-less fuse-t, explicit flag overrides
        both = {
            "/usr/local/lib/libfuse.2.dylib",
            "/usr/local/lib/libfuse-t.dylib",
        }
        lib_auto, backend_auto = detect_macos_fuse_library(
            backend="auto",
            env={},
            exists=lambda p: p in both,
            realpath=lambda p: p,
        )
        self.assertEqual((lib_auto, backend_auto), ("/usr/local/lib/libfuse-t.dylib", "fuse-t"))

        lib_t, backend_t = detect_macos_fuse_library(
            backend="fuse-t",
            env={},
            exists=lambda p: p in both,
            realpath=lambda p: p,
        )
        self.assertEqual((lib_t, backend_t), ("/usr/local/lib/libfuse-t.dylib", "fuse-t"))

        lib_m, backend_m = detect_macos_fuse_library(
            backend="macfuse",
            env={},
            exists=lambda p: p in both,
            realpath=lambda p: p,
        )
        self.assertEqual((lib_m, backend_m), ("/usr/local/lib/libfuse.2.dylib", "macfuse"))

        lib_fskit, backend_fskit = detect_macos_fuse_library(
            backend="macfuse-fskit",
            env={},
            exists=lambda p: p in both,
            realpath=lambda p: p,
        )
        self.assertEqual((lib_fskit, backend_fskit), ("/usr/local/lib/libfuse.2.dylib", "macfuse-fskit"))

        # 5. Explicit FUSE_LIBRARY_PATH environment variable takes precedence
        lib_env, backend_env = detect_macos_fuse_library(
            backend="auto",
            env={"FUSE_LIBRARY_PATH": "/opt/custom/libfuse-t.dylib"},
            exists=lambda _p: False,
            realpath=lambda p: p,
        )
        self.assertEqual((lib_env, backend_env), ("/opt/custom/libfuse-t.dylib", "fuse-t"))

    def test_build_fuse_options_linux_macfuse_and_fuset(self) -> None:
        # Linux defaults (Dolphin sshfs subtype + kernel caching)
        linux_opts = build_fuse_options(
            host="192.168.1.50",
            max_chunk=16384,
            cache_ttl=30.0,
            timeout=15.0,
            foreground=True,
            debug=False,
            platform="linux",
            backend="libfuse",
        )
        self.assertEqual(linux_opts["subtype"], "sshfs")
        self.assertTrue(linux_opts["big_writes"])
        self.assertTrue(linux_opts["auto_cache"])
        self.assertEqual(linux_opts["entry_timeout"], 30.0)
        self.assertNotIn("volname", linux_opts)
        self.assertNotIn("noappledouble", linux_opts)

        # macOS + macFUSE (Finder suppression, deferred permissions, remote volume)
        macfuse_opts = build_fuse_options(
            host="192.168.1.50",
            max_chunk=16384,
            cache_ttl=30.0,
            timeout=15.0,
            foreground=True,
            debug=False,
            platform="darwin",
            backend="macfuse",
        )
        self.assertEqual(macfuse_opts["volname"], "Amiga")
        self.assertTrue(macfuse_opts["nothreads"])
        self.assertTrue(macfuse_opts["noappledouble"])
        self.assertTrue(macfuse_opts["noapplexattr"])
        self.assertTrue(macfuse_opts["defer_permissions"])
        self.assertGreaterEqual(macfuse_opts["daemon_timeout"], 60)
        self.assertTrue(macfuse_opts["big_writes"])
        self.assertTrue(macfuse_opts["auto_cache"])
        self.assertNotIn("backend", macfuse_opts)
        self.assertNotIn("subtype", macfuse_opts)
        self.assertNotIn("local", macfuse_opts)

        # macOS + macFUSE 5+ FSKit backend
        fskit_opts = build_fuse_options(
            host="192.168.1.50",
            max_chunk=16384,
            cache_ttl=30.0,
            timeout=15.0,
            foreground=True,
            debug=False,
            platform="darwin",
            backend="macfuse-fskit",
        )
        self.assertEqual(fskit_opts["backend"], "fskit")
        self.assertEqual(fskit_opts["volname"], "Amiga")
        self.assertTrue(fskit_opts["nothreads"])
        self.assertTrue(fskit_opts["noappledouble"])

        # Darwin statvfs ABI struct must match 64-bit macOS <sys/statvfs.h> (64 bytes)
        import ctypes
        self.assertEqual(ctypes.sizeof(_DarwinStatVFS), 64)

        # macOS + FUSE-T (only FUSE-T-safe options; no macFUSE-only flags)
        fuset_opts = build_fuse_options(
            host="192.168.1.50",
            max_chunk=16384,
            cache_ttl=30.0,
            timeout=15.0,
            foreground=True,
            debug=False,
            volname="A1200",
            platform="darwin",
            backend="fuse-t",
        )
        self.assertEqual(fuset_opts["volname"], "A1200")
        self.assertTrue(fuset_opts["noappledouble"])
        self.assertTrue(fuset_opts["nonamedattr"])
        self.assertNotIn("noapplexattr", fuset_opts)
        self.assertNotIn("defer_permissions", fuset_opts)
        self.assertNotIn("big_writes", fuset_opts)
        self.assertNotIn("auto_cache", fuset_opts)
        self.assertNotIn("noattrcache", fuset_opts)

        # FUSE-T with cache_ttl=0 enables noattrcache
        fuset_nocache = build_fuse_options(
            host="192.168.1.50",
            max_chunk=16384,
            cache_ttl=0.0,
            timeout=15.0,
            foreground=True,
            debug=False,
            platform="darwin",
            backend="fuse-t",
        )
        self.assertTrue(fuset_nocache["noattrcache"])

    def test_cli_args_and_linux_compat_wrapper(self) -> None:
        args = parse_args(["192.168.1.50"])
        self.assertEqual(args.cache_ttl, 30.0)
        self.assertIsNone(args.subtype)
        self.assertEqual(args.fuse_backend, "auto")
        self.assertIsNone(args.volname)

        args_custom = parse_args(
            [
                "192.168.1.50",
                "--subtype",
                "amigafs",
                "--cache-ttl",
                "60",
                "--volname",
                "Amiga 1200",
                "--fuse-backend",
                "fuse-t",
            ]
        )
        self.assertEqual(args_custom.subtype, "amigafs")
        self.assertEqual(args_custom.cache_ttl, 60.0)
        self.assertEqual(args_custom.volname, "Amiga 1200")
        self.assertEqual(args_custom.fuse_backend, "fuse-t")

        # Both canonical client/ and legacy linux/ entrypoints support --help cleanly
        for rel in ("client/mount_amiga.py", "linux/mount_amiga.py"):
            proc = subprocess.run(
                [sys.executable, str(ROOT / rel), "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{rel} --help failed: {proc.stderr}")
            self.assertIn("--volname", proc.stdout)
            self.assertIn("--fuse-backend", proc.stdout)


class RpcAndFuseIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="amigafs_test_")
        self.root = Path(self.tmp.name)
        (self.root / "RAM").mkdir()
        (self.root / "Workbench").mkdir()
        (self.root / "RAM" / "hello.txt").write_bytes(b"0123456789ABCDEF" * 4096)  # 64 KiB
        self.server = MockAmigaServer(self.root, port=0)
        self.server.start()
        self.client = AmigaClient("127.0.0.1", port=self.server.port, timeout=5.0)
        self.client.connect()

    def tearDown(self) -> None:
        self.client.disconnect()
        self.server.stop()
        self.tmp.cleanup()

    def test_hello_and_ping(self) -> None:
        self.assertEqual(self.client.server_name, "mock-amigafsd 1.0")
        self.assertEqual(self.client.max_chunk, PROTO["AMIGAFS_MAX_CHUNK"])
        self.client.ping()

    def test_root_readdir_lists_volumes_and_virtual_adfs(self) -> None:
        entries = dict(self.client.readdir("/"))
        self.assertIn("RAM", entries)
        self.assertIn("Workbench", entries)
        self.assertIn("DF0.adf", entries)
        self.assertIn("DF1.adf", entries)
        self.assertTrue(entries["RAM"].is_dir)
        self.assertTrue(entries["DF0.adf"].is_raw_disk)
        self.assertEqual(entries["DF0.adf"].size, PROTO["AMIGAFS_ADF_DD_DISK_SIZE"])

    def test_readdir_pagination_large_directory(self) -> None:
        many_dir = self.root / "RAM" / "Many"
        many_dir.mkdir()
        expected = {f"file_{i:04d}_with_a_longer_name_for_paging.txt" for i in range(420)}
        for name in expected:
            (many_dir / name).write_bytes(b"x")
        entries = self.client.readdir("/RAM/Many")
        self.assertEqual({name for name, _ in entries}, expected)

    def test_file_offset_read_write_and_multichunk(self) -> None:
        hid, attr = self.client.open("/RAM/hello.txt", PROTO["AMIGAFS_O_RDONLY"])
        self.assertEqual(attr.size, 65536)
        # Small random-offset read (simulates thumbnail / MIME sniff)
        sample = self.client.read(hid, 100, 12)
        self.assertEqual(sample, b"456789ABCDEF")
        # Multi-chunk read spanning >16 KiB
        big = self.client.read(hid, 0, 40000)
        self.assertEqual(len(big), 40000)
        self.assertEqual(big[:16], b"0123456789ABCDEF")
        self.client.close_handle(hid)

        # Create + write across multiple chunks + random offset patch
        wh, _ = self.client.open(
            "/RAM/new.bin",
            PROTO["AMIGAFS_O_RDWR"] | PROTO["AMIGAFS_O_CREAT"] | PROTO["AMIGAFS_O_TRUNC"],
        )
        payload = bytes(range(256)) * 100  # 25600 bytes (> 16384 max_chunk)
        self.assertEqual(self.client.write(wh, 0, payload), len(payload))
        self.assertEqual(self.client.write(wh, 500, b"AMIGA!"), 6)
        self.client.flush(wh)
        self.client.close_handle(wh)

        on_disk = (self.root / "RAM" / "new.bin").read_bytes()
        self.assertEqual(len(on_disk), len(payload))
        self.assertEqual(on_disk[500:506], b"AMIGA!")

    def test_virtual_adf_partial_read_write_and_inhibit(self) -> None:
        # Partial read (512 bytes) does NOT read whole 880 KiB disk
        rh, attr = self.client.open("/DF0.adf", PROTO["AMIGAFS_O_RDONLY"])
        self.assertEqual(attr.size, PROTO["AMIGAFS_ADF_DD_DISK_SIZE"])
        boot = self.client.read(rh, 0, 512)
        self.assertEqual(len(boot), 512)
        self.assertEqual(boot[:4], b"DOS\x00")
        self.client.close_handle(rh)
        self.assertEqual(self.server.disk_read_ranges, [(0, 0, 512)])

        # Truncate(0) + write at offset (simulates cp/dd/Dolphin/Finder overwrite)
        self.client.truncate("/DF0.adf", 0)
        wh, _ = self.client.open(
            "/DF0.adf",
            PROTO["AMIGAFS_O_WRONLY"] | PROTO["AMIGAFS_O_TRUNC"],
        )
        patch = b"AMIGA_TRACK_TEST"
        self.assertEqual(self.client.write(wh, 5632 + 123, patch), len(patch))
        self.client.flush(wh)
        self.client.close_handle(wh)

        assert self.server.disks[0] is not None
        self.assertEqual(bytes(self.server.disks[0][5632 + 123 : 5632 + 123 + len(patch)]), patch)
        self.assertEqual(self.server.inhibit_events, [(0, True), (0, False)])

    def test_virtual_hd_adf_geometry(self) -> None:
        # Simulate an HD (1.76 MiB) floppy in DF0:
        self.server.disks[0] = bytearray(PROTO["AMIGAFS_ADF_HD_DISK_SIZE"])
        self.server.disks[0][0:4] = b"DOS\x03"
        attr = self.client.getattr("/DF0.adf")
        self.assertEqual(attr.size, PROTO["AMIGAFS_ADF_HD_DISK_SIZE"])
        self.client.truncate("/DF0.adf", PROTO["AMIGAFS_ADF_HD_DISK_SIZE"])
        wh, _ = self.client.open("/DF0.adf", PROTO["AMIGAFS_O_WRONLY"])
        hi_off = PROTO["AMIGAFS_ADF_DD_DISK_SIZE"] + 4096
        self.assertEqual(self.client.write(wh, hi_off, b"HD_FLOPPY"), 9)
        self.client.close_handle(wh)
        self.assertEqual(bytes(self.server.disks[0][hi_off : hi_off + 9]), b"HD_FLOPPY")

    def test_virtual_adf_missing_and_write_protected(self) -> None:
        self.server.disks[1] = None
        attr = self.client.getattr("/DF1.adf")
        self.assertEqual(attr.size, 0)
        self.assertTrue(attr.flags & PROTO["AMIGAFS_ATTR_NO_DISK"])
        with self.assertRaises(AmigaProtoError) as ctx:
            self.client.open("/DF1.adf", PROTO["AMIGAFS_O_RDONLY"])
        self.assertEqual(ctx.exception.status, PROTO["AMIGAFS_ERR_NOMEDIUM"])

        self.server.disk_ro[0] = True
        with self.assertRaises(AmigaProtoError) as ctx2:
            self.client.open("/DF0.adf", PROTO["AMIGAFS_O_WRONLY"])
        self.assertEqual(ctx2.exception.status, PROTO["AMIGAFS_ERR_ROFS"])

    def test_namespace_mutations_and_statfs(self) -> None:
        self.client.mkdir("/RAM/SubDir")
        h, _ = self.client.open(
            "/RAM/SubDir/a.txt",
            PROTO["AMIGAFS_O_WRONLY"] | PROTO["AMIGAFS_O_CREAT"],
        )
        self.client.write(h, 0, b"hello")
        self.client.close_handle(h)
        self.client.rename("/RAM/SubDir/a.txt", "/RAM/SubDir/b.txt")
        self.client.truncate("/RAM/SubDir/b.txt", 2)
        self.assertEqual(self.client.getattr("/RAM/SubDir/b.txt").size, 2)
        self.client.setattr("/RAM/SubDir/b.txt", mtime=1700001234, mode=0o644)
        self.client.unlink("/RAM/SubDir/b.txt")
        self.client.rmdir("/RAM/SubDir")
        bsize, total, free_b = self.client.statfs("/")
        self.assertEqual((bsize, total, free_b), (512, 20480, 10240))

    def test_fuse_file_manager_optimizations_linux_and_macos(self) -> None:
        # Also create an accented file to test macOS NFD -> NFC cache hits
        (self.root / "RAM" / "Café.txt").write_bytes(b"Amiga Cafe")

        fs = AmigaFS(self.client, cache_ttl=30.0, filter_root_probes=True)
        rpc_calls = 0
        orig_call = self.client._call

        def counted_call(*args, **kwargs):
            nonlocal rpc_calls
            rpc_calls += 1
            return orig_call(*args, **kwargs)

        self.client._call = counted_call  # type: ignore[method-assign]

        # 1. Root readdir populates attr cache in 1 RPC and supplies DT_DIR/DT_REG stats
        entries = fs.readdir("/", 0)
        entry_map = {name: st for name, st, _off in entries}
        self.assertIn("DF0.adf", entry_map)
        self.assertIn("RAM", entry_map)
        self.assertTrue(entry_map["RAM"]["st_mode"] & 0o040000)
        self.assertTrue(entry_map["DF0.adf"]["st_mode"] & 0o100000)
        self.assertEqual(rpc_calls, 1)

        # 2. Follow-up getattr on every child hits cache (0 extra RPCs)
        st_ram = fs.getattr("/RAM")
        st_df0 = fs.getattr("/DF0.adf")
        self.assertEqual(st_df0["st_size"], PROTO["AMIGAFS_ADF_DD_DISK_SIZE"])
        self.assertTrue(st_ram["st_mode"] & 0o040000)
        self.assertEqual(rpc_calls, 1)

        # 3. Desktop & macOS Finder junk probes (root AND subdirs) & xattrs cost 0 RPCs
        for probe in (
            "/.directory",
            "/.Trash-1000",
            "/.Trashes",
            "/.xdg-volume-info",
            "/autorun.inf",
            "/.DS_Store",
            "/.Spotlight-V100",
            "/.fseventsd",
            "/.TemporaryItems",
            "/.VolumeIcon.icns",
            "/.DocumentRevisions-V100",
            "/.metadata_never_index",
            "/.ql_disablethumbnails",
            "/Icon\r",
            "/RAM/.directory",
            "/RAM/.hidden",
            "/RAM/.DS_Store",
            "/RAM/._hello.txt",
        ):
            with self.assertRaises(FuseOSError) as ctx:
                fs.getattr(probe)
            self.assertEqual(ctx.exception.errno, errno.ENOENT)

        self.assertEqual(fs.listxattr("/RAM/hello.txt"), [])
        with self.assertRaises(FuseOSError) as xattr_ctx:
            fs.getxattr("/RAM/hello.txt", "com.apple.FinderInfo")
        expected_xattr_err = (
            getattr(errno, "ENOATTR", errno.ENOTSUP)
            if sys.platform == "darwin"
            else getattr(errno, "ENODATA", errno.ENOTSUP)
        )
        self.assertEqual(xattr_ctx.exception.errno, expected_xattr_err)
        with self.assertRaises(FuseOSError) as setx_ctx:
            fs.setxattr("/RAM/hello.txt", "com.apple.quarantine", b"0081", 0)
        self.assertEqual(setx_ctx.exception.errno, errno.ENOTSUP)
        self.assertEqual(rpc_calls, 1)

        # 4. Subdirectory readdir + negative lookup + case-insensitive + NFD lookup (0 extra RPCs)
        ram_entries = {name for name, _st, _off in fs.readdir("/RAM", 0)}
        self.assertIn("hello.txt", ram_entries)
        self.assertEqual(rpc_calls, 2)
        with self.assertRaises(FuseOSError) as ctx_miss:
            fs.getattr("/RAM/does_not_exist.txt")
        self.assertEqual(ctx_miss.exception.errno, errno.ENOENT)
        st_ci = fs.getattr("/RAM/HELLO.TXT")
        self.assertEqual(st_ci["st_size"], 65536)
        # macOS NFD path matches cached NFC Amiga filename with 0 extra RPCs
        st_nfd = fs.getattr("/RAM/Cafe\u0301.txt")
        self.assertEqual(st_nfd["st_size"], 10)
        self.assertEqual(rpc_calls, 2)

        # statfs is cached per volume across paths
        s1 = fs.statfs("/RAM")
        s2 = fs.statfs("/RAM/hello.txt")
        self.assertEqual(s1, s2)
        self.assertEqual(rpc_calls, 3)

        # 5. Lazy open + read-head cache: first MIME sniff hits server, repeat costs 0 RPCs
        fh1 = fs.open("/RAM/hello.txt", os.O_RDONLY)
        self.assertEqual(rpc_calls, 3)  # deferred open!
        head1 = fs.read("/RAM/hello.txt", 64, 0, fh1)
        self.assertEqual(head1[:16], b"0123456789ABCDEF")
        fs.release("/RAM/hello.txt", fh1)
        calls_after_first_sniff = rpc_calls

        fh2 = fs.open("/RAM/hello.txt", os.O_RDONLY)
        head2 = fs.read("/RAM/hello.txt", 64, 0, fh2)
        fs.release("/RAM/hello.txt", fh2)
        self.assertEqual(head2, head1)
        self.assertEqual(rpc_calls, calls_after_first_sniff)  # 0 extra RPCs!

        # clear_caches() forces fresh metadata lookup
        fs.clear_caches()
        fs.getattr("/RAM/hello.txt")
        self.assertGreater(rpc_calls, calls_after_first_sniff)

        # 6. Partial read on raw floppy via FUSE opens eagerly & transfers only requested range
        fh = fs.open("/DF0.adf", os.O_RDONLY)
        chunk = fs.read("/DF0.adf", 64, 0, fh)
        self.assertEqual(len(chunk), 64)
        self.assertEqual(chunk[:4], b"DOS\x00")
        fs.release("/DF0.adf", fh)
        self.assertEqual(self.server.disk_read_ranges[-1], (0, 0, 64))

    def test_fuse_rename_overwrite_atomic_save_and_rollback(self) -> None:
        fs = AmigaFS(self.client, cache_ttl=30.0, filter_root_probes=True)

        # Setup Startup-Sequence + replacement temp file
        (self.root / "RAM" / "Startup-Sequence").write_bytes(b"original\n")
        (self.root / "RAM" / "Startup-Sequence.tmp").write_bytes(b"updated\n")

        # Raw RPC rename refuses overwrite with EEXIST (matching AmigaDOS Rename())
        with self.assertRaises(AmigaProtoError) as raw_ctx:
            self.client.rename("/RAM/Startup-Sequence.tmp", "/RAM/Startup-Sequence")
        self.assertEqual(raw_ctx.exception.errno, errno.EEXIST)

        # FUSE rename emulates POSIX atomic overwrite safely via 2-phase backup swap
        fs.rename("/RAM/Startup-Sequence.tmp", "/RAM/Startup-Sequence")
        self.assertEqual((self.root / "RAM" / "Startup-Sequence").read_bytes(), b"updated\n")
        self.assertFalse((self.root / "RAM" / "Startup-Sequence.tmp").exists())
        leftovers = [p.name for p in (self.root / "RAM").iterdir() if p.name.startswith(".amfs_")]
        self.assertEqual(leftovers, [])

        # Rollback check: if the second rename fails, original target is restored intact
        (self.root / "RAM" / "src.tmp").write_bytes(b"new_content\n")
        orig_rename = self.client.rename
        calls = 0

        def flaky_rename(old_p: str, new_p: str) -> None:
            nonlocal calls
            calls += 1
            if calls == 3:  # 1: initial EEXIST, 2: target->backup, 3: src->target (fail!)
                raise AmigaProtoError(errno.EIO, PROTO["AMIGAFS_ERR_IO"], "simulated failure")
            orig_rename(old_p, new_p)

        self.client.rename = flaky_rename  # type: ignore[method-assign]
        try:
            with self.assertRaises(FuseOSError) as fail_ctx:
                fs.rename("/RAM/src.tmp", "/RAM/Startup-Sequence")
            self.assertEqual(fail_ctx.exception.errno, errno.EIO)
        finally:
            self.client.rename = orig_rename  # type: ignore[method-assign]

        # Original file must still be intact after failed second rename
        self.assertEqual((self.root / "RAM" / "Startup-Sequence").read_bytes(), b"updated\n")
        self.assertTrue((self.root / "RAM" / "src.tmp").exists())

        # Type & cross-volume guards
        (self.root / "RAM" / "DirA").mkdir()
        (self.root / "RAM" / "DirB").mkdir()
        (self.root / "RAM" / "DirB" / "keep.txt").write_bytes(b"keep")
        with self.assertRaises(FuseOSError) as ctx_isdir:
            fs.rename("/RAM/src.tmp", "/RAM/DirA")
        self.assertEqual(ctx_isdir.exception.errno, errno.EISDIR)
        with self.assertRaises(FuseOSError) as ctx_notdir:
            fs.rename("/RAM/DirA", "/RAM/src.tmp")
        self.assertEqual(ctx_notdir.exception.errno, errno.ENOTDIR)
        with self.assertRaises(FuseOSError) as ctx_notempty:
            fs.rename("/RAM/DirA", "/RAM/DirB")
        self.assertEqual(ctx_notempty.exception.errno, errno.ENOTEMPTY)
        # Cross-volume overwrite must fail with EXDEV and never delete destination
        (self.root / "Workbench" / "keep.txt").write_bytes(b"wb_orig")
        with self.assertRaises(FuseOSError) as ctx_xdev:
            fs.rename("/RAM/src.tmp", "/Workbench/keep.txt")
        self.assertEqual(ctx_xdev.exception.errno, errno.EXDEV)
        self.assertEqual((self.root / "Workbench" / "keep.txt").read_bytes(), b"wb_orig")

        # Empty directory overwrite succeeds
        (self.root / "RAM" / "DirEmpty").mkdir()
        fs.rename("/RAM/DirA", "/RAM/DirEmpty")
        self.assertFalse((self.root / "RAM" / "DirA").exists())
        self.assertTrue((self.root / "RAM" / "DirEmpty").is_dir())

        # Explicitly created macOS probe dirs (e.g. .TemporaryItems) are accessible
        # until removed, then fast-rejected again.
        fs.mkdir("/RAM/.TemporaryItems", 0o755)
        st_tmp = fs.getattr("/RAM/.TemporaryItems")
        self.assertTrue(st_tmp["st_mode"] & 0o040000)
        fs.rmdir("/RAM/.TemporaryItems")
        with self.assertRaises(FuseOSError) as ctx_gone:
            fs.getattr("/RAM/.TemporaryItems")
        self.assertEqual(ctx_gone.exception.errno, errno.ENOENT)


class LinuxGuiTests(unittest.TestCase):
    def test_profile_model_store_and_mount_args(self) -> None:
        sys.path.insert(0, str(ROOT / "linux"))
        import amigafs_gui  # noqa: E402

        p1 = amigafs_gui.AmigaProfile(name="Amiga 500++", host="192.168.1.50")
        self.assertEqual(p1.display_name, "Amiga 500++")
        self.assertEqual(p1.slug, "Amiga-500")
        self.assertTrue(p1.mount_point.endswith("/Amiga/Amiga-500"))

        p2 = amigafs_gui.AmigaProfile(name="", host="10.0.0.8", port=4200, subtype="amigafs")
        self.assertEqual(p2.display_name, "10.0.0.8")
        self.assertEqual(p2.slug, "10.0.0.8-4200")

        with tempfile.TemporaryDirectory(prefix="amigafs_gui_test_") as td:
            store = amigafs_gui.ProfileStore(Path(td) / "profiles.json")
            self.assertEqual(store.load(), [])
            store.save([p1, p2])
            loaded = store.load()
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].host, "192.168.1.50")
            self.assertEqual(loaded[0].name, "Amiga 500++")
            self.assertEqual(loaded[1].port, 4200)
            self.assertEqual(loaded[1].subtype, "amigafs")

        script = amigafs_gui.find_mount_script(ROOT)
        self.assertIsNotNone(script)
        assert script is not None
        args = amigafs_gui.build_mount_args(p1, script)
        self.assertEqual(args[0], str(script))
        self.assertEqual(args[1], "192.168.1.50")
        self.assertIn("--subtype", args)
        self.assertIn("sshfs", args)
        self.assertIn("--foreground", args)
        self.assertTrue((ROOT / "linux" / "amigafs.svg").is_file())
        self.assertFalse(amigafs_gui.is_stale_mount_point(str(ROOT)))
        self.assertFalse(amigafs_gui._in_proc_mounts(str(ROOT / "nonexistent_mount_xyz")))


if __name__ == "__main__":
    unittest.main()
