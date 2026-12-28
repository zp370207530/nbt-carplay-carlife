/* cl_clock.c: the two clock helpers lwIP's port (src/carplay/lwip_port/sys_arch.c) and its TCP/UDP code take from
 * cp_clock.h and cc.h, plus the random-number one (cp_rand32) for sequence numbers and ephemeral ports.
 *
 * The CarPlay side has these in src/carplay/cp_util.c, in a file built with Mbed TLS and CarPlay's globals; nbt_carlife
 * is a program of its own and both sides must not pull each other's objects in, so they are here too. A file of its own
 * because it needs the system's <pthread.h> and lwIP's socket headers clash with it (see cl_net_lwip.c).
 */
#include <pthread.h>
#include <time.h>

#include "cp_clock.h"

void cond_init_mono(pthread_cond_t* c)
{
    pthread_condattr_t a;
    pthread_condattr_init(&a);
    pthread_condattr_setclock(&a, CLOCK_MONOTONIC);
    pthread_cond_init(c, &a);
    pthread_condattr_destroy(&a);
}

void deadline_mono(struct timespec* t, unsigned ms)
{
    clock_gettime(CLOCK_MONOTONIC, t);
    t->tv_sec += ms / 1000;
    t->tv_nsec += (long)(ms % 1000) * 1000000L;
    if (t->tv_nsec >= 1000000000L) {
        t->tv_nsec -= 1000000000L;
        ++t->tv_sec;
    }
}

unsigned cp_rand32(void)
{
    /* lwIP takes this for its initial sequence numbers and ephemeral ports: a xorshift64 seeded from the monotonic
     * clock. It is not a generator for keys (the CarPlay side uses Mbed TLS for those). */
    static unsigned long long s;
    if (!s) {
        struct timespec ts;
        clock_gettime(CLOCK_MONOTONIC, &ts);
        s = ((unsigned long long)ts.tv_sec << 32) ^ (unsigned long long)ts.tv_nsec ^ 0x9e3779b97f4a7c15ULL;
    }
    s ^= s << 13;
    s ^= s >> 7;
    s ^= s << 17;
    return (unsigned)(s >> 16);
}
