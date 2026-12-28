/* cl_transport_tcp.cpp: CarLife over the six TCP lanes of its Wi-Fi profile (see cl_transport_tcp.h). */
#include "cl_transport_tcp.h"

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>   /* AF_INET, struct in_addr (QNX: not pulled in by arpa/inet.h) */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

extern "C" {
#include "cp.h"   /* net_tcp_connect / net_recv / net_send / net_close */
}

namespace cl {

namespace {

const unsigned short kPorts[6] = {7240, 8240, 9240, 9241, 9242, 9340};

/* How long open()/openLanes() waits for one lane's connect. The reference waits 1.5 s per lane on a finished stack;
 * here the connect itself is blocking, so this is only how long the session waits before it gives up on that lane. */
const unsigned kConnectWaitMs = 2500;

/* A lane's read buffer. The video lane may carry one whole CL_MAX_FRAME message; the others never come near it. */
size_t laneCap(unsigned index)
{
    return index == 1 ? (size_t)CL_MAX_FRAME + CL_READ_CHUNK : 256u * 1024u + CL_READ_CHUNK;
}

/* No more than this many finished messages, and no more than this many bytes, wait for the session; a lane that runs
 * ahead drops and counts them. The byte limit matters: a video frame may be up to CL_MAX_FRAME and the head unit has
 * little RAM to spare. */
const unsigned kQueueMax = 32;
const size_t kQueueBytes = 4u * 1024u * 1024u;

void deadlineIn(struct timespec* t, unsigned ms)
{
    clock_gettime(CLOCK_REALTIME, t);
    t->tv_sec += ms / 1000;
    t->tv_nsec += (long)(ms % 1000) * 1000000L;
    if (t->tv_nsec >= 1000000000L) {
        ++t->tv_sec;
        t->tv_nsec -= 1000000000L;
    }
}

} // namespace

TcpIo::TcpIo()
    : havePeer_(0), stop_(0), up_(0), head_(0), tail_(0), queued_(0), queuedBytes_(0), dropped_(0), held_(0)
{
    memset(peer_, 0, sizeof(peer_));
    for (unsigned i = 0; i < 6; ++i) {
        fd_[i] = -1;
        state_[i] = 0;
        started_[i] = false;
        tid_[i] = 0;
    }
    pthread_mutex_init(&m_, NULL);
    pthread_cond_init(&cv_, NULL);
}

TcpIo::~TcpIo() { close(); }

bool TcpIo::setPeer(const char* ipv4)
{
    struct in_addr a;
    if (!ipv4 || inet_pton(AF_INET, ipv4, &a) != 1) {
        printf("CL_TCP_BAD_PEER \"%s\" (expected an IPv4 address such as 172.16.222.105)\n", ipv4 ? ipv4 : "");
        return false;
    }
    memcpy(peer_, &a, 4);
    havePeer_ = 1;
    return true;
}

const char* TcpIo::peerText(char* buf, size_t cap) const
{
    if (!havePeer_) {
        snprintf(buf, cap, "none");
        return buf;
    }
    struct in_addr a;
    memcpy(&a, peer_, 4);
    snprintf(buf, cap, "%s", inet_ntoa(a));
    return buf;
}

bool TcpIo::open()
{
    if (!havePeer_) {
        printf("CL_TCP_NO_PEER (no phone address: --peer or carlife.peer)\n");
        return false;
    }
    return startLane(0);
}

bool TcpIo::openLanes()
{
    if (state_[0] != 2) {
        printf("CL_TCP_LANES_WITHOUT_LANE0\n");
        return false;
    }
    bool all = true;
    for (unsigned i = 1; i < 6; ++i)
        if (!startLane(i))
            all = false;
    return all;
}

bool TcpIo::startLane(unsigned index)
{
    if (started_[index])
        return state_[index] == 2;
    started_[index] = true;

    LaneArg* arg = (LaneArg*)malloc(sizeof(LaneArg));
    if (!arg)
        return false;
    arg->io = this;
    arg->index = index;
    pthread_mutex_lock(&m_);
    state_[index] = 1;
    pthread_mutex_unlock(&m_);

    if (pthread_create(&tid_[index], NULL, laneMain, arg) != 0) {
        free(arg);
        state_[index] = -1;
        printf("CL_TCP_NO_THREAD port=%u\n", kPorts[index]);
        return false;
    }
    pthread_detach(tid_[index]);

    struct timespec dl;
    deadlineIn(&dl, kConnectWaitMs);
    pthread_mutex_lock(&m_);
    while (state_[index] == 1)
        if (pthread_cond_timedwait(&cv_, &m_, &dl) == ETIMEDOUT)
            break;
    const bool ok = state_[index] == 2;
    pthread_mutex_unlock(&m_);
    if (!ok)
        printf("CL_TCP_LANE_FAILED port=%u channel=%u\n", kPorts[index], index + 1);
    return ok;
}

void* TcpIo::laneMain(void* p)
{
    LaneArg* arg = (LaneArg*)p;
    TcpIo* io = arg->io;
    const unsigned index = arg->index;
    free(arg);

    /* cp.h's own helpers (cp_mdns.c's API, shared with the CarPlay side): a v4 address goes into the last four bytes
     * of a v4-mapped slot, and the connect carries its own deadline. */
    struct net_addr to;
    memset(&to, 0, sizeof(to));
    net_addr_v4(&to, io->peer_, kPorts[index]);

    const int fd = net_tcp_connect(&to, (int)kConnectWaitMs);
    char text[32];
    pthread_mutex_lock(&io->m_);
    if (fd < 0) {
        io->state_[index] = -1;
        pthread_cond_broadcast(&io->cv_);
        pthread_mutex_unlock(&io->m_);
        printf("CL_TCP_CONNECT_FAILED port=%u peer=%s\n", kPorts[index], io->peerText(text, sizeof(text)));
        return 0;
    }
    io->fd_[index] = fd;
    io->state_[index] = 2;
    /* A phone that stops reading its lane must not stall the session thread forever: this stack does have a send
     * timeout (lwipopts.h LWIP_SO_SNDTIMEO), the CarPlay side sets one too. */
    net_send_timeout(fd, 4000);
    ++io->up_;
    pthread_cond_broadcast(&io->cv_);
    const unsigned up = io->up_;
    pthread_mutex_unlock(&io->m_);
    printf("CL_TCP_UP port=%u channel=%u lanes=%u\n", kPorts[index], index + 1, up);

    const size_t cap = laneCap(index);
    uint8_t* buf = (uint8_t*)malloc(cap);
    if (!buf) {
        printf("CL_TCP_NO_BUFFER channel=%u bytes=%zu\n", index + 1, cap);
        io->laneGone(index);
        return 0;
    }
    size_t len = 0, pos = 0;
    while (!io->stop_) {
        const size_t have = len - pos;
        /* Room for one more read: move the tail to the front, and if a single message is bigger than the whole buffer
         * the lane cannot carry it any more, so drop what is buffered and start again at the next frame. */
        if (cap - len < CL_READ_CHUNK) {
            if (pos) {
                memmove(buf, buf + pos, have);
                len = have;
                pos = 0;
            }
            if (cap - len < CL_READ_CHUNK) {
                printf("CL_TCP_FRAME_TOO_LARGE channel=%u buffered=%zu cap=%zu\n", index + 1, have, cap);
                if (io->c)
                    ++io->c->refused;
                len = pos = 0;
            }
        }
        const int got = net_recv(fd, buf + len, (int)(cap - len), (int)io->readTimeoutMs);
        if (got == -2)
            continue; /* nothing in this timeout window */
        if (got <= 0)
            break;    /* the phone closed the lane, or the stack gave up */
        len += (size_t)got;
        if (io->c)
            io->c->bytes += (size_t)got;

        for (;;) {
            const size_t avail = len - pos;
            const size_t head = innerHead(index + 1);
            if (avail < head)
                break;
            const uint32_t bodyLen = head == CL_HEAD_CMD ? (uint32_t)clBe16(buf + pos) : clBe32(buf + pos);
            if (bodyLen > CL_MAX_FRAME) {
                /* Not a CarLife message on this lane. Resynchronising inside a byte stream is guesswork, so the lane
                 * is given up; the session sees its channel go quiet and ends by its own timers. */
                printf("CL_TCP_BAD_FRAME channel=%u body=%u\n", index + 1, bodyLen);
                if (io->c)
                    ++io->c->refused;
                len = pos = 0;
                io->laneGone(index);
                free(buf);
                return 0;
            }
            const size_t total = head + bodyLen;
            if (avail < total)
                break;
            Message m;
            if (parseInner(index + 1, buf + pos, total, m)) {
                Frame* f = (Frame*)malloc(sizeof(Frame) + total);
                if (f) {
                    f->next = 0;
                    f->channel = m.channel;
                    f->type = m.type;
                    f->timestamp = m.timestamp;
                    f->size = m.size;
                    memcpy(f->data, m.body, m.size);
                    io->push(f);
                }
            } else {
                printf("CL_TCP_LENGTH_MISMATCH channel=%u\n", index + 1);
                if (io->c)
                    ++io->c->refused;
            }
            pos += total;
        }
        if (pos == len)
            len = pos = 0;
    }
    free(buf);
    io->laneGone(index);
    return 0;
}

void TcpIo::laneGone(unsigned index)
{
    int fd;
    pthread_mutex_lock(&m_);
    if (state_[index] == 2)
        --up_;
    state_[index] = -1;
    fd = fd_[index];
    fd_[index] = -1;
    const unsigned up = up_;
    pthread_cond_broadcast(&cv_);
    pthread_mutex_unlock(&m_);
    if (fd >= 0)
        net_close(fd);
    printf("CL_TCP_DOWN channel=%u lanes=%u\n", index + 1, up);
}

void TcpIo::push(Frame* f)
{
    pthread_mutex_lock(&m_);
    if (queued_ >= kQueueMax || queuedBytes_ + f->size > kQueueBytes) {
        ++dropped_;
        pthread_mutex_unlock(&m_);
        free(f);
        return;
    }
    if (tail_)
        tail_->next = f;
    else
        head_ = f;
    tail_ = f;
    ++queued_;
    queuedBytes_ += f->size;
    pthread_cond_broadcast(&cv_);
    pthread_mutex_unlock(&m_);
}

bool TcpIo::send(uint32_t channel, const uint8_t* inner, size_t innerLen)
{
    if (channel < CL_CH_CMD || channel > CL_CH_CTRL)
        return false;
    const int fd = fd_[channel - 1];
    if (fd < 0)
        return false;
    /* net_send loops until every byte is out. There is no send timeout in this lwIP build (LWIP_SO_SNDTIMEO is off),
     * so a phone that stops reading stalls the session thread: CarLife's own messages are small and the phone reads
     * its CMD lane, this is a note for a future hardening, not a known problem. */
    return net_send(fd, inner, (int)innerLen) == 0;
}

int TcpIo::recv(Message& m)
{
    if (held_) {
        free(held_);   /* the message handed out last is no longer valid from here on, as with the USB link */
        held_ = 0;
    }
    struct timespec dl;
    deadlineIn(&dl, readTimeoutMs);
    pthread_mutex_lock(&m_);
    for (;;) {
        if (head_) {
            Frame* f = head_;
            head_ = f->next;
            if (!head_)
                tail_ = 0;
            --queued_;
            queuedBytes_ -= f->size;
            pthread_mutex_unlock(&m_);
            m.channel = f->channel;
            m.type = f->type;
            m.timestamp = f->timestamp;
            m.body = f->data;
            m.size = f->size;
            held_ = f;
            return LINK_OK;
        }
        if (started_[0] && up_ == 0) {
            /* Every lane that was up is gone: the Wi-Fi link is over. */
            pthread_mutex_unlock(&m_);
            return LINK_BROKEN;
        }
        if (pthread_cond_timedwait(&cv_, &m_, &dl) == ETIMEDOUT) {
            pthread_mutex_unlock(&m_);
            return LINK_TIMEOUT;
        }
    }
}

void TcpIo::close()
{
    stop_ = 1;
    pthread_mutex_lock(&m_);
    for (unsigned i = 0; i < 6; ++i) {
        if (fd_[i] >= 0) {
            net_close(fd_[i]);
            fd_[i] = -1;
        }
        if (state_[i] == 2) {
            state_[i] = -1;
            if (up_)
                --up_;
        }
    }
    Frame* f = head_;
    head_ = tail_ = 0;
    queued_ = 0;
    queuedBytes_ = 0;
    if (held_) {
        free(held_);
        held_ = 0;
    }
    pthread_cond_broadcast(&cv_);
    pthread_mutex_unlock(&m_);
    while (f) {
        Frame* next = f->next;
        free(f);
        f = next;
    }
    if (dropped_)
        printf("CL_TCP_DROPPED %llu (the session did not keep up)\n", dropped_);
    /* The lane threads are detached and wake up on their own read timeout; nbt_carlife ends the process right after
     * the session, so they are torn down by exit() rather than joined here. */
}

} // namespace cl
