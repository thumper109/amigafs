/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * disk_ops.c - trackdisk.device virtual raw ADF handler for amigafsd.
 *
 * Supports DF0:..DF3: with both DD (880 KiB) and HD (1.76 MiB) geometries
 * queried via TD_GETGEOMETRY, and uses ETD_* commands with TD_CHANGENUM
 * so mid-transfer disk swaps safely abort instead of corrupting a new disk.
 */

#include <exec/types.h>
#include <exec/memory.h>
#include <exec/io.h>
#include <devices/trackdisk.h>
#include <dos/dos.h>
#include <proto/exec.h>
#include <proto/dos.h>

#include <string.h>

#include "disk_ops.h"

#define MOTOR_IDLE_SECS 2

typedef struct {
    BOOL            present;
    struct MsgPort *port;
    struct IOExtTD *io;
    LONG            open_refs;
    LONG            write_refs;
    BOOL            inhibited;
    BOOL            dirty;
    ULONG           write_chgnum;
    BOOL            motor_active;
    ULONG           idle_secs;
    const char     *dos_name;     /* "DF0:" .. "DF3:" */
    const char     *virt_name;    /* "DF0.adf" .. "DF3.adf" */
} DriveUnit;

static DriveUnit drives[DISK_MAX_UNITS];

/* Single 11264-byte Chip RAM track buffer shared across units (fits DD & HD). */
static UBYTE *track_buf        = NULL;
static BOOL   cache_valid      = FALSE;
static LONG   cache_unit       = -1;
static ULONG  cache_track      = 0;
static ULONG  cache_track_size = 0;
static ULONG  cache_chgnum     = 0;

static const char * const k_dos_names[DISK_MAX_UNITS]  = {
    "DF0:", "DF1:", "DF2:", "DF3:"
};
static const char * const k_virt_names[DISK_MAX_UNITS] = {
    "DF0.adf", "DF1.adf", "DF2.adf", "DF3.adf"
};

static BOOL ascii_streq_ci(const char *a, const char *b)
{
    while (*a && *b) {
        unsigned char ca = (unsigned char)*a++;
        unsigned char cb = (unsigned char)*b++;
        if (ca >= 'A' && ca <= 'Z') ca = (unsigned char)(ca + ('a' - 'A'));
        if (cb >= 'A' && cb <= 'Z') cb = (unsigned char)(cb + ('a' - 'A'));
        if (ca != cb)
            return FALSE;
    }
    return (*a == '\0' && *b == '\0');
}

static UWORD td_err_to_status(BYTE err)
{
    switch (err) {
    case 0:
        return AMIGAFS_OK;
    case TDERR_DiskChanged:
        return AMIGAFS_ERR_NOMEDIUM;
    case TDERR_WriteProt:
        return AMIGAFS_ERR_ROFS;
    case TDERR_NoMem:
        return AMIGAFS_ERR_NOMEM;
    default:
        return AMIGAFS_ERR_IO;
    }
}

static BOOL td_disk_present(DriveUnit *d)
{
    d->io->iotd_Req.io_Command = TD_CHANGESTATE;
    d->io->iotd_Req.io_Flags   = 0;
    DoIO((struct IORequest *)d->io);
    return (d->io->iotd_Req.io_Error == 0 && d->io->iotd_Req.io_Actual == 0);
}

static BOOL td_write_protected(DriveUnit *d)
{
    d->io->iotd_Req.io_Command = TD_PROTSTATUS;
    d->io->iotd_Req.io_Flags   = 0;
    DoIO((struct IORequest *)d->io);
    return (d->io->iotd_Req.io_Error != 0 || d->io->iotd_Req.io_Actual != 0);
}

static ULONG td_changenum(DriveUnit *d)
{
    d->io->iotd_Req.io_Command = TD_CHANGENUM;
    d->io->iotd_Req.io_Flags   = 0;
    DoIO((struct IORequest *)d->io);
    return d->io->iotd_Req.io_Actual;
}

