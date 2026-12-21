# SPDX-License-Identifier: GPL-3.0-or-later
"""
Automated tests for the amigafs binary RPC protocol, client, and FUSE layer.
"""

from __future__ import annotations

import errno
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "linux"))

from mock_server import MockAmigaServer  # noqa: E402
from mount_amiga import AmigaFS, FuseOSError  # noqa: E402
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

    def test_latin1_string_roundtrip(self) -> None:
        s = "/Workbench/Café_Amiga"
        raw = encode_str(s)
        decoded, end = decode_str(raw, 0)
        self.assertEqual(end, len(raw))
        self.assertEqual(decoded, s)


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

        # Truncate(0) + write at offset (simulates cp/dd/Dolphin overwrite)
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

    def test_fuse_dolphin_optimizations(self) -> None:
        fs = AmigaFS(self.client, cache_ttl=5.0, filter_root_probes=True)
        rpc_calls = 0
        orig_call = self.client._call

        def counted_call(*args, **kwargs):
            nonlocal rpc_calls
            rpc_calls += 1
            return orig_call(*args, **kwargs)

        self.client._call = counted_call  # type: ignore[method-assign]

        # 1. Root readdir populates attr cache in 1 RPC
        names = fs.readdir("/", 0)
        self.assertIn("DF0.adf", names)
        self.assertEqual(rpc_calls, 1)

        # 2. Follow-up getattr on every child hits cache (0 extra RPCs)
        st_ram = fs.getattr("/RAM")
        st_df0 = fs.getattr("/DF0.adf")
        self.assertEqual(st_df0["st_size"], PROTO["AMIGAFS_ADF_DD_DISK_SIZE"])
        self.assertTrue(st_ram["st_mode"] & 0o040000)
        self.assertEqual(rpc_calls, 1)

        # 3. Desktop junk probes & xattrs cost 0 RPCs
        for probe in ("/.directory", "/.Trash-1000", "/.xdg-volume-info", "/autorun.inf"):
            with self.assertRaises(FuseOSError) as ctx:
                fs.getattr(probe)
            self.assertEqual(ctx.exception.errno, errno.ENOENT)
        self.assertEqual(fs.listxattr("/RAM/hello.txt"), [])
        with self.assertRaises(FuseOSError):
            fs.getxattr("/RAM/hello.txt", "user.xdg.origin.url")
        self.assertEqual(rpc_calls, 1)

        # 4. Partial read via FUSE transfers only requested range
        fh = fs.open("/DF0.adf", os.O_RDONLY)
        chunk = fs.read("/DF0.adf", 64, 0, fh)
        self.assertEqual(len(chunk), 64)
        self.assertEqual(chunk[:4], b"DOS\x00")
        fs.release("/DF0.adf", fh)
        self.assertEqual(self.server.disk_read_ranges[-1], (0, 0, 64))


if __name__ == "__main__":
    unittest.main()
