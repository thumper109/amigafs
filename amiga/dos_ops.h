/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * dos_ops.h - AmigaOS V37+ dos.library filesystem helpers for amigafsd.
 */

#ifndef AMIGAFS_DOS_OPS_H
#define AMIGAFS_DOS_OPS_H

#include <exec/types.h>
#include <dos/dos.h>
#include "proto_io.h"

#define DOS_MAX_VOLUMES 32

UWORD dos_ioerr_to_status(LONG ioerr);
ULONG dos_datestamp_to_unix(const struct DateStamp *ds);
void  dos_unix_to_datestamp(ULONG unix_ts, struct DateStamp *ds);
void  dos_fib_to_attr(const struct FileInfoBlock *fib, AmigaAttr *attr);
LONG  dos_posix_to_prot(UWORD mode);

/*
 * Convert POSIX path ("/RAM/foo/bar") to AmigaDOS path ("RAM:foo/bar").
 * Returns AMIGAFS_OK on success, or an error code (e.g. AMIGAFS_ERR_INVAL).
 * Does NOT accept "/" (caller handles virtual root).
 */
UWORD dos_translate_path(const char *posix_path, char *amiga_out, ULONG out_cap);

/*
 * Snapshot mounted AmigaDOS volume names (without trailing ':') into names[].
 * Only includes currently mounted volumes (dol_Task != NULL).
 * Returns number of volumes found (up to max_vols).
 */
ULONG dos_list_volumes(char names[][AMIGAFS_MAX_NAME], ULONG max_vols);

UWORD dos_getattr(const char *amiga_path, AmigaAttr *attr);
UWORD dos_readdir(const char *amiga_path, ULONG cursor,
                  BufWriter *entries_w, ULONG *out_next_cursor, UWORD *out_count);
UWORD dos_mkdir(const char *amiga_path);
UWORD dos_unlink(const char *amiga_path);
UWORD dos_rmdir(const char *amiga_path);
UWORD dos_rename(const char *old_amiga, const char *new_amiga);
UWORD dos_truncate(const char *amiga_path, ULONG new_size);
UWORD dos_setattr(const char *amiga_path, ULONG mask, ULONG mtime, UWORD mode, ULONG size);
UWORD dos_statfs(const char *amiga_path, ULONG *block_size, ULONG *total_blocks, ULONG *free_blocks);

#endif /* AMIGAFS_DOS_OPS_H */
