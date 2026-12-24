/*
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * main.c - amigafsd: Minimal network filesystem bridge daemon for AmigaOS.
 *
 * Targets Motorola 68000-68060 and AmigaOS 2.04-3.2.2 (Kickstart V37-V47)
 * using bsdsocket.library v3+ (Roadshow, AmiTCP 3.0b2/4.x, Miami/MiamiDX,
 * Genesis, EasyNet, WinUAE/FS-UAE), dos.library, and trackdisk.device
 * (exposing DF0.adf .. DF3.adf as virtual raw floppy disk files).
 *
 * Usage (AmigaDOS CLI / Shell):
 *   amigafsd [PORT=4100] [VERBOSE]
 *
 * Press Ctrl-C to cleanly flush disks, spin down motors, close handles,
 * and shut down.
 */

#include <exec/types.h>
#include <exec/libraries.h>
#include <exec/memory.h>
#include <dos/dos.h>
#include <dos/dosextens.h>
#include <proto/exec.h>
#include <proto/dos.h>
#include <proto/bsdsocket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <sys/time.h>

#include <string.h>

#include "amigafs_proto.h"
#include "proto_io.h"
#include "disk_ops.h"
#include "open_files.h"
#include "handler.h"

#ifndef AMIGAFS_VERSION
#define AMIGAFS_VERSION __DATE__
#endif
#ifndef AMIGAFS_AMIGA_VER
#define AMIGAFS_AMIGA_VER "0.0"
#endif
#ifndef AMIGAFS_AMIGA_DATE
#define AMIGAFS_AMIGA_DATE __DATE__
#endif

const char __attribute__((used)) verstag[] =
    "$VER: amigafsd " AMIGAFS_AMIGA_VER " (" AMIGAFS_AMIGA_DATE ")";

struct Library *SocketBase = NULL;

static LONG accept_client(LONG listen_sock, BOOL verbose)
{
    struct sockaddr_in peer;
    socklen_t peer_len = sizeof(peer);
    LONG csock;
    LONG one = 1;

    memset(&peer, 0, sizeof(peer));
    csock = accept(listen_sock, (struct sockaddr *)&peer, &peer_len);
    if (csock < 0)
        return -1;

    setsockopt(csock, IPPROTO_TCP, TCP_NODELAY, (APTR)&one, sizeof(one));

    if (verbose) {
        STRPTR ip = Inet_NtoA(peer.sin_addr.s_addr);
        Printf((CONST_STRPTR)"amigafsd: client connected from %s:%ld\n",
               ip ? ip : (STRPTR)"?", (LONG)ntohs(peer.sin_port));
    }
    return csock;
}

static void print_banner(LONG port)
{
    LONG u;
    BOOL any = FALSE;

    Printf((CONST_STRPTR)"amigafsd " AMIGAFS_VERSION " listening on TCP port %ld (floppies:", port);
    for (u = 0; u < DISK_MAX_UNITS; u++) {
        if (disk_ops_unit_present(u)) {
            Printf((CONST_STRPTR)" DF%ld", u);
            any = TRUE;
        }
    }
    if (!any)
        PutStr((CONST_STRPTR)" none");
    PutStr((CONST_STRPTR)"). Ctrl-C to stop.\n");
}

