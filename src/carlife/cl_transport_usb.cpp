/* cl_transport_usb.cpp: CarLife over the phone's bulk pair in accessory mode (AOA).
 *
 * Moved here verbatim from cl_link.cpp when the Wi-Fi lanes were added: the outer header, the "two separate bulk OUT
 * transfers" rule and the "one bulk IN is not one frame" rule are properties of the USB link, not of CarLife, so they
 * live here now. The framing of the inner message is in cl_link.h and is shared with cl_transport_tcp.cpp.
 */
#include "cl_transport_usb.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

namespace cl {

bool UsbIo::open()
{
    /* Two maximum frames plus slack: one being assembled and one already cut out of it. */
    rxCap = 2u * CL_MAX_FRAME + CL_OUTER_HEAD + CL_READ_CHUNK;
    rx = (uint8_t*)malloc(rxCap);
    if (!rx) {
        printf("CL_LINK_NO_BUFFER bytes=%zu\n", rxCap);
        return false;
    }
    rxLen = rxPos = 0;
    return true;
}

void UsbIo::close()
{
    if (rx) {
        free(rx);
        rx = NULL;
    }
    rxCap = rxLen = rxPos = 0;
}

/* A bulk OUT can be short; the rest has to follow, and the outer header and the inner message stay two transfers. */
bool UsbIo::writeAll(const uint8_t* p, size_t n)
{
    while (n) {
        const unsigned chunk = n > 65536u ? 65536u : (unsigned)n;
        unsigned actual = 0;
        if (!usbWrite(u, p, chunk, 2000, actual) || actual == 0)
            return false;
        if (actual < chunk && c)
            ++c->shortReads;
        p += actual;
        n -= actual;
    }
    return true;
}

bool UsbIo::send(uint32_t channel, const uint8_t* inner, size_t innerLen)
{
    uint8_t outer[CL_OUTER_HEAD];
    clPutBe32(outer, channel);
    clPutBe32(outer + 4, (uint32_t)innerLen);
    /* Two transfers, in this order, never one: see the header. */
    return writeAll(outer, sizeof(outer)) && writeAll(inner, innerLen);
}

/* Moves the unread tail to the front so there is room for another read. */
void UsbIo::compact()
{
    if (!rxPos)
        return;
    memmove(rx, rx + rxPos, rxLen - rxPos);
    rxLen -= rxPos;
    rxPos = 0;
}

int UsbIo::fill()
{
    unsigned actual = 0;
    bool timedOut = false;
    if (rxLen == rxCap) {
        if (rxPos) {
            compact();
        } else {
            /* A single frame larger than the buffer: refuse it rather than grow without a bound. */
            printf("CL_LINK_FRAME_TOO_LARGE buffered=%zu cap=%zu\n", rxLen, rxCap);
            rxLen = rxPos = 0;
            if (c)
                ++c->refused;
            return LINK_BROKEN;
        }
    }
    const unsigned want = rxCap - rxLen > CL_READ_CHUNK ? CL_READ_CHUNK : (unsigned)(rxCap - rxLen);
    if (!usbRead(u, rx + rxLen, want, readTimeoutMs, actual, &timedOut))
        return timedOut ? LINK_TIMEOUT : LINK_BROKEN;
    if (!actual)
        return LINK_TIMEOUT; /* a read with no data is not an error on its own; the caller's timeout decides */
    rxLen += actual;
    if (c)
        c->bytes += actual;
    return LINK_OK;
}

int UsbIo::recv(Message& m)
{
    for (;;) {
        const size_t have = rxLen - rxPos;
        if (have >= CL_OUTER_HEAD) {
            const uint8_t* p = rx + rxPos;
            const uint32_t channel = clBe32(p);
            const uint32_t innerLen = clBe32(p + 4);
            if (channel < CL_CH_CMD || channel > CL_CH_CTRL || innerLen < innerHead(channel) ||
                innerLen > CL_MAX_FRAME) {
                /* Not a frame we can place. The stream cannot be resynchronised safely on a bulk pipe, so the
                 * session ends here instead of guessing where the next header is. */
                printf("CL_LINK_BAD_OUTER channel=%u inner=%u buffered=%zu\n", channel, innerLen, have);
                if (c)
                    ++c->refused;
                return LINK_BROKEN;
            }
            if (have >= CL_OUTER_HEAD + innerLen) {
                const uint8_t* inner = p + CL_OUTER_HEAD;
                if (!parseInner(channel, inner, innerLen, m)) {
                    printf("CL_LINK_LENGTH_MISMATCH channel=%u inner=%u\n", channel, innerLen);
                    if (c)
                        ++c->refused;
                    rxPos += CL_OUTER_HEAD + innerLen; /* drop this one frame, the stream is still in step */
                    if (rxPos == rxLen)
                        rxLen = rxPos = 0;
                    continue;
                }
                rxPos += CL_OUTER_HEAD + innerLen;
                if (rxPos == rxLen)
                    rxLen = rxPos = 0;
                return LINK_OK;
            }
        }
        if (have == rxCap)
            compact();
        const int filled = fill();
        if (filled != LINK_OK)
            return filled; /* a half frame stays buffered: the caller comes back and the session's timers decide */
    }
}

} // namespace cl
