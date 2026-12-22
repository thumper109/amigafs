/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * handler.c - RPC request dispatcher for amigafsd.
 */

#include <exec/types.h>
#include <proto/dos.h>

#include <stdio.h>
#include <string.h>

#include "handler.h"
#include "dos_ops.h"
#include "disk_ops.h"
#include "open_files.h"

#ifndef AMIGAFS_BUILD_DATE
#define AMIGAFS_BUILD_DATE __DATE__
#endif

static BOOL is_root_path(const char *p)
{
    if (!p || p[0] != '/')
        return FALSE;
    while (*p == '/')
        p++;
    return (*p == '\0');
}

static void make_root_attr(AmigaAttr *a)
{
    memset(a, 0, sizeof(*a));
    a->type  = AMIGAFS_TYPE_DIR;
    a->flags = AMIGAFS_ATTR_VIRTUAL;
    a->mode  = 0555;
    a->mtime = AMIGAFS_AMIGA_EPOCH_OFFSET;
}

static UWORD handle_hello(BufReader *r, BufWriter *w)
{
    ULONG magic = 0;
    UWORD ver = 0;
    UWORD client_chunk = 0;
    UWORD neg_chunk;

    if (!br_u32(r, &magic) || !br_u16(r, &ver) || !br_u16(r, &client_chunk))
        return AMIGAFS_ERR_PROTO;
    if (magic != AMIGAFS_MAGIC || ver != AMIGAFS_PROTO_VERSION)
        return AMIGAFS_ERR_PROTO;

    neg_chunk = client_chunk;
    if (neg_chunk == 0 || neg_chunk > AMIGAFS_MAX_CHUNK)
        neg_chunk = AMIGAFS_MAX_CHUNK;

    bw_u32(w, AMIGAFS_MAGIC);
    bw_u16(w, AMIGAFS_PROTO_VERSION);
    bw_u16(w, neg_chunk);
    bw_u32(w, AMIGAFS_CAP_RAW_ADF_RW);
    bw_str(w, "amigafsd " AMIGAFS_BUILD_DATE);
    return AMIGAFS_OK;
}

static UWORD handle_getattr(BufReader *r, BufWriter *w)
{
    char path[AMIGAFS_MAX_PATH];
    char amiga_path[AMIGAFS_MAX_PATH];
    AmigaAttr attr;
    LONG unit;
    UWORD st;

    if (!br_str(r, path, sizeof(path)))
        return AMIGAFS_ERR_PROTO;

    if (is_root_path(path)) {
        make_root_attr(&attr);
        bw_attr(w, &attr);
        return AMIGAFS_OK;
    }

    if (disk_ops_parse_virtual(path, &unit)) {
        st = disk_ops_getattr(unit, &attr);
        if (st == AMIGAFS_OK)
            bw_attr(w, &attr);
        return st;
    }

    st = dos_translate_path(path, amiga_path, sizeof(amiga_path));
    if (st != AMIGAFS_OK)
        return st;

    st = dos_getattr(amiga_path, &attr);
    if (st == AMIGAFS_OK)
        bw_attr(w, &attr);
    return st;
}

static UWORD handle_readdir_root(ULONG cursor, BufWriter *entries_w,
                                 ULONG *out_next_cursor, UWORD *out_count)
{
    static char vol_names[DOS_MAX_VOLUMES][AMIGAFS_MAX_NAME];
    ULONG nvols;
    ULONG idx = 0;
    ULONG i;
    UWORD count = 0;
    ULONG next_cursor = 0;

    nvols = dos_list_volumes(vol_names, DOS_MAX_VOLUMES);

    /* Emit mounted AmigaDOS volumes as directories (no floppy motor spin-up). */
    for (i = 0; i < nvols; i++) {
        if (idx < cursor) {
            idx++;
            continue;
        }
        {
            AmigaAttr attr;
            ULONG nlen = (ULONG)strlen(vol_names[i]);
            ULONG need = AMIGAFS_ATTR_LEN + 2 + nlen;
            if (bw_remaining(entries_w) < need) {
                next_cursor = idx;
                goto done;
            }
            memset(&attr, 0, sizeof(attr));
            attr.type  = AMIGAFS_TYPE_DIR;
            attr.mode  = 0755;
            attr.mtime = AMIGAFS_AMIGA_EPOCH_OFFSET;
            bw_attr(entries_w, &attr);
            bw_str(entries_w, vol_names[i]);
            count++;
            idx++;
        }
    }

    /* Emit virtual raw floppy images (DF0.adf .. DF3.adf) for detected units. */
    for (i = 0; i < DISK_MAX_UNITS; i++) {
        if (!disk_ops_unit_present((LONG)i))
            continue;
        if (idx < cursor) {
            idx++;
            continue;
        }
        {
            AmigaAttr attr;
            const char *vname = disk_ops_virtual_name((LONG)i);
            ULONG nlen = (ULONG)strlen(vname);
            ULONG need = AMIGAFS_ATTR_LEN + 2 + nlen;
            if (bw_remaining(entries_w) < need) {
                next_cursor = idx;
                goto done;
            }
            if (disk_ops_getattr((LONG)i, &attr) == AMIGAFS_OK) {
                bw_attr(entries_w, &attr);
                bw_str(entries_w, vname);
                count++;
            }
            idx++;
        }
    }

done:
    *out_next_cursor = next_cursor;
    *out_count       = count;
    return AMIGAFS_OK;
}

