/* cl_wifi_net.c: lwIP over nbt_wifi's record socket, for CarLife's Wi-Fi lanes (see cl_wifi_net.h).
 *
 * Written after aa_wifi.c (wireless Android Auto in this tree), which does the same job for the other protocol:
 * the same WL_* records, the same netif, the same DHCP-lease bookkeeping. What it does not need is a listening
 * socket, Bluetooth and the session itself: nbt_carlife connects out on the six CarLife ports.
 */
#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#include "lwip/etharp.h"
#include "lwip/ip4_addr.h"
#include "lwip/netif.h"
#include "lwip/pbuf.h"
#include "lwip/tcpip.h"
#include "netif/ethernet.h"

#include "../wifi/wifi_link.h"
#include "cl_wifi_net.h"

static struct netif g_netif;
static int g_added;
static pthread_mutex_t g_m = PTHREAD_MUTEX_INITIALIZER;
static int g_sock = -1;
static struct wl_up g_up;
static volatile int g_up_now;
static volatile int g_have_ip;
static unsigned char g_phone_ip[4];
static long long g_lease_ms;
static volatile int g_started;
static const char* g_sock_path;

static long long now_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

/* One record to nbt_wifi. Everything here is called from the link thread except the frames lwIP sends (a session's
 * lane threads): hence the mutex around the socket. */
static int send_record(unsigned type, const void* p, unsigned n)
{
    unsigned char b[3 + WL_MAX];
    const unsigned k = wl_put(b, sizeof(b), type, p, n);
    unsigned at = 0;
    int rc = 0;
    pthread_mutex_lock(&g_m);
    if (g_sock < 0 || !k)
        rc = -1;
    while (!rc && at < k) {
        const ssize_t r = send(g_sock, b + at, k - at, 0);
        if (r <= 0)
            rc = -1;
        else
            at += (unsigned)r;
    }
    pthread_mutex_unlock(&g_m);
    return rc;
}

static err_t link_output(struct netif* netif, struct pbuf* p)
{
    unsigned char f[1600];
    (void)netif;
    if (p->tot_len > sizeof(f) || !g_up_now)
        return ERR_OK;
    pbuf_copy_partial(p, f, p->tot_len, 0);
    send_record(WL_FRAME_TO_AIR, f, p->tot_len);
    return ERR_OK;
}

static err_t netif_setup(struct netif* netif)
{
    netif->name[0] = 'c';
    netif->name[1] = 'w';
    netif->hwaddr_len = 6;
    memcpy(netif->hwaddr, g_up.bssid, 6);
    netif->mtu = 1500;
    netif->flags = NETIF_FLAG_BROADCAST | NETIF_FLAG_ETHARP | NETIF_FLAG_ETHERNET;
    netif->output = etharp_output;
    netif->linkoutput = link_output;
    return ERR_OK;
}

static void bring_up(void)
{
    ip4_addr_t ip, mask, gw;
    IP4_ADDR(&ip, g_up.ip[0], g_up.ip[1], g_up.ip[2], g_up.ip[3]);
    IP4_ADDR(&mask, g_up.netmask[0], g_up.netmask[1], g_up.netmask[2], g_up.netmask[3]);
    IP4_ADDR(&gw, 0, 0, 0, 0);
    LOCK_TCPIP_CORE();
    if (!g_added) {
        if (!netif_add(&g_netif, &ip, &mask, &gw, 0, netif_setup, tcpip_input)) {
            UNLOCK_TCPIP_CORE();
            puts("CL_WIFI_NETIF_FAILED");
            return;
        }
        g_added = 1;
        netif_set_default(&g_netif);
    } else {
        netif_set_down(&g_netif);
        memcpy(g_netif.hwaddr, g_up.bssid, 6);
        netif_set_addr(&g_netif, &ip, &mask, &gw);
    }
    netif_set_up(&g_netif);
    netif_set_link_up(&g_netif);
    UNLOCK_TCPIP_CORE();
    g_up_now = 1;
    printf("CL_WIFI_LINK_UP ssid=\"%s\" ch=%u ip=%u.%u.%u.%u\n", g_up.ssid, g_up.channel, g_up.ip[0], g_up.ip[1],
           g_up.ip[2], g_up.ip[3]);
}

static void take_down(const char* why)
{
    if (!g_up_now)
        return;
    g_up_now = 0;
    pthread_mutex_lock(&g_m);
    g_have_ip = 0;
    g_lease_ms = 0;
    pthread_mutex_unlock(&g_m);
    LOCK_TCPIP_CORE();
    if (g_added)
        netif_set_link_down(&g_netif);
    UNLOCK_TCPIP_CORE();
    printf("CL_WIFI_LINK_DOWN reason=%s\n", why);
}

static void frame_in(const unsigned char* f, unsigned n)
{
    struct pbuf* p;
    if (!g_added || !g_up_now || n < 14 || n > 1600)
        return;
    p = pbuf_alloc(PBUF_RAW, (u16_t)n, PBUF_POOL);
    if (!p)
        return;
    pbuf_take(p, f, (u16_t)n);
    if (g_netif.input(p, &g_netif) != ERR_OK)
        pbuf_free(p);
}

