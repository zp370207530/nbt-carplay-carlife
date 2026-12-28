/* cl_transport.h: what carries CarLife's inner messages. Two implementations:
 *   cl_transport_usb.cpp   the bulk pair of an Android phone in accessory mode (AOA), with the 8 byte outer header
 *   cl_transport_tcp.cpp   the six TCP lanes of CarLife's Wi-Fi profile, one socket per channel, no outer header
 *
 * A transport owns the wire/socket and the receive buffer; it never parses or builds the inner header (that is
 * putInner/parseInner in cl_link.h) and never decides what a message means (that is cl_session.cpp).
 *
 * c and readTimeoutMs are handed over by linkInit() and are NULL-safe to use: a transport may be alive for a moment
 * after the session dropped the link (close() in linkFree clears c).
 */
#ifndef CL_TRANSPORT_H
#define CL_TRANSPORT_H

#include <stddef.h>
#include <stdint.h>

#include "cl_link.h"

namespace cl {

struct Io {
    Io() : c(0), readTimeoutMs(500) {}
    virtual ~Io() {}

    /* Gets the link ready to carry messages (USB: the receive buffer; TCP: the first lane). Logs why it failed. */
    virtual bool open() = 0;

    /* One message, inner header and body together, already serialised by linkSend(). The caller holds Link::tx. */
    virtual bool send(uint32_t channel, const uint8_t* inner, size_t innerLen) = 0;

    /* The next complete message: LINK_OK with m filled, LINK_TIMEOUT when nothing arrived in time, LINK_BROKEN when
     * the link is gone. m.body points into the transport's buffer and lives until the next recv(). */
    virtual int recv(Message& m) = 0;

    virtual void close() = 0;

    /* One word for the logs: "usb", "tcp". */
    virtual const char* name() const = 0;

    Counters* c;            /* set by linkInit(); the transport reports bytes/short reads/refused frames here */
    unsigned readTimeoutMs; /* set by linkInit() */
};

} // namespace cl

#endif /* CL_TRANSPORT_H */
