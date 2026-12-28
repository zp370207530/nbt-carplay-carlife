/* cl_transport_usb.h: CarLife over the phone's bulk pair in accessory mode (AOA).
 *
 * This is the wired path: unchanged in behaviour from the version that ran on the car (2026-12-06), only moved out of
 * cl_link.cpp so the Wi-Fi path can exist beside it.
 */
#ifndef CL_TRANSPORT_USB_H
#define CL_TRANSPORT_USB_H

#include "cl_transport.h"
#include "cl_usb.h"

namespace cl {

struct UsbIo : Io {
    explicit UsbIo(Usb& usb)
        : u(usb), rx(0), rxCap(0), rxLen(0), rxPos(0)
    {
    }
    ~UsbIo() { close(); }

    bool open();
    bool send(uint32_t channel, const uint8_t* inner, size_t innerLen);
    int recv(Message& m);
    void close();
    const char* name() const { return "usb"; }

private:
    bool writeAll(const uint8_t* p, size_t n);
    int fill();       /* LINK_OK: more bytes buffered; LINK_TIMEOUT: none right now; LINK_BROKEN: the pipe is gone */
    void compact();

    Usb& u;
    uint8_t* rx;      /* accumulation buffer */
    size_t rxCap;
    size_t rxLen;
    size_t rxPos;     /* start of the message being assembled */
};

} // namespace cl

#endif /* CL_TRANSPORT_USB_H */
