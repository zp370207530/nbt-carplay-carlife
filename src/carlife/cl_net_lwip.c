/* cl_net_lwip.c: the socket helpers cl_transport_tcp.cpp takes from cp.h (net_addr_v4, net_tcp_connect, net_recv,
 * net_send, net_send_timeout, net_close), on the lwIP stack cl_wifi_net.c brings up in this process.
 *
 * The CarPlay side has the same helpers in src/carplay/cp_net_lwip.c, in a file built together with cp_util.c, which
 * pulls in Mbed TLS and CarPlay's globals. nbt_carlife is a program of its own: this copy keeps the link to lwIP, the
 * Wi-Fi link and nothing else.
 */
/* lwIP's socket headers come before anything of the system's: QNX's <sys/types.h> (through <pthread.h>) defines its own
 * struct iovec and lwIP defines one too (sockets.h: "#if !defined(iovec)"), so the two clash in either order; this is
 * the order src/carplay/cp_net_lwip.c compiles in. cp_clock.c has the clock and random helpers, with the system headers
 * it needs. */
#include <string.h>

#include "lwip/inet.h"
#include "lwip/sockets.h"

#include "cp.h"

#define CL_MAX_SOCKETS 64

static int g_timeout[CL_MAX_SOCKETS];   /* the receive timeout set on each socket (ms + 1; 0 = none set yet) */

static void set_recv_timeout(int s, int ms)
{
    struct timeval tv;
    if (ms < 0)
        ms = 0;   /* 0 = wait for ever */
    if (s < 0 || s >= CL_MAX_SOCKETS || g_timeout[s] == ms + 1)
        return;
    tv.tv_sec = ms / 1000;
    tv.tv_usec = (ms % 1000) * 1000;
    lwip_setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    g_timeout[s] = ms + 1;
}

static void to_sockaddr(const struct net_addr* a, struct sockaddr_in6* out)
{
    memset(out, 0, sizeof(*out));
    out->sin6_len = sizeof(*out);
    out->sin6_family = AF_INET6;
    out->sin6_port = lwip_htons(a->port);
    memcpy(&out->sin6_addr, a->ip, 16);
}

void net_addr_v4(struct net_addr* a, const unsigned char ip[4], unsigned short port)
{
    memset(a, 0, sizeof(*a));
    a->ip[10] = a->ip[11] = 0xff;   /* IPv4-mapped: the dual-stack sockets reach it (lwip_sendto unmaps) */
    memcpy(a->ip + 12, ip, 4);
    a->port = port;
}

int net_tcp_connect(const struct net_addr* to, int timeout_ms)
{
    struct sockaddr_in6 a;
    struct timeval tv;
    const int s = lwip_socket(AF_INET6, SOCK_STREAM, 0);
    if (s < 0)
        return -1;
    if (s >= CL_MAX_SOCKETS) {
        lwip_close(s);
        return -1;
    }
    tv.tv_sec = timeout_ms / 1000;
    tv.tv_usec = (timeout_ms % 1000) * 1000;
    lwip_setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    to_sockaddr(to, &a);
    if (lwip_connect(s, (struct sockaddr*)&a, sizeof(a)) < 0) {
        lwip_close(s);
        return -1;
    }
    g_timeout[s] = 0;
    return s;
}

int net_recv(int s, void* b, int n, int timeout_ms)
{
    int r;
    if (s < 0)
        return -1;
    set_recv_timeout(s, timeout_ms);
    r = lwip_recv(s, b, (size_t)n, 0);
    if (r < 0)
        return errno == EAGAIN || errno == EWOULDBLOCK ? -2 : -1;
    return r;
}

int net_send(int s, const void* b, int n)
{
    if (s < 0)
        return -1;
    return lwip_send(s, b, (size_t)n, 0) == n ? 0 : -1;
}

void net_send_timeout(int s, int ms)
{
    struct timeval tv;
    if (s < 0 || s >= CL_MAX_SOCKETS)
        return;
    tv.tv_sec = ms / 1000;
    tv.tv_usec = (ms % 1000) * 1000;
    lwip_setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
}

void net_close(int s)
{
    if (s < 0)
        return;
    lwip_shutdown(s, SHUT_RDWR);
    lwip_close(s);
    if (s < CL_MAX_SOCKETS)
        g_timeout[s] = 0;
}

