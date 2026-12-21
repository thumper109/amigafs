/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * open_files.h - Fixed-size open file handle table for amigafsd.
 *
 * Manages both AmigaDOS BPTR file handles and virtual raw trackdisk.device
 * handles, keeping sequential read/write positions cached to minimize
 * dos.library Seek() packets over the network.
 */

#ifndef AMIGAFS_OPEN_FILES_H
#define AMIGAFS_OPEN_FILES_H

#include <exec/types.h>
#include "proto_io.h"

void  handles_init(void);
void  handles_close_all(void);

UWORD handle_open_dos(const char *amiga_path, ULONG open_flags,
                      ULONG *out_handle, AmigaAttr *out_attr);
UWORD handle_open_disk(LONG unit, ULONG open_flags,
                       ULONG *out_handle, AmigaAttr *out_attr);

UWORD handle_close(ULONG handle_id);
UWORD handle_read(ULONG handle_id, ULONG offset, ULONG length,
                  UBYTE *dst, ULONG *out_got);
UWORD handle_write(ULONG handle_id, ULONG offset, const UBYTE *src,
                   ULONG length, ULONG *out_written);
UWORD handle_flush(ULONG handle_id);

#endif /* AMIGAFS_OPEN_FILES_H */
