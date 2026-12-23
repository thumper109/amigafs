# amigafs Wire Protocol (v1)

This specification mirrors [amigafs_proto.h](amigafs_proto.h), which is the single canonical source of truth compiled into `amigafsd` and parsed directly by `client/proto_client.py`.

## Framing

All multi-byte integers are **big-endian** (network byte order, native on Motorola 68k).

```text
+---------------+---------------+---------------+---------------+
| frame_len (u32)                                               |
+---------------+---------------+---------------+---------------+
| op_or_status (u16)            | flags (u16)                   |
+---------------+---------------+---------------+---------------+
| req_id (u32)                                                  |
+---------------+---------------+---------------+---------------+
| body (frame_len - 8 bytes) ...                                |
+---------------------------------------------------------------+
```

- `frame_len`: total bytes after the 4-byte length prefix (`8 <= frame_len <= 16640`).
- `op_or_status`: request opcode (`AMIGAFS_OP_*`) in requests; status (`0 = OK`, `> 0 = AMIGAFS_ERR_*`) in responses.
- `flags`: reserved (`0`).
- `req_id`: caller-chosen sequence number echoed verbatim in the response.

## Primitive Types

- `str`: `u16 length` + `length` raw Latin-1 bytes (no trailing NUL).
- `bytes`: `u32 length` + `length` raw bytes.
- `Attr` (20 bytes, `>BBHIIII`):
  - `u8 type`: `1=FILE`, `2=DIR`, `3=RAW_DISK`
  - `u8 flags`: bit 0 `READONLY`, bit 1 `VIRTUAL`, bit 2 `NO_DISK`
  - `u16 mode`: POSIX permission bits (e.g. `0644`, `0755`, `0444`)
  - `u32 size`: size in bytes (`901120` for an inserted DD floppy, `1802240` for an inserted HD floppy, `0` when empty)
  - `u32 mtime`: Unix timestamp seconds (`Amiga DateStamp + 252460800`)
  - `u32 blocks`: 512-byte block count
  - `u32 reserved`: `0`

## Operations

| Opcode | Name | Request Body | Response Body (`OK`) |
|---:|---|---|---|
| `1` | `HELLO` | `u32 magic`, `u16 version`, `u16 max_chunk` | `u32 magic`, `u16 version`, `u16 max_chunk`, `u32 caps`, `str server_name` |
| `2` | `PING` | *(empty)* | *(empty)* |
| `3` | `GETATTR` | `str path` | `Attr` |
| `4` | `READDIR` | `str path`, `u32 cursor` | `u32 next_cursor`, `u16 count`, `count × (Attr + str name)` |
| `5` | `OPEN` | `str path`, `u32 open_flags` | `u32 handle`, `Attr` |
| `6` | `CLOSE` | `u32 handle` | *(empty)* |
| `7` | `READ` | `u32 handle`, `u32 offset`, `u32 length` | `bytes data` (`0` bytes = EOF) |
| `8` | `WRITE` | `u32 handle`, `u32 offset`, `bytes data` | `u32 written` |
| `9` | `FLUSH` | `u32 handle` | *(empty)* |
| `10` | `TRUNCATE` | `str path`, `u32 size` | *(empty)* |
| `11` | `MKDIR` | `str path` | *(empty)* |
| `12` | `UNLINK` | `str path` | *(empty)* |
| `13` | `RMDIR` | `str path` | *(empty)* |
| `14` | `RENAME` | `str old_path`, `str new_path` | *(empty)* |
| `15` | `SETATTR` | `str path`, `u32 mask`, `u32 mtime`, `u16 mode`, `u16 pad`, `u32 size` | *(empty)* |
| `16` | `STATFS` | `str path` | `u32 block_size`, `u32 total_blocks`, `u32 free_blocks` |

## Path Mapping

- `/` — Virtual root listing currently mounted AmigaDOS volumes (`RAM`, `DH0`, `Workbench`, ...) plus virtual raw floppy files (`DF0.adf` .. `DF3.adf` for detected `trackdisk.device` units).
- `/DF0.adf` .. `/DF3.adf` — Direct `trackdisk.device` access (units 0–3, DD 880 KiB and HD 1.76 MiB). Arbitrary byte offsets and lengths are supported without reading the whole disk.
- `/<Volume>` — AmigaDOS `<Volume>:`
- `/<Volume>/<sub/path>` — AmigaDOS `<Volume>:<sub/path>`
