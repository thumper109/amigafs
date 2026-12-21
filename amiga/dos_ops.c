/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * dos_ops.c - AmigaOS V37+ dos.library filesystem operations for amigafsd.
 */

#include <exec/types.h>
#include <exec/memory.h>
#include <dos/dos.h>
#include <dos/dosextens.h>
#include <proto/exec.h>
#include <proto/dos.h>

#include <string.h>

#include "dos_ops.h"

UWORD dos_ioerr_to_status(LONG ioerr)
{
    switch (ioerr) {
    case 0:
        return AMIGAFS_OK;
    case ERROR_OBJECT_NOT_FOUND:
    case ERROR_DIR_NOT_FOUND:
    case ERROR_DEVICE_NOT_MOUNTED:
        return AMIGAFS_ERR_NOENT;
    case ERROR_OBJECT_EXISTS:
        return AMIGAFS_ERR_EXIST;
    case ERROR_OBJECT_IN_USE:
        return AMIGAFS_ERR_BUSY;
    case ERROR_DISK_FULL:
        return AMIGAFS_ERR_NOSPC;
    case ERROR_DISK_WRITE_PROTECTED:
        return AMIGAFS_ERR_ROFS;
    case ERROR_WRITE_PROTECTED:
    case ERROR_DELETE_PROTECTED:
    case ERROR_READ_PROTECTED:
        return AMIGAFS_ERR_ACCES;
    case ERROR_DIRECTORY_NOT_EMPTY:
        return AMIGAFS_ERR_NOTEMPTY;
    case ERROR_NO_FREE_STORE:
        return AMIGAFS_ERR_NOMEM;
    case ERROR_NO_DISK:
    case ERROR_NOT_A_DOS_DISK:
        return AMIGAFS_ERR_NOMEDIUM;
    case ERROR_RENAME_ACROSS_DEVICES:
        return AMIGAFS_ERR_EXDEV;
    case ERROR_OBJECT_WRONG_TYPE:
        return AMIGAFS_ERR_INVAL;
    case ERROR_INVALID_COMPONENT_NAME:
    case ERROR_BAD_STREAM_NAME:
    case ERROR_SEEK_ERROR:
        return AMIGAFS_ERR_INVAL;
    default:
        return AMIGAFS_ERR_IO;
    }
}

ULONG dos_datestamp_to_unix(const struct DateStamp *ds)
{
    ULONG secs = AMIGAFS_AMIGA_EPOCH_OFFSET;
    if (ds->ds_Days > 0)
        secs += (ULONG)ds->ds_Days * 86400UL;
    if (ds->ds_Minute > 0)
        secs += (ULONG)ds->ds_Minute * 60UL;
    if (ds->ds_Tick > 0)
        secs += (ULONG)ds->ds_Tick / (ULONG)TICKS_PER_SECOND;
    return secs;
}

void dos_unix_to_datestamp(ULONG unix_ts, struct DateStamp *ds)
{
    ULONG delta;
    if (unix_ts <= AMIGAFS_AMIGA_EPOCH_OFFSET) {
        ds->ds_Days   = 0;
        ds->ds_Minute = 0;
        ds->ds_Tick   = 0;
        return;
    }
    delta         = unix_ts - AMIGAFS_AMIGA_EPOCH_OFFSET;
    ds->ds_Days   = (LONG)(delta / 86400UL);
    delta        %= 86400UL;
    ds->ds_Minute = (LONG)(delta / 60UL);
    ds->ds_Tick   = (LONG)((delta % 60UL) * (ULONG)TICKS_PER_SECOND);
}