/*
 * Query current disk geometry via V36+ TD_GETGEOMETRY so both 880 KiB DD
 * (11 sectors/track) and 1.76 MiB HD (22 sectors/track) floppies work.
 * Falls back to standard DD geometry if TD_GETGEOMETRY is unsupported.
 */
static UWORD td_get_geometry(DriveUnit *d, ULONG *out_track_size, ULONG *out_disk_size)
{
    struct DriveGeometry geom;

    memset(&geom, 0, sizeof(geom));
    d->io->iotd_Req.io_Command = TD_GETGEOMETRY;
    d->io->iotd_Req.io_Data    = (APTR)&geom;
    d->io->iotd_Req.io_Length  = sizeof(struct DriveGeometry);
    d->io->iotd_Req.io_Flags   = 0;
    DoIO((struct IORequest *)d->io);

    if (d->io->iotd_Req.io_Error == 0 &&
        geom.dg_SectorSize == AMIGAFS_ADF_SECTOR_SIZE &&
        geom.dg_TrackSectors > 0 &&
        geom.dg_TotalSectors > 0) {
        ULONG tsize = geom.dg_TrackSectors * geom.dg_SectorSize;
        ULONG dsize = geom.dg_TotalSectors * geom.dg_SectorSize;
        if (tsize > AMIGAFS_ADF_MAX_TRACK_SIZE)
            return AMIGAFS_ERR_NOSYS;
        *out_track_size = tsize;
        *out_disk_size  = dsize;
        return AMIGAFS_OK;
    }

    *out_track_size = AMIGAFS_ADF_DD_TRACK_SIZE;
    *out_disk_size  = AMIGAFS_ADF_DD_DISK_SIZE;
    return AMIGAFS_OK;
}

static void td_motor_off(DriveUnit *d)
{
    if (!d->present || !d->io)
        return;
    d->io->iotd_Req.io_Command = TD_MOTOR;
    d->io->iotd_Req.io_Length  = 0;
    d->io->iotd_Req.io_Flags   = 0;
    DoIO((struct IORequest *)d->io);
    d->motor_active = FALSE;
    d->idle_secs    = 0;
}

static UWORD td_update(DriveUnit *d)
{
    if (!d->present || !d->io || !d->dirty)
        return AMIGAFS_OK;
    d->io->iotd_Req.io_Command = ETD_UPDATE;
    d->io->iotd_Req.io_Flags   = 0;
    d->io->iotd_Count          = d->write_chgnum;
    d->io->iotd_SecLabel       = 0;
    DoIO((struct IORequest *)d->io);
    d->dirty = FALSE;
    return td_err_to_status(d->io->iotd_Req.io_Error);
}

static void td_clear(DriveUnit *d)
{
    if (!d->present || !d->io)
        return;
    d->io->iotd_Req.io_Command = CMD_CLEAR;
    d->io->iotd_Req.io_Flags   = 0;
    DoIO((struct IORequest *)d->io);
}

static void invalidate_cache_for(LONG unit)
{
    if (cache_valid && cache_unit == unit)
        cache_valid = FALSE;
}

static UWORD load_track(LONG unit, ULONG track, ULONG track_size, ULONG chgnum)
{
    DriveUnit *d = &drives[unit];

    if (cache_valid &&
        cache_unit == unit &&
        cache_track == track &&
        cache_track_size == track_size &&
        cache_chgnum == chgnum) {
        return AMIGAFS_OK;
    }

    d->io->iotd_Req.io_Command = ETD_READ;
    d->io->iotd_Req.io_Data    = (APTR)track_buf;
    d->io->iotd_Req.io_Offset  = track * track_size;
    d->io->iotd_Req.io_Length  = track_size;
    d->io->iotd_Req.io_Flags   = 0;
    d->io->iotd_Count          = chgnum;
    d->io->iotd_SecLabel       = 0;
    DoIO((struct IORequest *)d->io);

    d->motor_active = TRUE;
    d->idle_secs    = 0;

    if (d->io->iotd_Req.io_Error != 0) {
        cache_valid = FALSE;
        return td_err_to_status(d->io->iotd_Req.io_Error);
    }

    cache_valid      = TRUE;
    cache_unit       = unit;
    cache_track      = track;
    cache_track_size = track_size;
    cache_chgnum     = chgnum;
    return AMIGAFS_OK;
}