static UWORD handle_readdir(BufReader *r, BufWriter *w)
{
    char path[AMIGAFS_MAX_PATH];
    char amiga_path[AMIGAFS_MAX_PATH];
    ULONG cursor = 0;
    ULONG next_cursor = 0;
    UWORD count = 0;
    BufWriter entries_w;
    BufWriter hdr_w;
    UWORD st;

    if (!br_str(r, path, sizeof(path)) || !br_u32(r, &cursor))
        return AMIGAFS_ERR_PROTO;

    if (w->cap < 6)
        return AMIGAFS_ERR_NOMEM;

    bw_init(&entries_w, w->buf + 6, w->cap - 6);

    if (is_root_path(path)) {
        st = handle_readdir_root(cursor, &entries_w, &next_cursor, &count);
    } else if (disk_ops_parse_virtual(path, NULL)) {
        return AMIGAFS_ERR_NOTDIR;
    } else {
        st = dos_translate_path(path, amiga_path, sizeof(amiga_path));
        if (st != AMIGAFS_OK)
            return st;
        st = dos_readdir(amiga_path, cursor, &entries_w, &next_cursor, &count);
    }

    if (st != AMIGAFS_OK)
        return st;

    bw_init(&hdr_w, w->buf, 6);
    bw_u32(&hdr_w, next_cursor);
    bw_u16(&hdr_w, count);
    w->pos = 6 + entries_w.pos;
    return AMIGAFS_OK;
}

static UWORD handle_open_op(BufReader *r, BufWriter *w)
{
    char path[AMIGAFS_MAX_PATH];
    char amiga_path[AMIGAFS_MAX_PATH];
    ULONG open_flags = 0;
    ULONG hid = 0;
    AmigaAttr attr;
    LONG unit;
    UWORD st;

    if (!br_str(r, path, sizeof(path)) || !br_u32(r, &open_flags))
        return AMIGAFS_ERR_PROTO;

    if (is_root_path(path))
        return AMIGAFS_ERR_ISDIR;

    if (disk_ops_parse_virtual(path, &unit)) {
        st = handle_open_disk(unit, open_flags, &hid, &attr);
    } else {
        st = dos_translate_path(path, amiga_path, sizeof(amiga_path));
        if (st != AMIGAFS_OK)
            return st;
        st = handle_open_dos(amiga_path, open_flags, &hid, &attr);
    }

    if (st == AMIGAFS_OK) {
        bw_u32(w, hid);
        bw_attr(w, &attr);
    }
    return st;
}

static UWORD handle_close_op(BufReader *r)
{
    ULONG hid = 0;
    if (!br_u32(r, &hid))
        return AMIGAFS_ERR_PROTO;
    return handle_close(hid);
}

static UWORD handle_read_op(BufReader *r, BufWriter *w)
{
    ULONG hid = 0;
    ULONG offset = 0;
    ULONG length = 0;
    ULONG got = 0;
    BufWriter len_w;
    UWORD st;

    if (!br_u32(r, &hid) || !br_u32(r, &offset) || !br_u32(r, &length))
        return AMIGAFS_ERR_PROTO;

    if (w->cap < 4)
        return AMIGAFS_ERR_NOMEM;
    if (length > w->cap - 4)
        length = w->cap - 4;
    if (length > AMIGAFS_MAX_CHUNK)
        length = AMIGAFS_MAX_CHUNK;

    st = handle_read(hid, offset, length, w->buf + 4, &got);
    if (st != AMIGAFS_OK)
        return st;

    bw_init(&len_w, w->buf, 4);
    bw_u32(&len_w, got);
    w->pos = 4 + got;
    return AMIGAFS_OK;
}

static UWORD handle_write_op(BufReader *r, BufWriter *w)
{
    ULONG hid = 0;
    ULONG offset = 0;
    const UBYTE *data = NULL;
    ULONG data_len = 0;
    ULONG written = 0;
    UWORD st;

    if (!br_u32(r, &hid) || !br_u32(r, &offset) || !br_bytes_ptr(r, &data, &data_len))
        return AMIGAFS_ERR_PROTO;

    st = handle_write(hid, offset, data, data_len, &written);
    if (st == AMIGAFS_OK)
        bw_u32(w, written);
    return st;
}

