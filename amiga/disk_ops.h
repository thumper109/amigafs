/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * disk_ops.h - Virtual raw floppy (DF0.adf .. DF3.adf) via trackdisk.device.
 *
 * Features:
 *   - Detects available trackdisk.device units (DF0: .. DF3:) at startup.
 *   - Supports both DD (880 KiB) and HD (1.76 MiB) floppies via TD_GETGEOMETRY.
 *   - Motor-free stat via TD_CHANGESTATE / TD_PROTSTATUS.
 *   - Arbitrary byte offset & length reads and writes using a single Chip RAM
 *     track cache tagged with (unit, track, TD_CHANGENUM) and ETD_* disk-change
 *     guarded I/O commands.
 *   - Automatically calls Inhibit("DFx:", DOSTRUE) during writes and
 *     Inhibit("DFx:", DOSFALSE) on close so Workbench re-validates the disk.
 *   - Automatically spins down the floppy motor on close and after idle ticks.
 */

#ifndef AMIGAFS_DISK_OPS_H
#define AMIGAFS_DISK_OPS_H

#include <exec/types.h>
#include "proto_io.h"

#define DISK_MAX_UNITS 4   /* DF0.adf .. DF3.adf */

BOOL  disk_ops_init(void);
void  disk_ops_shutdown(void);

/* Returns TRUE if trackdisk unit (0..3) exists on this Amiga. */
BOOL  disk_ops_unit_present(LONG unit);

/* Returns virtual filename ("DF0.adf" .. "DF3.adf") for unit. */
const char *disk_ops_virtual_name(LONG unit);

/*
 * Check if posix_path matches "/DF0.adf" .. "/DF3.adf" (case-insensitive)
 * for a present drive unit.
 */
BOOL  disk_ops_parse_virtual(const char *posix_path, LONG *out_unit);

/* Motor-free stat for DFx.adf (reports DD or HD disk size when inserted). */
UWORD disk_ops_getattr(LONG unit, AmigaAttr *attr);

/* Open/close virtual raw disk handle. */
UWORD disk_ops_open(LONG unit, BOOL for_write);
void  disk_ops_close(LONG unit, BOOL was_write);

/* Arbitrary byte-range read/write (supports small thumbnail/MIME sniffs). */
UWORD disk_ops_read(LONG unit, ULONG offset, ULONG length, UBYTE *dst, ULONG *out_got);
UWORD disk_ops_write(LONG unit, ULONG offset, const UBYTE *src, ULONG length, ULONG *out_written);

/* Flush pending trackdisk writes (ETD_UPDATE). */
UWORD disk_ops_flush(LONG unit);

/* Called once per second while server is idle to spin down motors. */
void  disk_ops_idle_tick(void);

/* Flush, turn off motors, and uninhibit all drives (e.g. on client drop). */
void  disk_ops_release_all(void);

#endif /* AMIGAFS_DISK_OPS_H */