void dos_fib_to_attr(const struct FileInfoBlock *fib, AmigaAttr *attr)
{
    LONG prot = fib->fib_Protection;
    BOOL is_dir = (fib->fib_DirEntryType > 0);
    UWORD perms = 0;

    memset(attr, 0, sizeof(*attr));

    /* AmigaDOS R/W/E/D bits are active-low (0 = permitted, 1 = denied). */
    if (!(prot & FIBF_READ))
        perms |= 0444;
    if (!(prot & FIBF_WRITE))
        perms |= 0220;
    if (!(prot & FIBF_EXECUTE) || is_dir)
        perms |= 0111;

    if (is_dir) {
        attr->type   = AMIGAFS_TYPE_DIR;
        attr->mode   = (UWORD)(perms | 0555);
        attr->size   = 0;
        attr->blocks = 0;
    } else {
        ULONG fsize  = (ULONG)fib->fib_Size;
        attr->type   = AMIGAFS_TYPE_FILE;
        attr->mode   = (UWORD)(perms ? perms : 0444);
        attr->size   = fsize;
        attr->blocks = (fsize / 512UL) + ((fsize & 511UL) ? 1UL : 0UL);
    }

    if (prot & FIBF_WRITE)
        attr->flags |= AMIGAFS_ATTR_READONLY;

    attr->mtime    = dos_datestamp_to_unix(&fib->fib_Date);
    attr->reserved = 0;
}

LONG dos_posix_to_prot(UWORD mode)
{
    LONG prot = 0;
    if (!(mode & 0400))
        prot |= FIBF_READ;
    if (!(mode & 0200))
        prot |= (FIBF_WRITE | FIBF_DELETE);
    if (!(mode & 0100))
        prot |= FIBF_EXECUTE;
    return prot;
}

UWORD dos_translate_path(const char *posix_path, char *amiga_out, ULONG out_cap)
{
    const char *p;
    const char *seg_start;
    ULONG out_len = 0;
    BOOL first_seg = TRUE;

    if (!posix_path || posix_path[0] != '/')
        return AMIGAFS_ERR_INVAL;

    p = posix_path + 1;
    while (*p == '/')
        p++;

    if (*p == '\0')
        return AMIGAFS_ERR_INVAL;

    while (*p != '\0') {
        ULONG seg_len;
        seg_start = p;
        while (*p != '\0' && *p != '/') {
            /* Disallow ':' so clients cannot escape the volume prefix. */
            if (*p == ':')
                return AMIGAFS_ERR_INVAL;
            p++;
        }
        seg_len = (ULONG)(p - seg_start);

        /* Reject '.' and '..' path components. */
        if ((seg_len == 1 && seg_start[0] == '.') ||
            (seg_len == 2 && seg_start[0] == '.' && seg_start[1] == '.'))
            return AMIGAFS_ERR_INVAL;

        if (first_seg) {
            if (out_len + seg_len + 2 > out_cap)
                return AMIGAFS_ERR_INVAL;
            memcpy(amiga_out + out_len, seg_start, seg_len);
            out_len += seg_len;
            amiga_out[out_len++] = ':';
            first_seg = FALSE;
        } else {
            BOOL need_slash = (out_len > 0 && amiga_out[out_len - 1] != ':');
            if (out_len + (need_slash ? 1 : 0) + seg_len + 1 > out_cap)
                return AMIGAFS_ERR_INVAL;
            if (need_slash)
                amiga_out[out_len++] = '/';
            memcpy(amiga_out + out_len, seg_start, seg_len);
            out_len += seg_len;
        }

        while (*p == '/')
            p++;
    }

    amiga_out[out_len] = '\0';
    return AMIGAFS_OK;
}

ULONG dos_list_volumes(char names[][AMIGAFS_MAX_NAME], ULONG max_vols)
{
    struct DosList *dl;
    ULONG count = 0;

    dl = LockDosList(LDF_VOLUMES | LDF_READ);
    while ((dl = NextDosEntry(dl, LDF_VOLUMES)) != NULL) {
        if (count >= max_vols)
            break;
        /* Skip ejected volumes kept in DosList only because of open locks/assigns. */
        if (dl->dol_Task == NULL)
            continue;
        if (dl->dol_Name != 0) {
            const UBYTE *bstr = (const UBYTE *)BADDR(dl->dol_Name);
            ULONG len = bstr[0];
            if (len > 0 && len < AMIGAFS_MAX_NAME) {
                memcpy(names[count], bstr + 1, len);
                names[count][len] = '\0';
                count++;
            }
        }
    }
    UnLockDosList(LDF_VOLUMES | LDF_READ);
    return count;
}

