/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * amigafs_proto.h - Shared binary RPC protocol definition for amigafs.
 *
 * Single source of truth shared by:
 *   - AmigaOS C server  (amiga/amigafsd)         via #include "amigafs_proto.h"
 *   - Python FUSE client (client/proto_client.py) via direct constant parsing
 *
 * Wire framing (all multi-byte integers are big-endian / network byte order):
 *
 *   Offset  Size  Field
 *   ------  ----  -----
 *   0       4     frame_len     uint32: byte count AFTER this field (>= 8)
 *   4       2     op_or_status  uint16: request = AMIGAFS_OP_*
 *                                       response = AMIGAFS_OK or AMIGAFS_ERR_*
 *   6       2     flags         uint16: reserved (0)
 *   8       4     req_id        uint32: caller sequence number echoed in reply
 *   12      N     body          N = frame_len - 8 bytes
 *
 * Strings on the wire:
 *   uint16 length (0..AMIGAFS_MAX_PATH) followed by <length> Latin-1 bytes
 *   (no NUL terminator on the wire).
 *
 * Attr record (fixed 20 bytes, big-endian, 4-byte aligned fields):
 *   uint8  type       AMIGAFS_TYPE_*
 *   uint8  flags      AMIGAFS_ATTR_* bitmask
 *   uint16 mode       POSIX permission bits (0..0777)
 *   uint32 size       file size in bytes
 *   uint32 mtime      Unix epoch seconds (Amiga DateStamp + 252460800)
 *   uint32 blocks     allocated 512-byte blocks
 *   uint32 reserved   0
 *
 * Paths on the wire:
 *   POSIX-style absolute paths starting with '/':
 *     "/"               -> Virtual root (mounted Amiga volumes + DF0.adf..DF3.adf)
 *     "/DF0.adf"        -> Raw trackdisk.device unit 0 image (880 KiB DD / 1.76 MiB HD)
 *     "/DF1.adf"        -> Raw trackdisk.device unit 1 image (if present)
 *     "/RAM"            -> AmigaDOS "RAM:"
 *     "/RAM/foo/bar"    -> AmigaDOS "RAM:foo/bar"
 */

#ifndef AMIGAFS_PROTO_H
#define AMIGAFS_PROTO_H

/* Protocol identity and defaults */
#define AMIGAFS_MAGIC               0x414D4653UL  /* "AMFS" */
#define AMIGAFS_PROTO_VERSION       1
#define AMIGAFS_DEFAULT_PORT        4100

/* Wire sizing limits (tuned for 68000 RAM budgets and classic Amiga links) */
#define AMIGAFS_HEADER_LEN          12
#define AMIGAFS_INNER_HEADER_LEN    8
#define AMIGAFS_ATTR_LEN            20
#define AMIGAFS_MAX_PATH            512
#define AMIGAFS_MAX_NAME            128
#define AMIGAFS_MAX_CHUNK           16384         /* Max read/write payload per RPC */
#define AMIGAFS_MAX_FRAME_LEN       16640         /* Inner header + chunk + framing headroom */
#define AMIGAFS_MAX_HANDLES         16

/* Standard Amiga floppy geometries (DD 880 KiB and HD 1.76 MiB) */
#define AMIGAFS_ADF_SECTOR_SIZE     512
#define AMIGAFS_ADF_NUM_TRACKS      160           /* 80 cylinders * 2 heads */
#define AMIGAFS_ADF_DD_SECTORS      11
#define AMIGAFS_ADF_DD_TRACK_SIZE   5632          /* 11 * 512 */
#define AMIGAFS_ADF_DD_DISK_SIZE    901120        /* 160 * 5632 = 880 KiB */
#define AMIGAFS_ADF_HD_SECTORS      22
#define AMIGAFS_ADF_HD_TRACK_SIZE   11264         /* 22 * 512 */
#define AMIGAFS_ADF_HD_DISK_SIZE    1802240       /* 160 * 11264 = 1760 KiB */
#define AMIGAFS_ADF_MAX_TRACK_SIZE  11264         /* Max track buffer (HD) */

/* Seconds between Unix epoch (1970-01-01) and Amiga epoch (1978-01-01) */
#define AMIGAFS_AMIGA_EPOCH_OFFSET  252460800UL

/* Request opcodes */
#define AMIGAFS_OP_HELLO            1
#define AMIGAFS_OP_PING             2
#define AMIGAFS_OP_GETATTR          3
#define AMIGAFS_OP_READDIR          4
#define AMIGAFS_OP_OPEN             5
#define AMIGAFS_OP_CLOSE            6
#define AMIGAFS_OP_READ             7
#define AMIGAFS_OP_WRITE            8
#define AMIGAFS_OP_FLUSH            9
#define AMIGAFS_OP_TRUNCATE         10
#define AMIGAFS_OP_MKDIR            11
#define AMIGAFS_OP_UNLINK           12
#define AMIGAFS_OP_RMDIR            13
#define AMIGAFS_OP_RENAME           14
#define AMIGAFS_OP_SETATTR          15
#define AMIGAFS_OP_STATFS           16

/* Response status codes */
#define AMIGAFS_OK                  0
#define AMIGAFS_ERR_IO              1
#define AMIGAFS_ERR_NOENT           2
#define AMIGAFS_ERR_ACCES           3
#define AMIGAFS_ERR_EXIST           4
#define AMIGAFS_ERR_NOTDIR          5
#define AMIGAFS_ERR_ISDIR           6
#define AMIGAFS_ERR_INVAL           7
#define AMIGAFS_ERR_NOSPC           8
#define AMIGAFS_ERR_ROFS            9
#define AMIGAFS_ERR_NOTEMPTY        10
#define AMIGAFS_ERR_BUSY            11
#define AMIGAFS_ERR_NOMEM           12
#define AMIGAFS_ERR_BADF            13
#define AMIGAFS_ERR_NOMEDIUM        14
#define AMIGAFS_ERR_EXDEV           15
#define AMIGAFS_ERR_NOSYS           16
#define AMIGAFS_ERR_PROTO           17

/* Attr.type values */
#define AMIGAFS_TYPE_FILE           1
#define AMIGAFS_TYPE_DIR            2
#define AMIGAFS_TYPE_RAW_DISK       3

/* Attr.flags bits */
#define AMIGAFS_ATTR_READONLY       1
#define AMIGAFS_ATTR_VIRTUAL        2
#define AMIGAFS_ATTR_NO_DISK        4

/* OP_OPEN flags bitmask */
#define AMIGAFS_O_RDONLY            1
#define AMIGAFS_O_WRONLY            2
#define AMIGAFS_O_RDWR              3
#define AMIGAFS_O_ACCMODE           3
#define AMIGAFS_O_CREAT             4
#define AMIGAFS_O_TRUNC             8
#define AMIGAFS_O_EXCL              16

/* OP_SETATTR mask bits */
#define AMIGAFS_SETATTR_MTIME       1
#define AMIGAFS_SETATTR_MODE        2
#define AMIGAFS_SETATTR_SIZE        4

/* OP_HELLO server capability flags */
#define AMIGAFS_CAP_RAW_ADF_RW      1

#endif /* AMIGAFS_PROTO_H */
