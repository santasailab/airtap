"""Local physical attachment checks shared by capture and HID input."""

import errno
import hashlib
from pathlib import Path


def phone_id(serial: str) -> str:
    """One iPhone's id, the same on every charger and in the AirTap service. The prefix is a protocol constant."""
    return hashlib.sha256(("supercharger-phone-v1:" + serial.replace("-", "").upper()).encode()).hexdigest()


# What a read of a USB device's files says when the device goes while it is being read: the file is gone
# (ENOENT) or the device behind it is (ENODEV). The charger makes the phone do exactly that when its capture
# service selects the video configuration, so it is "not on USB just now", never "USB cannot be read".
_GONE = (errno.ENOENT, errno.ENODEV)


def _attached_serials(usb_root):
    """The USB serial of every attached iPhone, or None when USB cannot be read."""
    try:
        serials = []
        for device in Path(usb_root).iterdir():
            try:
                if (device / "idVendor").read_text().strip() == "05ac" and (device / "idProduct").read_text().strip().startswith("12"):
                    serials.append((device / "serial").read_text().strip().replace("-", "").upper())
            except OSError as gone:
                if gone.errno not in _GONE:
                    raise
                continue
    except OSError:
        return None
    return serials


def attached_serial(usb_root: str = "/sys/bus/usb/devices"):
    """The USB serial of the one attached iPhone, readable before Trust and without root; else None."""
    serials = _attached_serials(usb_root)
    return serials[0] if serials is not None and len(serials) == 1 and serials[0].isalnum() else None


def phone_attached(usb_root: str = "/sys/bus/usb/devices") -> bool:
    """Whether an iPhone is on the cable at all, from the moment USB lists it and before Trust."""
    return bool(_attached_serials(usb_root))


# The iPhone leaves USB for about a second, two or three seconds after it is plugged in, when the charger selects
# its video configuration (measured on a charger: on the cable at 0 s, gone at 2 s, back at 3 s). That
# is the same plug-in. A person unplugging and plugging back in takes longer than this.
SAME_PLUG_IN_SECONDS = 3.0


def same_plug_in(first: str, second: str) -> bool:
    """Whether two attachment identities are one phone on one boot and USB bus, whatever its device number.

    Linux gives the phone a new device number each time it re-enumerates, which the charger itself causes
    when the capture service selects the video configuration. The serial is what says which phone it is.
    """
    one, other = first.split(":"), second.split(":")
    return len(one) == len(other) == 4 and one[:3] == other[:3]


class HardwareUnavailable(RuntimeError):
    pass


class PhoneAbsent(HardwareUnavailable):
    """No iPhone is visible on USB."""


class StaleCapture(HardwareUnavailable):
    pass


class USBPhoneGuard:
    """Require exactly the configured iPhone; distinguish unplug/replug sessions."""

    def __init__(self, expected_serial: str, stop_file: str, *,
                 usb_root: str = "/sys/bus/usb/devices",
                 boot_id_file: str = "/proc/sys/kernel/random/boot_id"):
        expected_serial = expected_serial.replace("-", "").upper()
        if not expected_serial or not expected_serial.isalnum():
            raise ValueError("Expected USB serial must be a nonempty alphanumeric identifier")
        self.expected_serial = expected_serial
        self.stop_file = Path(stop_file)
        self.usb_root = Path(usb_root)
        self.boot_id_file = Path(boot_id_file)

    def attachment_id(self) -> str:
        if self.stop_file.exists():
            raise HardwareUnavailable("Hardware input is stopped")
        return self.physical_attachment_id()

    def physical_attachment_id(self) -> str:
        """Read cable identity only; input and permission checks use attachment_id."""
        try:
            phones = []
            for device in self.usb_root.iterdir():
                try:
                    vendor = (device / "idVendor").read_text().strip()
                    product = (device / "idProduct").read_text().strip()
                    if vendor != "05ac" or not product.startswith("12"):
                        continue
                    serial = (device / "serial").read_text().strip().replace("-", "").upper()
                    phones.append((device, serial))
                except OSError as gone:
                    if gone.errno not in _GONE:
                        raise
                    continue
            if not phones:
                raise PhoneAbsent("No iPhone is attached over USB")
            if len(phones) != 1 or phones[0][1] != self.expected_serial:
                raise HardwareUnavailable("Exactly the configured iPhone must be attached over USB")
            device, serial = phones[0]
            boot = self.boot_id_file.read_text().strip()
            try:
                bus = (device / "busnum").read_text().strip()
                address = (device / "devnum").read_text().strip()
            except OSError as gone:
                if gone.errno not in _GONE:
                    raise
                # Listed a moment ago and gone before its address was read: the phone is re-enumerating.
                # This read once met the charger's own video reconfiguration 3.8 s into a pairing
                # window; it was reported as unreadable USB, `phone.bind` answered `phone_changed` at once
                # instead of waiting the second the phone takes to come back, and the person's first Pair
                # tap ended in an error with a pairing already made.
                raise PhoneAbsent("The iPhone left USB while it was being read") from None
            if not boot or not bus.isdigit() or not address.isdigit():
                raise HardwareUnavailable("USB attachment identity is incomplete")
            return f"{boot}:{serial}:{bus}:{address}"
        except OSError as exc:
            raise HardwareUnavailable("Cannot verify the attached iPhone") from exc