UWORD dos_getattr(const char *amiga_path, AmigaAttr *attr)
{
    BPTR lock;
    struct FileInfoBlock *fib;
    UWORD status = AMIGAFS_OK;

    fib = (struct FileInfoBlock *)AllocDosObject(DOS_FIB, NULL);
    if (!fib)
        return AMIGAFS_ERR_NOMEM;

    lock = Lock((CONST_STRPTR)amiga_path, ACCESS_READ);
    if (!lock) {
        status = dos_ioerr_to_status(IoErr());
        FreeDosObject(DOS_FIB, fib);
        return status;
    }

    if (!Examine(lock, fib)) {
        status = dos_ioerr_to_status(IoErr());
    } else {
        dos_fib_to_attr(fib, attr);
    }

    UnLock(lock);
    FreeDosObject(DOS_FIB, fib);
    return status;
}

UWORD dos_readdir(const char *amiga_path, ULONG cursor,
                  BufWriter *entries_w, ULONG *out_next_cursor, UWORD *out_count)
{
    BPTR lock;
    struct FileInfoBlock *fib;
    ULONG idx = 0;
    UWORD count = 0;
    ULONG next_cursor = 0;
    UWORD status = AMIGAFS_OK;

    *out_next_cursor = 0;
    *out_count       = 0;

    fib = (struct FileInfoBlock *)AllocDosObject(DOS_FIB, NULL);
    if (!fib)
        return AMIGAFS_ERR_NOMEM;

    lock = Lock((CONST_STRPTR)amiga_path, ACCESS_READ);
    if (!lock) {
        status = dos_ioerr_to_status(IoErr());
        FreeDosObject(DOS_FIB, fib);
        return status;
    }

    if (!Examine(lock, fib)) {
        status = dos_ioerr_to_status(IoErr());
        UnLock(lock);
        FreeDosObject(DOS_FIB, fib);
        return status;
    }

    if (fib->fib_DirEntryType <= 0) {
        UnLock(lock);
        FreeDosObject(DOS_FIB, fib);
        return AMIGAFS_ERR_NOTDIR;
    }

    while (ExNext(lock, fib)) {
        if (idx < cursor) {
            idx++;
            continue;
        }
        {
            AmigaAttr attr;
            ULONG nlen = (ULONG)strlen((const char *)fib->fib_FileName);
            ULONG need = AMIGAFS_ATTR_LEN + 2 + nlen;

            if (bw_remaining(entries_w) < need) {
                /* Page is full; let client resume at idx. */
                next_cursor = idx;
                break;
            }
            dos_fib_to_attr(fib, &attr);
            bw_attr(entries_w, &attr);
            bw_str(entries_w, (const char *)fib->fib_FileName);
            count++;
            idx++;
        }
    }

    if (next_cursor == 0) {
        LONG err = IoErr();
        if (err != 0 && err != ERROR_NO_MORE_ENTRIES)
            status = dos_ioerr_to_status(err);
    }

    UnLock(lock);
    FreeDosObject(DOS_FIB, fib);

    *out_next_cursor = next_cursor;
    *out_count       = count;
    return status;
}

UWORD dos_mkdir(const char *amiga_path)
{
    BPTR lock = CreateDir((CONST_STRPTR)amiga_path);
    if (!lock)
        return dos_ioerr_to_status(IoErr());
    UnLock(lock);
    return AMIGAFS_OK;
}

UWORD dos_unlink(const char *amiga_path)
{
    AmigaAttr attr;
    UWORD st = dos_getattr(amiga_path, &attr);
    if (st != AMIGAFS_OK)
        return st;
    if (attr.type == AMIGAFS_TYPE_DIR)
        return AMIGAFS_ERR_ISDIR;

    if (!DeleteFile((CONST_STRPTR)amiga_path))
        return dos_ioerr_to_status(IoErr());
    return AMIGAFS_OK;
}

