/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * proto_io.c - Alignment-safe big-endian codec and bsdsocket TCP framing.
 *
 * All multi-byte reads/writes operate byte-by-byte so Motorola 68000 never
 * takes an odd-address alignment fault regardless of string lengths.
 */

#include <exec/types.h>
#include <dos/dos.h>
#include <proto/exec.h>
#include <proto/bsdsocket.h>
#include <sys/time.h>

#include <string.h>

#include "proto_io.h"

void br_init(BufReader *r, const UBYTE *buf, ULONG len)
{
    r->buf = buf;
    r->len = len;
    r->pos = 0;
}

BOOL br_u8(BufReader *r, UBYTE *out)
{
    if (r->pos + 1 > r->len)
        return FALSE;
    *out = r->buf[r->pos++];
    return TRUE;
}

BOOL br_u16(BufReader *r, UWORD *out)
{
    const UBYTE *p;
    if (r->pos + 2 > r->len)
        return FALSE;
    p = r->buf + r->pos;
    *out = (UWORD)(((UWORD)p[0] << 8) | (UWORD)p[1]);
    r->pos += 2;
    return TRUE;
}

BOOL br_u32(BufReader *r, ULONG *out)
{
    const UBYTE *p;
    if (r->pos + 4 > r->len)
        return FALSE;
    p = r->buf + r->pos;
    *out = ((ULONG)p[0] << 24) |
           ((ULONG)p[1] << 16) |
           ((ULONG)p[2] << 8)  |
           ((ULONG)p[3]);
    r->pos += 4;
    return TRUE;
}

BOOL br_str(BufReader *r, char *out, ULONG out_cap)
{
    UWORD slen;
    if (!br_u16(r, &slen))
        return FALSE;
    if (r->pos + slen > r->len)
        return FALSE;
    if ((ULONG)slen + 1 > out_cap)
        return FALSE;
    if (slen > 0)
        memcpy(out, r->buf + r->pos, slen);
    out[slen] = '\0';
    r->pos += slen;
    return TRUE;
}

BOOL br_bytes_ptr(BufReader *r, const UBYTE **out_ptr, ULONG *out_len)
{
    ULONG blen;
    if (!br_u32(r, &blen))
        return FALSE;
    if (r->pos + blen > r->len)
        return FALSE;
    *out_ptr = r->buf + r->pos;
    *out_len = blen;
    r->pos += blen;
    return TRUE;
}

void bw_init(BufWriter *w, UBYTE *buf, ULONG cap)
{
    w->buf      = buf;
    w->cap      = cap;
    w->pos      = 0;
    w->overflow = FALSE;
}

ULONG bw_remaining(const BufWriter *w)
{
    if (w->overflow || w->pos >= w->cap)
        return 0;
    return w->cap - w->pos;
}

BOOL bw_u8(BufWriter *w, UBYTE v)
{
    if (w->pos + 1 > w->cap) {
        w->overflow = TRUE;
        return FALSE;
    }
    w->buf[w->pos++] = v;
    return TRUE;
}

BOOL bw_u16(BufWriter *w, UWORD v)
{
    if (w->pos + 2 > w->cap) {
        w->overflow = TRUE;
        return FALSE;
    }
    w->buf[w->pos++] = (UBYTE)((v >> 8) & 0xFF);
    w->buf[w->pos++] = (UBYTE)(v & 0xFF);
    return TRUE;
}

BOOL bw_u32(BufWriter *w, ULONG v)
{
    if (w->pos + 4 > w->cap) {
        w->overflow = TRUE;
        return FALSE;
    }
    w->buf[w->pos++] = (UBYTE)((v >> 24) & 0xFF);
    w->buf[w->pos++] = (UBYTE)((v >> 16) & 0xFF);
    w->buf[w->pos++] = (UBYTE)((v >> 8)  & 0xFF);
    w->buf[w->pos++] = (UBYTE)(v & 0xFF);
    return TRUE;
}

BOOL bw_str(BufWriter *w, const char *s)
{
    ULONG slen = (ULONG)strlen(s);
    if (slen > 0xFFFFUL || w->pos + 2 + slen > w->cap) {
        w->overflow = TRUE;
        return FALSE;
    }
    bw_u16(w, (UWORD)slen);
    if (slen > 0) {
        memcpy(w->buf + w->pos, s, slen);
        w->pos += slen;
    }
    return TRUE;
}

BOOL bw_bytes(BufWriter *w, const UBYTE *data, ULONG len)
{
    if (w->pos + 4 + len > w->cap) {
        w->overflow = TRUE;
        return FALSE;
    }
    bw_u32(w, len);
    if (len > 0) {
        memcpy(w->buf + w->pos, data, len);
        w->pos += len;
    }
    return TRUE;
}