static UWORD handle_flush_op(BufReader *r)
{
    ULONG hid = 0;
    if (!br_u32(r, &hid))
        return AMIGAFS_ERR_PROTO;
    return handle_flush(hid);
}

static UWORD handle_truncate_op(BufReader *r)
{
    char path[AMIGAFS_MAX_PATH];
    char amiga_path[AMIGAFS_MAX_PATH];
    ULONG size = 0;
    LONG unit;
    UWORD st;

    if (!br_str(r, path, sizeof(path)) || !br_u32(r, &size))
        return AMIGAFS_ERR_PROTO;

    if (is_root_path(path))
        return AMIGAFS_ERR_ISDIR;

    /*
     * Allow cp/dd/Dolphin O_TRUNC on DF0.adf..DF3.adf as a validated no-op
     * so overwriting a floppy image works seamlessly from Linux file managers.
     */
    if (disk_ops_parse_virtual(path, &unit)) {
        AmigaAttr attr;
        st = disk_ops_getattr(unit, &attr);
        if (st != AMIGAFS_OK)
            return st;
        if (attr.flags & AMIGAFS_ATTR_NO_DISK)
            return AMIGAFS_ERR_NOMEDIUM;
        if (attr.flags & AMIGAFS_ATTR_READONLY)
            return AMIGAFS_ERR_ROFS;
        if (size > attr.size)
            return AMIGAFS_ERR_NOSPC;
        return AMIGAFS_OK;
    }

    st = dos_translate_path(path, amiga_path, sizeof(amiga_path));
    if (st != AMIGAFS_OK)
        return st;
    return dos_truncate(amiga_path, size);
}

static UWORD handle_simple_path_op(UWORD op, BufReader *r)
{
    char path[AMIGAFS_MAX_PATH];
    char amiga_path[AMIGAFS_MAX_PATH];
    UWORD st;

    if (!br_str(r, path, sizeof(path)))
        return AMIGAFS_ERR_PROTO;

    if (is_root_path(path) || disk_ops_parse_virtual(path, NULL))
        return AMIGAFS_ERR_ROFS;

    st = dos_translate_path(path, amiga_path, sizeof(amiga_path));
    if (st != AMIGAFS_OK)
        return st;

    switch (op) {
    case AMIGAFS_OP_MKDIR:  return dos_mkdir(amiga_path);
    case AMIGAFS_OP_UNLINK: return dos_unlink(amiga_path);
    case AMIGAFS_OP_RMDIR:  return dos_rmdir(amiga_path);
    default:                return AMIGAFS_ERR_NOSYS;
    }
}

static UWORD handle_rename_op(BufReader *r)
{
    char old_p[AMIGAFS_MAX_PATH];
    char new_p[AMIGAFS_MAX_PATH];
    char old_amiga[AMIGAFS_MAX_PATH];
    char new_amiga[AMIGAFS_MAX_PATH];
    UWORD st;

    if (!br_str(r, old_p, sizeof(old_p)) || !br_str(r, new_p, sizeof(new_p)))
        return AMIGAFS_ERR_PROTO;

    if (is_root_path(old_p) || is_root_path(new_p) ||
        disk_ops_parse_virtual(old_p, NULL) || disk_ops_parse_virtual(new_p, NULL))
        return AMIGAFS_ERR_ROFS;

    st = dos_translate_path(old_p, old_amiga, sizeof(old_amiga));
    if (st != AMIGAFS_OK)
        return st;
    st = dos_translate_path(new_p, new_amiga, sizeof(new_amiga));
    if (st != AMIGAFS_OK)
        return st;

    return dos_rename(old_amiga, new_amiga);
}

static UWORD handle_setattr_op(BufReader *r)
{
    char path[AMIGAFS_MAX_PATH];
    char amiga_path[AMIGAFS_MAX_PATH];
    ULONG mask = 0;
    ULONG mtime = 0;
    UWORD mode = 0;
    UWORD pad = 0;
    ULONG size = 0;
    LONG unit;
    UWORD st;

    if (!br_str(r, path, sizeof(path)) ||
        !br_u32(r, &mask) ||
        !br_u32(r, &mtime) ||
        !br_u16(r, &mode) ||
        !br_u16(r, &pad) ||
        !br_u32(r, &size))
        return AMIGAFS_ERR_PROTO;

    if (is_root_path(path))
        return AMIGAFS_ERR_ROFS;

    if (disk_ops_parse_virtual(path, &unit)) {
        AmigaAttr attr;
        st = disk_ops_getattr(unit, &attr);
        if (st != AMIGAFS_OK)
            return st;
        if (attr.flags & AMIGAFS_ATTR_NO_DISK)
            return AMIGAFS_ERR_NOMEDIUM;
        if ((mask & AMIGAFS_SETATTR_SIZE) && size > attr.size)
            return AMIGAFS_ERR_NOSPC;
        return AMIGAFS_OK;
    }

    st = dos_translate_path(path, amiga_path, sizeof(amiga_path));
    if (st != AMIGAFS_OK)
        return st;
    return dos_setattr(amiga_path, mask, mtime, mode, size);
}