UWORD dos_rmdir(const char *amiga_path)
{
    AmigaAttr attr;
    UWORD st = dos_getattr(amiga_path, &attr);
    if (st != AMIGAFS_OK)
        return st;
    if (attr.type != AMIGAFS_TYPE_DIR)
        return AMIGAFS_ERR_NOTDIR;

    if (!DeleteFile((CONST_STRPTR)amiga_path))
        return dos_ioerr_to_status(IoErr());
    return AMIGAFS_OK;
}

UWORD dos_rename(const char *old_amiga, const char *new_amiga)
{
    if (!Rename((CONST_STRPTR)old_amiga, (CONST_STRPTR)new_amiga))
        return dos_ioerr_to_status(IoErr());
    return AMIGAFS_OK;
}

UWORD dos_truncate(const char *amiga_path, ULONG new_size)
{
    BPTR fh;
    LONG res;

    fh = Open((CONST_STRPTR)amiga_path, MODE_OLDFILE);
    if (!fh)
        return dos_ioerr_to_status(IoErr());

    res = SetFileSize(fh, (LONG)new_size, OFFSET_BEGINNING);
    if (res < 0) {
        LONG err = IoErr();
        Close(fh);
        return dos_ioerr_to_status(err);
    }

    Close(fh);
    return AMIGAFS_OK;
}

UWORD dos_setattr(const char *amiga_path, ULONG mask, ULONG mtime, UWORD mode, ULONG size)
{
    if (mask & AMIGAFS_SETATTR_SIZE) {
        UWORD st = dos_truncate(amiga_path, size);
        if (st != AMIGAFS_OK)
            return st;
    }

    if (mask & AMIGAFS_SETATTR_MTIME) {
        struct DateStamp ds;
        dos_unix_to_datestamp(mtime, &ds);
        if (!SetFileDate((CONST_STRPTR)amiga_path, &ds)) {
            LONG err = IoErr();
            /* RAM: and some handlers ignore SetFileDate; don't fail on ACTION_NOT_KNOWN. */
            if (err != ERROR_ACTION_NOT_KNOWN)
                return dos_ioerr_to_status(err);
        }
    }

    if (mask & AMIGAFS_SETATTR_MODE) {
        LONG prot = dos_posix_to_prot(mode);
        if (!SetProtection((CONST_STRPTR)amiga_path, prot)) {
            LONG err = IoErr();
            if (err != ERROR_ACTION_NOT_KNOWN)
                return dos_ioerr_to_status(err);
        }
    }

    return AMIGAFS_OK;
}

UWORD dos_statfs(const char *amiga_path, ULONG *block_size, ULONG *total_blocks, ULONG *free_blocks)
{
    BPTR lock;
    struct InfoData *id;
    UWORD status = AMIGAFS_OK;

    id = (struct InfoData *)AllocVec(sizeof(struct InfoData), MEMF_PUBLIC | MEMF_CLEAR);
    if (!id)
        return AMIGAFS_ERR_NOMEM;

    lock = Lock((CONST_STRPTR)amiga_path, ACCESS_READ);
    if (!lock) {
        status = dos_ioerr_to_status(IoErr());
        FreeVec(id);
        return status;
    }

    if (!Info(lock, id)) {
        status = dos_ioerr_to_status(IoErr());
    } else {
        ULONG bsize = (id->id_BytesPerBlock > 0) ? (ULONG)id->id_BytesPerBlock : 512UL;
        ULONG total = (id->id_NumBlocks > 0) ? (ULONG)id->id_NumBlocks : 0UL;
        ULONG used  = (id->id_NumBlocksUsed > 0) ? (ULONG)id->id_NumBlocksUsed : 0UL;
        *block_size   = bsize;
        *total_blocks = total;
        *free_blocks  = (total > used) ? (total - used) : 0UL;
    }

    UnLock(lock);
    FreeVec(id);
    return status;
}