static void* link_thread(void* arg)
{
    static struct wl_reader r;
    unsigned char b[4096];
    int said = 0;
    const char* path = g_sock_path && *g_sock_path ? g_sock_path
                       : getenv("NBT_WIFI_SOCKET") ? getenv("NBT_WIFI_SOCKET")
                       : WIFI_LINK_PATH;
    (void)arg;
    for (;;) {
        struct sockaddr_un a;
        int s = socket(AF_UNIX, SOCK_STREAM, 0), hello = 0;
        memset(&a, 0, sizeof(a));
        a.sun_family = AF_UNIX;
        snprintf(a.sun_path, sizeof(a.sun_path), "%s", path);
        if (s < 0 || connect(s, (struct sockaddr*)&a, sizeof(a)) < 0) {
            if (s >= 0)
                close(s);
            if (!said++)
                printf("CL_WIFI_WAITING_FOR_NBT_WIFI path=%s\n", path);
            usleep(500000);
            continue;
        }
        said = 0;
        {
            const int sbuf = 262144;   /* the picture lane is a video stream: a small buffer would drop frames */
            setsockopt(s, SOL_SOCKET, SO_SNDBUF, &sbuf, sizeof(sbuf));
            setsockopt(s, SOL_SOCKET, SO_RCVBUF, &sbuf, sizeof(sbuf));
        }
        pthread_mutex_lock(&g_m);
        g_sock = s;
        pthread_mutex_unlock(&g_m);
        send_record(WL_HELLO, WIFI_LINK_HELLO, (unsigned)strlen(WIFI_LINK_HELLO));
        puts("CL_WIFI_CONNECTED_TO_NBT_WIFI");
        wl_init(&r);
        for (;;) {
            const ssize_t n = recv(s, b, sizeof(b), 0);
            unsigned at = 0, type, len;
            const unsigned char* p;
            int got = 0;
            if (n <= 0)
                break;
            while (at < (unsigned)n) {
                at += wl_feed(&r, b + at, (unsigned)n - at);
                while ((got = wl_next(&r, &type, &p, &len)) == 1) {
                    if (!hello) {
                        hello = type == WL_HELLO && len == strlen(WIFI_LINK_HELLO) &&
                                !memcmp(p, WIFI_LINK_HELLO, len);
                        if (!hello) {
                            got = -1;
                            break;
                        }
                    } else if (type == WL_FRAME_TO_STACK) {
                        frame_in(p, len);
                    } else if (type == WL_LINK_UP) {
                        struct wl_up up;
                        if (!wl_up_get(p, len, &up)) {
                            g_up = up;
                            bring_up();
                        }
                    } else if (type == WL_LINK_DOWN) {
                        take_down("ap-down");
                    } else if (type == WL_STA_LEFT && len >= 6) {
                        pthread_mutex_lock(&g_m);
                        g_have_ip = 0;
                        g_lease_ms = 0;
                        pthread_mutex_unlock(&g_m);
                        puts("CL_WIFI_PHONE_LEFT");
                    } else if (type == WL_LEASE && len == 10) {
                        pthread_mutex_lock(&g_m);
                        memcpy(g_phone_ip, p + 6, 4);
                        g_have_ip = 1;
                        g_lease_ms = now_ms();
                        pthread_mutex_unlock(&g_m);
                        printf("CL_WIFI_PHONE_LEASE ip=%u.%u.%u.%u\n", p[6], p[7], p[8], p[9]);
                    }
                }
                if (got < 0)
                    break;
            }
            if (got < 0)
                break;
        }
        pthread_mutex_lock(&g_m);
        close(s);
        g_sock = -1;
        pthread_mutex_unlock(&g_m);
        take_down("socket-closed");
        usleep(500000);
    }
    return 0;
}

static void tcpip_ready(void* arg)
{
    *(volatile int*)arg = 1;
}

int cl_wifi_start(const char* sock_path)
{
    static volatile int lwip_ok;
    pthread_t lt;
    if (g_started)
        return 0;
    if (!lwip_ok) {
        tcpip_init(tcpip_ready, (void*)&lwip_ok);
        while (!lwip_ok)
            usleep(5000);
    }
    g_sock_path = sock_path;
    g_started = 1;
    if (pthread_create(&lt, 0, link_thread, 0) != 0) {
        g_started = 0;
        return -1;
    }
    pthread_detach(lt);
    return 0;
}

int cl_wifi_link_up(void)
{
    return g_up_now;
}

int cl_wifi_peer(unsigned char ip[4], unsigned timeout_ms)
{
    const long long until = now_ms() + (long long)timeout_ms;
    for (;;) {
        int have = 0;
        long long lease = 0;
        pthread_mutex_lock(&g_m);
        have = g_have_ip;
        lease = g_lease_ms;
        if (have)
            memcpy(ip, g_phone_ip, 4);   /* the DHCP lease: nbt_wifi heard the phone ask for it */
        pthread_mutex_unlock(&g_m);
        if (have)
            return 1;
        if (g_up_now && lease == 0 && now_ms() >= until) {
            /* No lease arrived: the phone may have kept its address from an earlier nbt_wifi run (the same MAC gets
             * the same one from the pool), which is the first pool address. baidu's own head units assume the phone
             * is there, docs/CARLIFE.md. */
            ip[0] = g_up.ip[0];
            ip[1] = g_up.ip[1];
            ip[2] = g_up.ip[2];
            ip[3] = 10;
            printf("CL_WIFI_PEER_FALLBACK ip=%u.%u.%u.%u (no lease)\n", ip[0], ip[1], ip[2], ip[3]);
            return 1;
        }
        if (now_ms() >= until)
            return 0;
        usleep(100000);
    }
}
