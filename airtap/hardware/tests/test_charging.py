"""Phone charging current: supply check and Apple power request, on fake files only."""

import asyncio
from pathlib import Path
import struct
import tempfile
import unittest

from airtap.hardware.ios_agent import charging


def power(**values):
    directory = Path(tempfile.mkdtemp())
    for name, number in values.items():
        (directory / name).write_bytes(number.to_bytes(4, "big"))
    return directory


class SupplyTest(unittest.TestCase):
    def test_only_a_5a_supply_or_forced_setting_counts_as_1_6a(self):
        self.assertTrue(charging.high_current_usb(power(max_current=5000)))
        self.assertTrue(charging.high_current_usb(power(max_current=3000, usb_max_current_enable=1)))
        self.assertFalse(charging.high_current_usb(power(max_current=3000)))
        self.assertFalse(charging.high_current_usb(power()))  # not a Pi 5, or unknown supply


class ChargeRequestTest(unittest.TestCase):
    def test_request_is_apple_vendor_power_packet(self):
        packet = charging.charge_request(1000)
        self.assertEqual(len(packet), 24)  # struct usbdevfs_ctrltransfer on 64-bit Linux
        self.assertEqual(struct.unpack("=BBHHHI", packet[:12]), (0x40, 0x40, 500, 1000, 0, 1000))

    def run_charger(self, supply):
        root = Path(tempfile.mkdtemp())

        def plug(name, address, product="12a8", configuration="4"):
            device = root / name
            device.mkdir(exist_ok=True)
            for field, value in (("idVendor", "05ac"), ("idProduct", product), ("busnum", "1"),
                                 ("devnum", str(address)), ("bConfigurationValue", configuration)):
                (device / field).write_text(value + "\n")

        plug("1-1", 3)
        plug("1-2", 4, product="0001")  # not an iPhone
        (root / "usb1").write_text("")  # a non-directory entry is skipped
        sent = []

        async def run():
            stop = asyncio.Event()
            original = charging.SCAN_SECONDS
            charging.SCAN_SECONDS = 0.01
            try:
                task = asyncio.create_task(charging.keep_charging(stop, root, supply, lambda *a: sent.append(a)))
                await asyncio.sleep(0.05)
                plug("1-1", 3, configuration="5")  # capture mode switch
                await asyncio.sleep(0.05)
                plug("1-1", 7, configuration="5")  # replugged
                await asyncio.sleep(0.05)
                stop.set()
                await task
            finally:
                charging.SCAN_SECONDS = original

        asyncio.run(run())
        return sent

    def test_each_attachment_is_asked_once_and_again_after_replug(self):
        self.assertEqual(self.run_charger(power(max_current=5000)),
                         [("/dev/bus/usb/001/003", 1000), ("/dev/bus/usb/001/003", 1000),
                          ("/dev/bus/usb/001/007", 1000)])

    def test_weak_supply_never_asks_for_more(self):
        self.assertEqual(self.run_charger(power(max_current=3000)), [])


if __name__ == "__main__":
    unittest.main()
