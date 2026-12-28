/* cl_link.h: CarLife's messages, whatever carries them (USB/AOA or the phone's TCP lanes).
 *
 * Framing of one message, per channel, in both directions:
 *     CMD (1) and CTRL (6):  bodyLength u16BE, reserved u16BE, type u32BE, body
 *     every other channel:   bodyLength u32BE, timestamp u32BE, type u32BE, body
 *
 * USB/AOA puts an 8 byte outer header in front of every one of those (channel u32BE, innerLength u32BE), and has two
 * quirks a first implementation gets wrong (both observed on a real phone, both handled in cl_transport_usb.cpp):
 *   - the outer header and the inner message have to go out as two separate bulk OUT transfers. Sent together the
 *     write reports success and the phone then answers nothing for 15 s.
 *   - one bulk IN read is not one CarLife frame. A frame spans several reads and several frames can share one read,
 *     so the reader accumulates and only then cuts.
 * The Wi-Fi lanes carry the inner message alone, one socket per channel (cl_transport_tcp.cpp). The outer header is
 * therefore the USB transport's business and never reaches this file.
 *
 * So this file owns: the inner header (putInner/parseInner), one sender at a time, and the counters. Everything that
 * touches a wire or a socket is behind struct Io (cl_transport.h).
 */
#ifndef CL_LINK_H
#define CL_LINK_H

#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#include "cl_proto.h"

namespace cl {

/* Why the last linkRecv() returned false. A timeout is normal (the phone is quiet between frames, the caller polls
 * its timers); anything else ends the session. */
enum { LINK_OK = 0, LINK_TIMEOUT = 1, LINK_BROKEN = 2 };

struct Message {
    uint32_t channel;
    uint32_t type;
    uint32_t timestamp;    /* 0 on CMD and CTRL, where the field is reserved */
    const uint8_t* body;   /* points into the transport's buffer: valid until the next linkRecv */
    size_t size;
};

/* Per-session counters, kept here so both transports report into one place (the session prints them). */
struct Counters {
    unsigned long long frames;
    unsigned long long bytes;
    unsigned long long shortReads;
    unsigned long long refused;
};

struct Io;   /* cl_transport.h: the thing that owns the bulk pair or the six sockets */

struct Link {
    Io* io;
    pthread_mutex_t tx;    /* the outer header and the inner message must never interleave with another sender */
    unsigned readTimeoutMs;
    int status;            /* LINK_* */
    Counters c;
};

bool linkInit(Link& l, Io& io, unsigned readTimeoutMs);
void linkFree(Link& l);

/* Sends one message. Returns false when the phone went away or a write failed; the session then ends. */
bool linkSend(Link& l, uint32_t channel, uint32_t type, const void* body, size_t size, uint32_t timestamp = 0);

/* Waits for the next complete message. False on a transport error, a timeout with nothing buffered, or a frame that
 * does not add up (the frame is dropped and counted, and the next call goes on); l.status says which. */
bool linkRecv(Link& l, Message& m);

/* ---- the inner header, shared by both transports ------------------------------------------------------------- */

inline uint16_t clBe16(const uint8_t* p)
{
    return (uint16_t)(((unsigned)p[0] << 8) | p[1]);
}

inline uint32_t clBe32(const uint8_t* p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

inline void clPutBe16(uint8_t* p, uint16_t v)
{
    p[0] = (uint8_t)(v >> 8);
    p[1] = (uint8_t)v;
}

inline void clPutBe32(uint8_t* p, uint32_t v)
{
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)v;
}

/* CMD and CTRL carry the short 8 byte header, everything else the 12 byte one. */
inline size_t innerHead(uint32_t channel)
{
    return (channel == CL_CH_CMD || channel == CL_CH_CTRL) ? CL_HEAD_CMD : CL_HEAD_DATA;
}

/* Writes the inner header of one message. inner must have room for innerHead(channel) bytes. */
inline void putInner(uint32_t channel, uint8_t* inner, uint32_t bodyLen, uint32_t type, uint32_t timestamp)
{
    if (innerHead(channel) == CL_HEAD_CMD) {
        const uint16_t len = (uint16_t)bodyLen;   /* linkSend() refuses what does not fit */
        clPutBe16(inner, len);
        clPutBe16(inner + 2, 0); /* reserved */
        clPutBe32(inner + 4, type);
    } else {
        clPutBe32(inner, bodyLen);
        clPutBe32(inner + 4, timestamp);
        clPutBe32(inner + 8, type);
    }
}

/* Reads the inner header of one message. False when the lengths do not add up, which is what the transports use to
 * decide between "drop this frame, the stream is still in step" and "the stream is broken". */
inline bool parseInner(uint32_t channel, const uint8_t* inner, size_t innerLen, Message& m)
{
    const size_t head = innerHead(channel);
    if (innerLen < head)
        return false;
    const uint32_t bodyLen = head == CL_HEAD_CMD ? (uint32_t)clBe16(inner) : clBe32(inner);
    if (bodyLen != innerLen - head)
        return false;
    m.channel = channel;
    m.type = clBe32(inner + (head == CL_HEAD_CMD ? 4 : 8));
    m.timestamp = head == CL_HEAD_CMD ? 0 : clBe32(inner + 4);
    m.body = inner + head;
    m.size = bodyLen;
    return true;
}

} // namespace cl

#endif /* CL_LINK_H */
