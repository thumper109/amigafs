/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * handler.h - Binary RPC dispatcher for amigafsd.
 */

#ifndef AMIGAFS_HANDLER_H
#define AMIGAFS_HANDLER_H

#include <exec/types.h>
#include "proto_io.h"

/*
 * Dispatch one decoded RPC request.
 * Writes response body into resp_body (capacity resp_cap), sets *out_body_len,
 * and returns the protocol status code (AMIGAFS_OK or AMIGAFS_ERR_*).
 */
UWORD handler_dispatch(UWORD op,
                       const UBYTE *req_body, ULONG req_len,
                       UBYTE *resp_body, ULONG resp_cap,
                       ULONG *out_body_len,
                       BOOL verbose);

#endif /* AMIGAFS_HANDLER_H */