BOOL disk_ops_init(void)
{
    LONG u;

    memset(drives, 0, sizeof(drives));
    cache_valid = FALSE;

    track_buf = (UBYTE *)AllocMem(AMIGAFS_ADF_MAX_TRACK_SIZE, MEMF_CHIP | MEMF_CLEAR);
    if (!track_buf)
        return FALSE;

    for (u = 0; u < DISK_MAX_UNITS; u++) {
        DriveUnit *d = &drives[u];
        d->dos_name  = k_dos_names[u];
        d->virt_name = k_virt_names[u];

        d->port = CreateMsgPort();
        if (!d->port)
            continue;

        d->io = (struct IOExtTD *)CreateIORequest(d->port, sizeof(struct IOExtTD));
        if (!d->io) {
            DeleteMsgPort(d->port);
            d->port = NULL;
            continue;
        }

        if (OpenDevice((CONST_STRPTR)TD_NAME, (ULONG)u, (struct IORequest *)d->io, 0UL) == 0) {
            d->present = TRUE;
        } else {
            DeleteIORequest((struct IORequest *)d->io);
            DeleteMsgPort(d->port);
            d->io   = NULL;
            d->port = NULL;
        }
    }

    return TRUE;
}

void disk_ops_shutdown(void)
{
    LONG u;

    disk_ops_release_all();

    for (u = 0; u < DISK_MAX_UNITS; u++) {
        DriveUnit *d = &drives[u];
        if (d->present && d->io) {
            td_motor_off(d);
            CloseDevice((struct IORequest *)d->io);
            DeleteIORequest((struct IORequest *)d->io);
            d->io = NULL;
        }
        if (d->port) {
            DeleteMsgPort(d->port);
            d->port = NULL;
        }
        d->present = FALSE;
    }

    if (track_buf) {
        FreeMem(track_buf, AMIGAFS_ADF_MAX_TRACK_SIZE);
        track_buf = NULL;
    }
    cache_valid = FALSE;
}

BOOL disk_ops_unit_present(LONG unit)
{
    if (unit < 0 || unit >= DISK_MAX_UNITS)
        return FALSE;
    return drives[unit].present;
}

const char *disk_ops_virtual_name(LONG unit)
{
    if (unit < 0 || unit >= DISK_MAX_UNITS)
        return "";
    return drives[unit].virt_name;
}

BOOL disk_ops_parse_virtual(const char *posix_path, LONG *out_unit)
{
    LONG u;
    if (!posix_path || posix_path[0] != '/')
        return FALSE;

    for (u = 0; u < DISK_MAX_UNITS; u++) {
        if (drives[u].present && ascii_streq_ci(posix_path + 1, drives[u].virt_name)) {
            if (out_unit)
                *out_unit = u;
            return TRUE;
        }
    }
    return FALSE;
}

UWORD disk_ops_getattr(LONG unit, AmigaAttr *attr)
{
    DriveUnit *d;

    if (unit < 0 || unit >= DISK_MAX_UNITS || !drives[unit].present)
        return AMIGAFS_ERR_NOENT;

    d = &drives[unit];
    memset(attr, 0, sizeof(*attr));
    attr->type  = AMIGAFS_TYPE_RAW_DISK;
    attr->flags = AMIGAFS_ATTR_VIRTUAL;
    attr->mtime = AMIGAFS_AMIGA_EPOCH_OFFSET;

    if (!td_disk_present(d)) {
        attr->flags |= (AMIGAFS_ATTR_NO_DISK | AMIGAFS_ATTR_READONLY);
        attr->mode   = 0444;
        attr->size   = 0;
        attr->blocks = 0;
    } else {
        ULONG track_size = 0;
        ULONG disk_size  = 0;
        BOOL prot = td_write_protected(d);
        UWORD st = td_get_geometry(d, &track_size, &disk_size);
        if (st != AMIGAFS_OK)
            return st;
        if (prot)
            attr->flags |= AMIGAFS_ATTR_READONLY;
        attr->mode   = prot ? 0444 : 0664;
        attr->size   = disk_size;
        attr->blocks = disk_size / AMIGAFS_ADF_SECTOR_SIZE;
    }

    return AMIGAFS_OK;
}