BOOL bw_attr(BufWriter *w, const AmigaAttr *a)
{
    if (w->pos + AMIGAFS_ATTR_LEN > w->cap) {
        w->overflow = TRUE;
        return FALSE;
    }
    bw_u8(w, a->type);
    bw_u8(w, a->flags);
    bw_u16(w, a->mode);
    bw_u32(w, a->size);
    bw_u32(w, a->mtime);
    bw_u32(w, a->blocks);
    bw_u32(w, a->reserved);
    return TRUE;
}

/*
 * Receive exactly need bytes from sock while remaining interruptible by
 * Ctrl-C and (when waiting for the first byte of a frame) a new incoming
 * connection on listen_sock.
 */
static LONG recv_exact(LONG sock, LONG listen_sock, UBYTE *dst, ULONG need,
                       BOOL allow_preempt, void (*idle_cb)(void))
{
    ULONG got = 0;

    while (got < need) {
        fd_set rfds;
        struct timeval tv;
        ULONG sigs = SIGBREAKF_CTRL_C;
        LONG nfds = sock + 1;
        LONG rc;

        FD_ZERO(&rfds);
        FD_SET(sock, &rfds);
        if (allow_preempt && got == 0 && listen_sock >= 0) {
            FD_SET(listen_sock, &rfds);
            if (listen_sock >= nfds)
                nfds = listen_sock + 1;
        }

        tv.tv_secs  = 1;
        tv.tv_micro = 0;

        rc = WaitSelect(nfds, &rfds, NULL, NULL, &tv, &sigs);
        if (sigs & SIGBREAKF_CTRL_C)
            return -2;
        if (rc < 0) {
            /* Some bsdsocket stacks return -1 (EINTR) on Ctrl-C without setting sigs. */
            if (SetSignal(0L, 0L) & SIGBREAKF_CTRL_C)
                return -2;
            return -1;
        }
        if (rc == 0) {
            if (idle_cb)
                idle_cb();
            continue;
        }

        if (allow_preempt && got == 0 && listen_sock >= 0 && FD_ISSET(listen_sock, &rfds))
            return -3;

        if (FD_ISSET(sock, &rfds)) {
            LONG n = recv(sock, (APTR)(dst + got), (LONG)(need - got), 0);
            if (n == 0)
                return 0;   /* Peer closed cleanly */
            if (n < 0) {
                if (SetSignal(0L, 0L) & SIGBREAKF_CTRL_C)
                    return -2;
                return -1;
            }
            got += (ULONG)n;
        }
    }
    return 1;
}

LONG proto_recv_frame(LONG sock, LONG listen_sock,
                      UBYTE *rx_buf, ULONG rx_cap,
                      UWORD *out_op, UWORD *out_flags,
                      ULONG *out_req_id, ULONG *out_body_len,
                      void (*idle_cb)(void))
{
    UBYTE hdr[AMIGAFS_HEADER_LEN];
    BufReader r;
    ULONG frame_len;
    ULONG body_len;
    LONG rc;

    rc = recv_exact(sock, listen_sock, hdr, AMIGAFS_HEADER_LEN, TRUE, idle_cb);
    if (rc <= 0)
        return rc;

    br_init(&r, hdr, AMIGAFS_HEADER_LEN);
    br_u32(&r, &frame_len);
    br_u16(&r, out_op);
    br_u16(&r, out_flags);
    br_u32(&r, out_req_id);

    if (frame_len < AMIGAFS_INNER_HEADER_LEN || frame_len > AMIGAFS_MAX_FRAME_LEN)
        return -1;

    body_len = frame_len - AMIGAFS_INNER_HEADER_LEN;
    if (body_len > rx_cap)
        return -1;

    if (body_len > 0) {
        rc = recv_exact(sock, -1, rx_buf, body_len, FALSE, NULL);
        if (rc <= 0)
            return (rc == 0) ? -1 : rc;
    }

    *out_body_len = body_len;
    return 1;
}

BOOL proto_send_response(LONG sock, UBYTE *tx_buf,
                         UWORD status, UWORD flags,
                         ULONG req_id, ULONG body_len)
{
    BufWriter w;
    ULONG total = AMIGAFS_HEADER_LEN + body_len;
    ULONG sent = 0;

    bw_init(&w, tx_buf, AMIGAFS_HEADER_LEN);
    bw_u32(&w, AMIGAFS_INNER_HEADER_LEN + body_len);
    bw_u16(&w, status);
    bw_u16(&w, flags);
    bw_u32(&w, req_id);

    while (sent < total) {
        LONG n = send(sock, (APTR)(tx_buf + sent), (LONG)(total - sent), 0);
        if (n <= 0)
            return FALSE;
        sent += (ULONG)n;
        if (SetSignal(0L, 0L) & SIGBREAKF_CTRL_C)
            return FALSE;
    }
    return TRUE;
}
