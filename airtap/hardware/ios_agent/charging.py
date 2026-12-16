"""Charge the iPhone about 3x faster when the Pi's power supply can take it.

An iPhone on a data port takes 500 mA (about 2.5 W) until the host sends Apple's
vendor power request (the same one Linux's apple-mfi-fastcharge driver sends).
A Pi 5 allows 1.6 A on its USB ports only with a 5 V 5 A supply (or when an
operator forces it); otherwise it caps them at 600 mA. So the request is sent
only when the Pi reports the 1.6 A limit: on a weaker supply the phone keeps
charging slowly, and the port is never asked for more than it allows.

Runs in the root HID daemon (opening the phone's USB node needs root).
1.6 A at 5 V (about 8 W) is the Pi 5 ceiling. More needs USB-PD hardware.
"""
import asyncio
import fcntl
import logging
import os
from pathlib import Path
import struct

log = logging.getLogger("ios-agent.charging")

POWER = Path("/proc/device-tree/chosen/power")  # written by the Pi 5 firmware at boot
USB_ROOT = Path("/sys/bus/usb/devices")
# ponytail: 500 mA base + 1000 mA extra stays just under the Pi's 1.6 A port total,
# so the port never trips over-current mid-capture. If a measured charger has
# headroom, raise AIRTAP_PHONE_EXTRA_MA in hardware.env (1600 = Apple's max).
EXTRA_MA = 1000
USBDEVFS_CONTROL = 0xC0185500  # _IOWR('U', 0, struct usbdevfs_ctrltransfer), 64-bit
SCAN_SECONDS = 5


def high_current_usb(power=POWER):
    """Whether this boot's USB limit is 1.6 A: a 5 A supply, or usb_max_current_enable=1."""
    def value(name):
        try:
            return int.from_bytes((power / name).read_bytes()[:4], "big")
        except (OSError, ValueError):
            return 0  # unknown counts as the 600 mA cap
    return value("usb_max_current_enable") == 1 or value("max_current") >= 5000


def charge_request(extra_ma):
    """usbdevfs_ctrltransfer: vendor OUT to the device, request 0x40, 500 mA + extra."""
    return bytearray(struct.pack("=BBHHHI4xQ", 0x40, 0x40, 500, extra_ma, 0, 1000, 0))


def attached_phones(usb_root=USB_ROOT):
    """(key, device node) for every attached iPhone; the key changes on replug or reconfigure."""
    phones = []
    for device in Path(usb_root).iterdir():
        try:
            if (device / "idVendor").read_text().strip() != "05ac" or \
                    not (device / "idProduct").read_text().strip().startswith("12"):
                continue
            bus, address = int((device / "busnum").read_text()), int((device / "devnum").read_text())
            configuration = (device / "bConfigurationValue").read_text().strip()
        except (OSError, ValueError):  # unplugged mid-read, or not a device
            continue
        phones.append(((device.name, bus, address, configuration), f"/dev/bus/usb/{bus:03d}/{address:03d}"))
    return phones


def send_charge_request(node, extra_ma):
    descriptor = os.open(node, os.O_RDWR)
    try:
        fcntl.ioctl(descriptor, USBDEVFS_CONTROL, charge_request(extra_ma))
    finally:
        os.close(descriptor)


async def keep_charging(stop, usb_root=USB_ROOT, power=POWER, send=send_charge_request):
    """Run beside the HID daemon; never raises, so charging problems cannot stop input."""
    # The supply cannot change without a power cycle, so one read per boot is enough.
    if not high_current_usb(power):
        log.info("power supply is not 5 V 5 A; the iPhone charges at the default 500 mA")
        return
    try:
        extra = max(0, min(1600, int(os.environ.get("AIRTAP_PHONE_EXTRA_MA", EXTRA_MA))))
    except ValueError:
        extra = EXTRA_MA
    done = set()
    while not stop.is_set():
        try:
            phones = attached_phones(usb_root)
            for key, node in phones:
                if key not in done:
                    done.add(key)
                    await asyncio.to_thread(send, node, extra)
                    log.info("asked the iPhone to charge at %d mA", 500 + extra)
            done &= {key for key, _ in phones}
        except OSError as error:
            log.warning("iPhone charge request failed: %s", error)
        try:
            await asyncio.wait_for(stop.wait(), SCAN_SECONDS)
        except asyncio.TimeoutError:
            pass