static UWORD handle_statfs_op(BufReader *r, BufWriter *w)
{
    char path[AMIGAFS_MAX_PATH];
    char amiga_path[AMIGAFS_MAX_PATH];
    ULONG bsize = 512, total = 1760, free_b = 1760;
    LONG unit;
    UWORD st;

    if (!br_str(r, path, sizeof(path)))
        return AMIGAFS_ERR_PROTO;

    if (is_root_path(path)) {
        if (dos_statfs("SYS:", &bsize, &total, &free_b) != AMIGAFS_OK &&
            dos_statfs("RAM:", &bsize, &total, &free_b) != AMIGAFS_OK) {
            bsize  = 512;
            total  = 2048;
            free_b = 1024;
        }
        st = AMIGAFS_OK;
    } else if (disk_ops_parse_virtual(path, &unit)) {
        AmigaAttr attr;
        bsize = AMIGAFS_ADF_SECTOR_SIZE;
        if (disk_ops_getattr(unit, &attr) == AMIGAFS_OK && attr.size > 0)
            total = attr.size / AMIGAFS_ADF_SECTOR_SIZE;
        else
            total = AMIGAFS_ADF_DD_DISK_SIZE / AMIGAFS_ADF_SECTOR_SIZE;
        free_b = 0;
        st = AMIGAFS_OK;
    } else {
        st = dos_translate_path(path, amiga_path, sizeof(amiga_path));
        if (st != AMIGAFS_OK)
            return st;
        st = dos_statfs(amiga_path, &bsize, &total, &free_b);
    }

    if (st == AMIGAFS_OK) {
        bw_u32(w, bsize);
        bw_u32(w, total);
        bw_u32(w, free_b);
    }
    return st;
}

UWORD handler_dispatch(UWORD op,
                       const UBYTE *req_body, ULONG req_len,
                       UBYTE *resp_body, ULONG resp_cap,
                       ULONG *out_body_len,
                       BOOL verbose)
{
    BufReader r;
    BufWriter w;
    UWORD status;

    br_init(&r, req_body, req_len);
    bw_init(&w, resp_body, resp_cap);

    switch (op) {
    case AMIGAFS_OP_HELLO:    status = handle_hello(&r, &w); break;
    case AMIGAFS_OP_PING:     status = AMIGAFS_OK; break;
    case AMIGAFS_OP_GETATTR:  status = handle_getattr(&r, &w); break;
    case AMIGAFS_OP_READDIR:  status = handle_readdir(&r, &w); break;
    case AMIGAFS_OP_OPEN:     status = handle_open_op(&r, &w); break;
    case AMIGAFS_OP_CLOSE:    status = handle_close_op(&r); break;
    case AMIGAFS_OP_READ:     status = handle_read_op(&r, &w); break;
    case AMIGAFS_OP_WRITE:    status = handle_write_op(&r, &w); break;
    case AMIGAFS_OP_FLUSH:    status = handle_flush_op(&r); break;
    case AMIGAFS_OP_TRUNCATE: status = handle_truncate_op(&r); break;
    case AMIGAFS_OP_MKDIR:
    case AMIGAFS_OP_UNLINK:
    case AMIGAFS_OP_RMDIR:    status = handle_simple_path_op(op, &r); break;
    case AMIGAFS_OP_RENAME:   status = handle_rename_op(&r); break;
    case AMIGAFS_OP_SETATTR:  status = handle_setattr_op(&r); break;
    case AMIGAFS_OP_STATFS:   status = handle_statfs_op(&r, &w); break;
    default:                  status = AMIGAFS_ERR_NOSYS; break;
    }

    if (w.overflow) {
        status = AMIGAFS_ERR_NOMEM;
        w.pos  = 0;
    }

    if (status != AMIGAFS_OK)
        w.pos = 0;

    if (verbose)
        Printf((CONST_STRPTR)"amigafsd: op=%ld req=%ld -> st=%ld resp=%ld\n",
               (LONG)op, (LONG)req_len, (LONG)status, (LONG)w.pos);

    *out_body_len = w.pos;
    return status;
}
