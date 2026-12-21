/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * proto_io.h - Alignment-safe big-endian serialization and TCP framing
 *              for amigafsd (AmigaOS 2.04-3.2.2 / bsdsocket.library).
 */

#ifndef AMIGAFS_PROTO_IO_H
#define AMIGAFS_PROTO_IO_H

#include <exec/types.h>
#include "amigafs_proto.h"

typedef struct {
    UBYTE type;
    UBYTE flags;
    UWORD mode;
    ULONG size;
    ULONG mtime;
    ULONG blocks;
    ULONG reserved;
} AmigaAttr;

typedef struct {
    const UBYTE *buf;
    ULONG        len;
    ULONG        pos;
} BufReader;

typedef struct {
    UBYTE *buf;
    ULONG  cap;
    ULONG  pos;
    BOOL   overflow;
} BufWriter;

void br_init(BufReader *r, const UBYTE *buf, ULONG len);
BOOL br_u8(BufReader *r, UBYTE *out);
BOOL br_u16(BufReader *r, UWORD *out);
BOOL br_u32(BufReader *r, ULONG *out);
BOOL br_str(BufReader *r, char *out, ULONG out_cap);
BOOL br_bytes_ptr(BufReader *r, const UBYTE **out_ptr, ULONG *out_len);

void bw_init(BufWriter *w, UBYTE *buf, ULONG cap);
ULONG bw_remaining(const BufWriter *w);
BOOL bw_u8(BufWriter *w, UBYTE v);
BOOL bw_u16(BufWriter *w, UWORD v);
BOOL bw_u32(BufWriter *w, ULONG v);
BOOL bw_str(BufWriter *w, const char *s);
BOOL bw_bytes(BufWriter *w, const UBYTE *data, ULONG len);
BOOL bw_attr(BufWriter *w, const AmigaAttr *a);

/*
 * Wait for and read one framed RPC request from sock.
 * Returns:
 *   1  = frame received successfully
 *   0  = clean EOF / client disconnected
 *  -1  = socket or protocol error
 *  -2  = Ctrl-C break signal received
 *  -3  = listen_sock became readable (new incoming connection)
 */
LONG proto_recv_frame(LONG sock, LONG listen_sock,
                      UBYTE *rx_buf, ULONG rx_cap,
                      UWORD *out_op, UWORD *out_flags,
                      ULONG *out_req_id, ULONG *out_body_len,
                      void (*idle_cb)(void));

/*
 * Send a framed RPC response.
 * Caller must have placed body_len bytes starting at tx_buf + AMIGAFS_HEADER_LEN.
 * Returns TRUE on success, FALSE on socket error or Ctrl-C.
 */
BOOL proto_send_response(LONG sock, UBYTE *tx_buf,
                         UWORD status, UWORD flags,
                         ULONG req_id, ULONG body_len);

#endif /* AMIGAFS_PROTO_IO_H */
