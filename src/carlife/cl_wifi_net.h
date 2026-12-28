/* cl_wifi_net.h: the network under CarLife's Wi-Fi lanes.
 *
 * Wireless CarLife needs exactly two things from the car besides the CarLife protocol: an IPv4 interface on the
 * access point nbt_wifi makes, and the phone's address in it. Both come from the record socket nbt_wifi serves
 * (src/wifi/wifi_link.h): WL_FRAME_TO_STACK / WL_FRAME_TO_AIR carry the Ethernet frames, WL_LINK_UP says the
 * access point beacons (with our address and netmask) and WL_LEASE hands out the address DHCP gave the phone.
 *
 * This is the same netif aa_wifi.c (wireless Android Auto in this tree) brings up, without its listening side:
 * CarLife's head unit connects out to the phone on six ports and never accepts a connection.
 */
#ifndef CL_WIFI_NET_H
#define CL_WIFI_NET_H

#ifdef __cplusplus
extern "C" {
#endif

/* Brings up lwIP once per process and starts the link thread: connects to nbt_wifi's socket (0: NBT_WIFI_SOCKET,
 * else WIFI_LINK_PATH), retrying for as long as the process lives, and adds the interface when the access point is
 * up. Returns 0, or -1 when lwIP or the thread could not be started. Safe to call once. */
int cl_wifi_start(const char* sock_path);

/* Waits up to timeout_ms for the phone's address: 1 with ip filled (the DHCP lease, or the first pool address when
 * the phone kept its address across a restart of nbt_wifi and no lease is sent), 0 on timeout. */
int cl_wifi_peer(unsigned char ip[4], unsigned timeout_ms);

/* 1 while the access point is up (WL_LINK_UP seen, no WL_LINK_DOWN since): what a session checks before it starts. */
int cl_wifi_link_up(void);

#ifdef __cplusplus
}
#endif

#endif
