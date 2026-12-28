/* cl_transport_tcp.h: CarLife over the six TCP lanes of its Wi-Fi profile.
 *
 * The phone is the server: after the user starts CarLife on it (the phone must already be on our access point), it
 * listens on 7240. We connect, run the usual handshake on that lane, and once HU_INFO has gone out it opens the other
 * five listeners, one per channel:
 *
 *   port 7240 channel 1 CMD      port 8240 channel 2 VIDEO    port 9240 channel 3 MEDIA
 *   port 9241 channel 4 TTS      port 9242 channel 5 VR       port 9340 channel 6 CTRL
 *
 * Two differences to USB, both from the working reference (beyondblog/NBTEVO-iDrive-Carlife, nbt/wifi_transport.cpp)
 * and from cl_link.h's own note that the outer header is "USB / AOA only":
 *   - a lane carries the inner message alone, no 8 byte outer header;
 *   - the channel is the socket, so a lane never has to be told which channel it is.
 *
 * This build of lwIP has neither select nor poll (lwip_port/lwipopts.h: LWIP_SOCKET_SELECT 0, LWIP_SOCKET_POLL 0), and
 * its connect() is blocking, so every lane gets its own thread: the thread connects, reads, cuts frames and hands them
 * to a queue; recv() pops from that queue. open()/openLanes() wait for those threads with a deadline of their own.
 */
#ifndef CL_TRANSPORT_TCP_H
#define CL_TRANSPORT_TCP_H

#include <pthread.h>

#include "cl_transport.h"

namespace cl {

struct TcpIo : Io {
    TcpIo();
    ~TcpIo();

    /* The phone's address on our access point, as text: "172.16.222.105". Nothing is connected before this. */
    bool setPeer(const char* ipv4);
    const char* peerText(char* buf, size_t cap) const;

    bool open();        /* lane 0 (7240): connect, wait for the verdict */
    bool openLanes();   /* lanes 1..5: call right after CL_MSG_HU_INFO went out */
    bool send(uint32_t channel, const uint8_t* inner, size_t innerLen);
    int recv(Message& m);
    void close();
    const char* name() const { return "tcp"; }

    unsigned lanesUp() const { return up_; }

private:
    struct Frame {
        Frame* next;
        uint32_t channel, type, timestamp;
        size_t size;
        uint8_t data[1];
    };
    struct LaneArg {
        TcpIo* io;
        unsigned index;
    };

    static void* laneMain(void* arg);
    bool startLane(unsigned index);
    void push(Frame* f);
    void laneGone(unsigned index);

    unsigned char peer_[16];
    int havePeer_;

    int fd_[6];
    int state_[6];          /* 0 idle, 1 connecting, 2 up, -1 gone */
    bool started_[6];
    pthread_t tid_[6];
    volatile int stop_;
    unsigned up_;           /* lanes currently up */

    pthread_mutex_t m_;
    pthread_cond_t cv_;
    Frame* head_;
    Frame* tail_;
    unsigned queued_;
    size_t queuedBytes_;
    unsigned long long dropped_;
    Frame* held_;           /* the message handed out last; freed by the next recv() */
};

} // namespace cl

#endif /* CL_TRANSPORT_TCP_H */
