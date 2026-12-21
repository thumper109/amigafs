/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * open_files.c - Open handle table for AmigaDOS files and virtual raw disks.
 */

#include <exec/types.h>
#include <dos/dos.h>
#include <proto/dos.h>

#include <string.h>

#include "open_files.h"
#include "dos_ops.h"
#include "disk_ops.h"

typedef enum {
    HK_FREE = 0,
    HK_DOS,
    HK_DISK
} HandleKind;

typedef struct {
    HandleKind kind;
    ULONG      id;
    BOOL       writable;
    /* HK_DOS */
    BPTR       fh;
    ULONG      cur_pos;
    /* HK_DISK */
    LONG       unit;
} OpenHandle;

static OpenHandle table[AMIGAFS_MAX_HANDLES];
static ULONG      next_gen = 1;

static OpenHandle *alloc_slot(ULONG *out_id)
{
    ULONG i;
    for (i = 0; i < AMIGAFS_MAX_HANDLES; i++) {
        if (table[i].kind == HK_FREE) {
            ULONG hid = (next_gen++ << 8) | (i & 0xFF);
            if (hid == 0)
                hid = (next_gen++ << 8) | (i & 0xFF);
            memset(&table[i], 0, sizeof(table[i]));
            table[i].id = hid;
            *out_id = hid;
            return &table[i];
        }
    }
    return NULL;
}

static OpenHandle *find_slot(ULONG handle_id)
{
    ULONG idx = handle_id & 0xFF;
    if (handle_id == 0 || idx >= AMIGAFS_MAX_HANDLES)
        return NULL;
    if (table[idx].kind == HK_FREE || table[idx].id != handle_id)
        return NULL;
    return &table[idx];
}

void handles_init(void)
{
    memset(table, 0, sizeof(table));
    next_gen = 1;
}

void handles_close_all(void)
{
    ULONG i;
    for (i = 0; i < AMIGAFS_MAX_HANDLES; i++) {
        if (table[i].kind == HK_DOS) {
            if (table[i].fh)
                Close(table[i].fh);
            table[i].kind = HK_FREE;
            table[i].fh   = 0;
        } else if (table[i].kind == HK_DISK) {
            disk_ops_close(table[i].unit, table[i].writable);
            table[i].kind = HK_FREE;
        }
    }
    disk_ops_release_all();
}

UWORD handle_open_dos(const char *amiga_path, ULONG open_flags,
                      ULONG *out_handle, AmigaAttr *out_attr)
{
    ULONG acc      = open_flags & AMIGAFS_O_ACCMODE;
    BOOL  want_wr  = (acc == AMIGAFS_O_WRONLY || acc == AMIGAFS_O_RDWR);
    BOOL  want_cr  = ((open_flags & AMIGAFS_O_CREAT) != 0);
    BOOL  want_tr  = ((open_flags & AMIGAFS_O_TRUNC) != 0);
    BOOL  want_ex  = ((open_flags & AMIGAFS_O_EXCL) != 0);
    AmigaAttr existing;
    BOOL  exists;
    UWORD st;
    LONG  dos_mode;
    BPTR  fh;
    OpenHandle *slot;
    ULONG hid = 0;

    st = dos_getattr(amiga_path, &existing);
    if (st == AMIGAFS_OK) {
        if (existing.type == AMIGAFS_TYPE_DIR)
            return AMIGAFS_ERR_ISDIR;
        exists = TRUE;
    } else if (st == AMIGAFS_ERR_NOENT) {
        exists = FALSE;
    } else {
        return st;
    }

    if (want_cr && want_ex && exists)
        return AMIGAFS_ERR_EXIST;
    if (!want_cr && !exists)
        return AMIGAFS_ERR_NOENT;

    slot = alloc_slot(&hid);
    if (!slot)
        return AMIGAFS_ERR_NOMEM;

    if (want_tr && (want_wr || want_cr)) {
        dos_mode = MODE_NEWFILE;
    } else if (want_wr || want_cr) {
        dos_mode = MODE_READWRITE;
    } else {
        dos_mode = MODE_OLDFILE;
    }

    fh = Open((CONST_STRPTR)amiga_path, dos_mode);
    if (!fh) {
        LONG err = IoErr();
        /* Some older handlers reject MODE_READWRITE; fall back to MODE_OLDFILE. */
        if (dos_mode == MODE_READWRITE && exists) {
            fh = Open((CONST_STRPTR)amiga_path, MODE_OLDFILE);
            if (!fh)
                err = IoErr();
        }
        if (!fh) {
            slot->kind = HK_FREE;
            return dos_ioerr_to_status(err);
        }
    }

    slot->kind     = HK_DOS;
    slot->fh       = fh;
    slot->writable = want_wr;
    slot->cur_pos  = 0;

    /* Populate returned Attr (refresh if newly created/truncated). */
    if (!exists || want_tr) {
        memset(out_attr, 0, sizeof(*out_attr));
        out_attr->type = AMIGAFS_TYPE_FILE;
        out_attr->mode = 0664;
        out_attr->size = 0;
        {
            struct DateStamp ds;
            DateStamp(&ds);
            out_attr->mtime = dos_datestamp_to_unix(&ds);
        }
    } else {
        *out_attr = existing;
    }

    *out_handle = hid;
    return AMIGAFS_OK;
}