UWORD disk_ops_open(LONG unit, BOOL for_write)
{
    DriveUnit *d;

    if (unit < 0 || unit >= DISK_MAX_UNITS || !drives[unit].present)
        return AMIGAFS_ERR_NOENT;

    d = &drives[unit];

    if (!td_disk_present(d))
        return AMIGAFS_ERR_NOMEDIUM;

    if (for_write) {
        if (td_write_protected(d))
            return AMIGAFS_ERR_ROFS;
        if (!d->inhibited) {
            if (Inhibit((CONST_STRPTR)d->dos_name, DOSTRUE))
                d->inhibited = TRUE;
        }
        d->write_refs++;
    }

    d->open_refs++;
    return AMIGAFS_OK;
}

void disk_ops_close(LONG unit, BOOL was_write)
{
    DriveUnit *d;

    if (unit < 0 || unit >= DISK_MAX_UNITS || !drives[unit].present)
        return;

    d = &drives[unit];

    if (was_write) {
        td_update(d);
        if (d->write_refs > 0)
            d->write_refs--;
    }

    if (d->open_refs > 0)
        d->open_refs--;

    if (d->open_refs == 0) {
        td_motor_off(d);
    }

    if (was_write && d->write_refs == 0 && d->inhibited) {
        td_clear(d);
        invalidate_cache_for(unit);
        Inhibit((CONST_STRPTR)d->dos_name, DOSFALSE);
        d->inhibited = FALSE;
    }
}

UWORD disk_ops_read(LONG unit, ULONG offset, ULONG length, UBYTE *dst, ULONG *out_got)
{
    DriveUnit *d;
    ULONG track_size = 0;
    ULONG disk_size  = 0;
    ULONG chgnum;
    ULONG pos;
    ULONG rem;
    ULONG total = 0;
    UWORD st;

    *out_got = 0;

    if (unit < 0 || unit >= DISK_MAX_UNITS || !drives[unit].present)
        return AMIGAFS_ERR_NOENT;

    d = &drives[unit];

    if (!td_disk_present(d))
        return AMIGAFS_ERR_NOMEDIUM;

    st = td_get_geometry(d, &track_size, &disk_size);
    if (st != AMIGAFS_OK)
        return st;

    if (offset >= disk_size || length == 0)
        return AMIGAFS_OK;

    if (length > disk_size - offset)
        length = disk_size - offset;

    chgnum = td_changenum(d);
    pos    = offset;
    rem    = length;

    while (rem > 0) {
        ULONG track  = pos / track_size;
        ULONG toff   = pos % track_size;
        ULONG chunk  = track_size - toff;

        if (chunk > rem)
            chunk = rem;

        st = load_track(unit, track, track_size, chgnum);
        if (st != AMIGAFS_OK)
            return st;

        memcpy(dst + total, track_buf + toff, chunk);
        pos   += chunk;
        total += chunk;
        rem   -= chunk;
    }

    *out_got = total;
    return AMIGAFS_OK;
}