int main(void)
{
    struct Process *me = (struct Process *)FindTask(NULL);
    APTR old_win_ptr;
    struct RDArgs *rda = NULL;
    LONG args[2]       = { 0, 0 };
    LONG port          = AMIGAFS_DEFAULT_PORT;
    BOOL verbose       = FALSE;
    UBYTE *rx_buf      = NULL;
    UBYTE *tx_buf      = NULL;
    LONG listen_sock   = -1;
    LONG client_sock   = -1;
    LONG one           = 1;
    struct sockaddr_in bind_addr;
    int exit_code      = RETURN_OK;

    /* Require AmigaOS 2.04+ (V37) and CLI/Shell invocation. */
    if (!DOSBase || ((struct Library *)DOSBase)->lib_Version < 37)
        return RETURN_FAIL;
    if (!me || me->pr_CLI == 0)
        return RETURN_FAIL;

    old_win_ptr = me->pr_WindowPtr;

    rda = ReadArgs((CONST_STRPTR)"PORT/K/N,VERBOSE/S", args, NULL);
    if (!rda) {
        PrintFault(IoErr(), (CONST_STRPTR)"amigafsd");
        return RETURN_ERROR;
    }

    if (args[0])
        port = *(LONG *)args[0];
    if (args[1])
        verbose = TRUE;

    if (port <= 0 || port > 65535) {
        PutStr((CONST_STRPTR)"amigafsd: PORT must be between 1 and 65535\n");
        FreeArgs(rda);
        return RETURN_ERROR;
    }

    /* Prevent DOS "Please insert volume..." requesters from blocking the daemon. */
    me->pr_WindowPtr = (APTR)-1L;

    /* Version 3 supports AmiTCP 3.0b2 as well as AmiTCP 4.x, Miami, Genesis, Roadshow. */
    SocketBase = OpenLibrary((CONST_STRPTR)"bsdsocket.library", 3UL);
    if (!SocketBase) {
        PutStr((CONST_STRPTR)"amigafsd: failed to open bsdsocket.library v3+\n");
        exit_code = RETURN_FAIL;
        goto cleanup;
    }

    rx_buf = (UBYTE *)AllocVec(AMIGAFS_MAX_FRAME_LEN, MEMF_ANY);
    tx_buf = (UBYTE *)AllocVec(AMIGAFS_HEADER_LEN + AMIGAFS_MAX_FRAME_LEN, MEMF_ANY);
    if (!rx_buf || !tx_buf) {
        PutStr((CONST_STRPTR)"amigafsd: out of memory allocating RPC buffers\n");
        exit_code = RETURN_FAIL;
        goto cleanup;
    }

    if (!disk_ops_init()) {
        PutStr((CONST_STRPTR)"amigafsd: failed to allocate Chip RAM track buffer\n");
        exit_code = RETURN_FAIL;
        goto cleanup;
    }

    handles_init();

    listen_sock = socket(AF_INET, SOCK_STREAM, 0);
    if (listen_sock < 0) {
        Printf((CONST_STRPTR)"amigafsd: socket() failed (errno=%ld)\n", Errno());
        exit_code = RETURN_FAIL;
        goto cleanup;
    }

    setsockopt(listen_sock, SOL_SOCKET, SO_REUSEADDR, (APTR)&one, sizeof(one));

    memset(&bind_addr, 0, sizeof(bind_addr));
    bind_addr.sin_family      = AF_INET;
    bind_addr.sin_addr.s_addr = INADDR_ANY;
    bind_addr.sin_port        = htons((UWORD)port);

    if (bind(listen_sock, (struct sockaddr *)&bind_addr, sizeof(bind_addr)) < 0) {
        Printf((CONST_STRPTR)"amigafsd: bind(port %ld) failed (errno=%ld)\n", port, Errno());
        exit_code = RETURN_FAIL;
        goto cleanup;
    }

    if (listen(listen_sock, 2) < 0) {
        Printf((CONST_STRPTR)"amigafsd: listen() failed (errno=%ld)\n", Errno());
        exit_code = RETURN_FAIL;
        goto cleanup;
    }

    print_banner(port);

    for (;;) {
        if (client_sock < 0) {
            fd_set rfds;
            struct timeval tv;
            ULONG sigs = SIGBREAKF_CTRL_C;
            LONG rc;

            FD_ZERO(&rfds);
            FD_SET(listen_sock, &rfds);
            tv.tv_secs  = 1;
            tv.tv_micro = 0;

            rc = WaitSelect(listen_sock + 1, &rfds, NULL, NULL, &tv, &sigs);
            if (sigs & SIGBREAKF_CTRL_C)
                break;
            if (rc == 0) {
                disk_ops_idle_tick();
                continue;
            }
            if (rc < 0)
                break;

            if (FD_ISSET(listen_sock, &rfds)) {
                client_sock = accept_client(listen_sock, verbose);
            }
            continue;
        }

        /* Service active client while remaining interruptible by Ctrl-C or reconnect. */
        {
            UWORD op = 0;
            UWORD flags = 0;
            ULONG req_id = 0;
            ULONG body_len = 0;
            LONG rc;

            rc = proto_recv_frame(client_sock, listen_sock,
                                  rx_buf, AMIGAFS_MAX_FRAME_LEN,
                                  &op, &flags, &req_id, &body_len,
                                  disk_ops_idle_tick);

            if (rc == -2) {
                /* Ctrl-C */
                break;
            }
            if (rc == -3) {
                /* New client connected; replace old/stale session cleanly. */
                if (verbose)
                    PutStr((CONST_STRPTR)"amigafsd: replacing previous client session\n");
                handles_close_all();
                CloseSocket(client_sock);
                client_sock = accept_client(listen_sock, verbose);
                continue;
            }
            if (rc <= 0) {
                if (verbose)
                    PutStr((CONST_STRPTR)"amigafsd: client disconnected\n");
                handles_close_all();
                CloseSocket(client_sock);
                client_sock = -1;
                continue;
            }

            {
                ULONG resp_len = 0;
                UWORD status = handler_dispatch(op, rx_buf, body_len,
                                                tx_buf + AMIGAFS_HEADER_LEN,
                                                AMIGAFS_MAX_FRAME_LEN - AMIGAFS_INNER_HEADER_LEN,
                                                &resp_len, verbose);

                if (!proto_send_response(client_sock, tx_buf, status, 0, req_id, resp_len)) {
                    if (verbose)
                        PutStr((CONST_STRPTR)"amigafsd: send failed, closing client\n");
                    handles_close_all();
                    CloseSocket(client_sock);
                    client_sock = -1;
                }
            }
        }
    }

    PutStr((CONST_STRPTR)"amigafsd: shutting down...\n");

cleanup:
    handles_close_all();
    if (client_sock >= 0)
        CloseSocket(client_sock);
    if (listen_sock >= 0)
        CloseSocket(listen_sock);
    disk_ops_shutdown();
    if (tx_buf)
        FreeVec(tx_buf);
    if (rx_buf)
        FreeVec(rx_buf);
    if (SocketBase)
        CloseLibrary(SocketBase);
    me->pr_WindowPtr = old_win_ptr;
    if (rda)
        FreeArgs(rda);

    return exit_code;
}
