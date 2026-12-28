/* cl_link.cpp: CarLife's messages over struct Io (see cl_link.h). */
#include "cl_link.h"

#include <stdio.h>
#include <stdlib.h>

#include "cl_transport.h"

namespace cl {

bool linkInit(Link& l, Io& io, unsigned readTimeoutMs)
{
    memset(&l, 0, sizeof(l));
    l.io = &io;
    l.readTimeoutMs = readTimeoutMs;
    l.status = LINK_OK;
    /* The transport reports its byte-level facts (bytes in, short writes, refused frames) into the session's counters
     * and takes its read timeout from here, so the session has one place to look at. */
    io.c = &l.c;
    io.readTimeoutMs = readTimeoutMs;
    pthread_mutex_init(&l.tx, NULL);
    return true;
}

void linkFree(Link& l)
{
    if (l.io) {
        l.io->close();
        l.io->c = NULL;
        l.io = NULL;
    }
    pthread_mutex_destroy(&l.tx);
}

bool linkSend(Link& l, uint32_t channel, uint32_t type, const void* body, size_t size, uint32_t timestamp)
{
    const size_t head = innerHead(channel);
    if (size > CL_MAX_FRAME)
        return false;
    if (head == CL_HEAD_CMD && size > 0xFFFFu)
        return false; /* the short header cannot carry it */

    uint8_t* inner = (uint8_t*)malloc(head + size);
    if (!inner)
        return false;
    putInner(channel, inner, (uint32_t)size, type, timestamp);
    if (size)
        memcpy(inner + head, body, size);

    /* One sender at a time: on USB the outer header and the inner message are two transfers, on TCP a lane is a byte
     * stream. Either way a message must not interleave with another one. */
    pthread_mutex_lock(&l.tx);
    const bool ok = l.io->send(channel, inner, head + size);
    pthread_mutex_unlock(&l.tx);
    free(inner);
    if (ok)
        ++l.c.frames;
    return ok;
}

bool linkRecv(Link& l, Message& m)
{
    const int result = l.io->recv(m);
    l.status = result;
    return result == LINK_OK;
}

} // namespace cl