UWORD disk_ops_write(LONG unit, ULONG offset, const UBYTE *src, ULONG length, ULONG *out_written)
{
    DriveUnit *d;
    ULONG track_size = 0;
    ULONG disk_size  = 0;
    ULONG chgnum;
    ULONG pos;
    ULONG rem;
    ULONG total = 0;
    UWORD st;

    *out_written = 0;

    if (unit < 0 || unit >= DISK_MAX_UNITS || !drives[unit].present)
        return AMIGAFS_ERR_NOENT;

    d = &drives[unit];

    if (!td_disk_present(d))
        return AMIGAFS_ERR_NOMEDIUM;
    if (td_write_protected(d))
        return AMIGAFS_ERR_ROFS;

    st = td_get_geometry(d, &track_size, &disk_size);
    if (st != AMIGAFS_OK)
        return st;

    if (offset >= disk_size)
        return AMIGAFS_ERR_NOSPC;
    if (length == 0)
        return AMIGAFS_OK;

    if (length > disk_size - offset)
        length = disk_size - offset;

    if (!d->inhibited) {
        if (Inhibit((CONST_STRPTR)d->dos_name, DOSTRUE))
            d->inhibited = TRUE;
    }

    chgnum = td_changenum(d);
    pos    = offset;
    rem    = length;

    while (rem > 0) {
        ULONG track = pos / track_size;
        ULONG toff  = pos % track_size;
        ULONG chunk = track_size - toff;
        BYTE  err;

        if (chunk > rem)
            chunk = rem;

        /* Partial track write requires read-modify-write into the track buffer. */
        if (toff != 0 || chunk < track_size) {
            st = load_track(unit, track, track_size, chgnum);
            if (st != AMIGAFS_OK)
                return st;
        }

        memcpy(track_buf + toff, src + total, chunk);

        d->io->iotd_Req.io_Command = ETD_WRITE;
        d->io->iotd_Req.io_Data    = (APTR)track_buf;
        d->io->iotd_Req.io_Offset  = track * track_size;
        d->io->iotd_Req.io_Length  = track_size;
        d->io->iotd_Req.io_Flags   = 0;
        d->io->iotd_Count          = chgnum;
        d->io->iotd_SecLabel       = 0;
        DoIO((struct IORequest *)d->io);
        err = d->io->iotd_Req.io_Error;

        /* If writing a full track to an unformatted disk, fall back to ETD_FORMAT. */
        if (err != 0 && toff == 0 && chunk == track_size &&
            err >= TDERR_NoSecHdr && err <= TDERR_TooFewSecs) {
            d->io->iotd_Req.io_Command = ETD_FORMAT;
            d->io->iotd_Req.io_Data    = (APTR)track_buf;
            d->io->iotd_Req.io_Offset  = track * track_size;
            d->io->iotd_Req.io_Length  = track_size;
            d->io->iotd_Req.io_Flags   = 0;
            d->io->iotd_Count          = chgnum;
            d->io->iotd_SecLabel       = 0;
            DoIO((struct IORequest *)d->io);
            err = d->io->iotd_Req.io_Error;
        }

        d->motor_active = TRUE;
        d->idle_secs    = 0;

        if (err != 0) {
            cache_valid = FALSE;
            return td_err_to_status(err);
        }

        d->dirty         = TRUE;
        d->write_chgnum  = chgnum;
        cache_valid      = TRUE;
        cache_unit       = unit;
        cache_track      = track;
        cache_track_size = track_size;
        cache_chgnum     = chgnum;

        pos   += chunk;
        total += chunk;
        rem   -= chunk;
    }

    *out_written = total;
    return AMIGAFS_OK;
}

UWORD disk_ops_flush(LONG unit)
{
    if (unit < 0 || unit >= DISK_MAX_UNITS || !drives[unit].present)
        return AMIGAFS_ERR_NOENT;
    return td_update(&drives[unit]);
}

void disk_ops_idle_tick(void)
{
    LONG u;
    for (u = 0; u < DISK_MAX_UNITS; u++) {
        DriveUnit *d = &drives[u];
        if (!d->present || !d->motor_active)
            continue;
        d->idle_secs++;
        if (d->idle_secs >= MOTOR_IDLE_SECS) {
            if (d->dirty)
                td_update(d);
            td_motor_off(d);
        }
    }
}

void disk_ops_release_all(void)
{
    LONG u;
    for (u = 0; u < DISK_MAX_UNITS; u++) {
        DriveUnit *d = &drives[u];
        if (!d->present)
            continue;
        if (d->dirty)
            td_update(d);
        td_motor_off(d);
        if (d->inhibited) {
            td_clear(d);
            Inhibit((CONST_STRPTR)d->dos_name, DOSFALSE);
            d->inhibited = FALSE;
        }
        d->open_refs  = 0;
        d->write_refs = 0;
    }
    cache_valid = FALSE;
}