UWORD handle_open_disk(LONG unit, ULONG open_flags,
                       ULONG *out_handle, AmigaAttr *out_attr)
{
    ULONG acc     = open_flags & AMIGAFS_O_ACCMODE;
    BOOL  want_wr = (acc == AMIGAFS_O_WRONLY || acc == AMIGAFS_O_RDWR);
    OpenHandle *slot;
    ULONG hid = 0;
    UWORD st;

    slot = alloc_slot(&hid);
    if (!slot)
        return AMIGAFS_ERR_NOMEM;

    st = disk_ops_open(unit, want_wr);
    if (st != AMIGAFS_OK) {
        slot->kind = HK_FREE;
        return st;
    }

    st = disk_ops_getattr(unit, out_attr);
    if (st != AMIGAFS_OK) {
        disk_ops_close(unit, want_wr);
        slot->kind = HK_FREE;
        return st;
    }

    slot->kind     = HK_DISK;
    slot->unit     = unit;
    slot->writable = want_wr;

    *out_handle = hid;
    return AMIGAFS_OK;
}

UWORD handle_close(ULONG handle_id)
{
    OpenHandle *slot = find_slot(handle_id);
    if (!slot)
        return AMIGAFS_ERR_BADF;

    if (slot->kind == HK_DOS) {
        if (slot->fh)
            Close(slot->fh);
        slot->fh = 0;
    } else if (slot->kind == HK_DISK) {
        disk_ops_close(slot->unit, slot->writable);
    }

    slot->kind = HK_FREE;
    slot->id   = 0;
    return AMIGAFS_OK;
}

UWORD handle_read(ULONG handle_id, ULONG offset, ULONG length,
                  UBYTE *dst, ULONG *out_got)
{
    OpenHandle *slot = find_slot(handle_id);
    *out_got = 0;

    if (!slot)
        return AMIGAFS_ERR_BADF;

    if (length > AMIGAFS_MAX_CHUNK)
        length = AMIGAFS_MAX_CHUNK;

    if (slot->kind == HK_DISK) {
        return disk_ops_read(slot->unit, offset, length, dst, out_got);
    }

    if (slot->cur_pos != offset) {
        LONG prev = Seek(slot->fh, (LONG)offset, OFFSET_BEGINNING);
        if (prev < 0) {
            LONG err = IoErr();
            /* Seeking at/past EOF yields 0 bytes (POSIX EOF), not EIO. */
            if (err == ERROR_SEEK_ERROR) {
                *out_got = 0;
                return AMIGAFS_OK;
            }
            return dos_ioerr_to_status(err);
        }
        slot->cur_pos = offset;
    }

    if (length == 0)
        return AMIGAFS_OK;

    {
        LONG n = Read(slot->fh, dst, (LONG)length);
        if (n < 0)
            return dos_ioerr_to_status(IoErr());
        slot->cur_pos += (ULONG)n;
        *out_got       = (ULONG)n;
    }
    return AMIGAFS_OK;
}

UWORD handle_write(ULONG handle_id, ULONG offset, const UBYTE *src,
                   ULONG length, ULONG *out_written)
{
    OpenHandle *slot = find_slot(handle_id);
    *out_written = 0;

    if (!slot)
        return AMIGAFS_ERR_BADF;

    if (length > AMIGAFS_MAX_CHUNK)
        length = AMIGAFS_MAX_CHUNK;

    if (slot->kind == HK_DISK) {
        return disk_ops_write(slot->unit, offset, src, length, out_written);
    }

    if (slot->cur_pos != offset) {
        LONG prev = Seek(slot->fh, (LONG)offset, OFFSET_BEGINNING);
        if (prev < 0) {
            /* Extend file if writing past current EOF (e.g. random-offset write). */
            if (SetFileSize(slot->fh, (LONG)offset, OFFSET_BEGINNING) < 0)
                return dos_ioerr_to_status(IoErr());
            if (Seek(slot->fh, (LONG)offset, OFFSET_BEGINNING) < 0)
                return dos_ioerr_to_status(IoErr());
        }
        slot->cur_pos = offset;
    }

    if (length == 0)
        return AMIGAFS_OK;

    {
        LONG n = Write(slot->fh, (APTR)src, (LONG)length);
        if (n < 0)
            return dos_ioerr_to_status(IoErr());
        slot->cur_pos += (ULONG)n;
        *out_written   = (ULONG)n;
    }
    return AMIGAFS_OK;
}

UWORD handle_flush(ULONG handle_id)
{
    OpenHandle *slot = find_slot(handle_id);
    if (!slot)
        return AMIGAFS_ERR_BADF;

    if (slot->kind == HK_DISK)
        return disk_ops_flush(slot->unit);

    Flush(slot->fh);
    return AMIGAFS_OK;
}
