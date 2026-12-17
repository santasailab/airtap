"""The keyboard and pointer as HID over GATT: what is offered to the phone, and where each report goes."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from dbus_fast import DBusError, Variant

from airtap.hardware.ios_agent import le_hid
from airtap.hardware.ios_agent.hid_descriptor import (REPORT_DESCRIPTOR, absolute_report, consumer_report,
                                                     keyboard_report, mouse_report)
from airtap.hardware.ios_agent.le_hid import BASE_PATH, HID_PATH, Keyboard


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.keyboard = Keyboard(Mock())
        for report in self.keyboard.reports.values():
            report.StartNotify()
        self.at = {o.path: o for o in self.keyboard._objects}

    def reference(self, characteristic):
        return self.at[characteristic.path + "/d0"].value

    def test_cannot_notify_an_unsubscribed_mouse(self):
        report = mouse_report(1)
        mouse = self.keyboard.reports[report[0]]
        mouse.StopNotify()
        with self.assertRaises(OSError):
            self.keyboard.send(report)
        self.assertEqual(mouse.value, mouse_report()[1:])

    def test_a_report_goes_to_the_characteristic_of_its_id_without_the_id_byte(self):
        for report in (keyboard_report(2, [4]), absolute_report(0, 16384, 300), consumer_report(0x223),
                       mouse_report(1, 5, -5)):
            before = {report_id: c.value for report_id, c in self.keyboard.reports.items()}
            self.keyboard.send(report)
            target = self.keyboard.reports[report[0]]
            self.assertEqual(self.reference(target), bytes([report[0], 1]), "the input report with this ID")
            self.assertEqual(target.value, report[1:])
            for report_id, c in self.keyboard.reports.items():
                if report_id != report[0]:
                    self.assertEqual(c.value, before[report_id])

    def test_every_report_is_one_change_signal_a_repeated_one_included(self):
        # BlueZ notifies on each PropertiesChanged for Value. A stream of identical pointer steps, or a key
        # held, is the same value again and again: each must still be signalled, and none twice.
        signals = []
        for report_id, c in self.keyboard.reports.items():
            c.emit_properties_changed = lambda changed, report_id=report_id: signals.append((report_id, changed))
        step, key = mouse_report(0, 4, 0), keyboard_report(0, [4])
        for report in (step, step, step, key, key):
            self.keyboard.send(report)
        self.assertEqual(signals, [(report[0], {"Value": report[1:]}) for report in (step, step, step, key, key)])

    def test_the_keyboard_is_one_application_and_the_rest_another(self):
        uuids = {o.path: o.uuid for o in self.keyboard._objects}
        self.assertEqual({uuid for path, uuid in uuids.items() if path.count("/") == 3},
                         {"1812", "180a", "180f"})
        self.assertEqual(uuids[HID_PATH + "/s0"], "1812")
        for path, uuid in uuids.items():
            stays = uuid in ("180a", "180f", "2a29", "2a50", "2a19")  # device information and battery
            self.assertTrue(path.startswith(BASE_PATH if stays else HID_PATH), path)
        manufacturer = next(o for o in self.keyboard._objects if o.uuid == "2a29")
        self.assertEqual((manufacturer.value, manufacturer.flags), (b"AirTap", ["read"]))
        self.assertNotIn("70d5be00-8c3f-4bd6-b6f6-3b8990e02001", uuids.values(), "the test rig's own service is not shipped")

    def test_the_report_map_is_the_one_descriptor_and_needs_an_encrypted_link(self):
        report_map = next(o for o in self.keyboard._objects if o.uuid == "2a4b")
        self.assertEqual((report_map.value, report_map.flags), (REPORT_DESCRIPTOR, ["read", "encrypt-read"]))
        for c in self.keyboard.reports.values():
            self.assertEqual(c.flags, ["read", "notify", "encrypt-read", "encrypt-notify"])
        leds = next(o for o in self.keyboard._objects if o.uuid == "2908" and o.value == bytes([1, 2]))
        self.assertEqual(self.at[leds.characteristic].flags,
                         ["read", "write", "write-without-response", "encrypt-read", "encrypt-write"])

    def test_every_object_describes_itself_to_the_bus(self):
        for o in self.keyboard._objects:
            self.assertTrue(o.introspect().methods or o.introspect().properties)
            self.assertIn("UUID", o.props())


class OfferTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bluez = Mock(register_application=AsyncMock(), unregister_application=AsyncMock())
        self.keyboard = Keyboard(self.bluez)
        self.at = {o.path: o for o in self.keyboard._objects}

    async def test_start_registers_only_what_stays(self):
        await self.keyboard.start()
        self.bluez.register_application.assert_awaited_once_with(BASE_PATH)
        exported = [call.args[0] for call in self.bluez.bus.export.call_args_list]
        self.assertEqual(exported[:2], [HID_PATH, BASE_PATH])
        self.assertEqual(set(exported[2:]), set(self.at))
        self.assertFalse(self.keyboard.registered)

    async def test_registering_and_unregistering_happen_once_and_say_why(self):
        with self.assertLogs("ios-agent.hid", "INFO") as logs:
            await self.keyboard.register("input")
            await self.keyboard.register("input")
            await self.keyboard.unregister("idle")
            await self.keyboard.unregister("idle")
        self.bluez.register_application.assert_awaited_once_with(HID_PATH)
        self.bluez.unregister_application.assert_awaited_once_with(HID_PATH)
        self.assertEqual([line.split(":", 2)[2] for line in logs.output],
                         ["keyboard registered (input)", "keyboard unregistered (idle)"])

    async def test_bluez_already_holding_it_or_no_longer_holding_it_is_not_an_error(self):
        self.bluez.register_application.side_effect = DBusError("org.bluez.Error.AlreadyExists", "Already Exists")
        self.bluez.unregister_application.side_effect = DBusError("org.bluez.Error.DoesNotExist", "Does Not Exist")
        await self.keyboard.register("input")
        self.assertTrue(self.keyboard.registered)
        await self.keyboard.unregister("idle")
        self.assertFalse(self.keyboard.registered)

    async def test_a_keyboard_bluez_would_not_take_back_is_still_registered(self):
        await self.keyboard.register("input")
        self.bluez.unregister_application.side_effect = DBusError("org.bluez.Error.Failed", "busy")
        with self.assertRaises(DBusError):
            await self.keyboard.unregister("idle")
        self.assertTrue(self.keyboard.registered, "the phone still has it: the next idle check tries again")
        self.bluez.register_application.side_effect = DBusError("org.bluez.Error.Failed", "busy")
        self.keyboard.registered = False
        with self.assertRaises(DBusError):
            await self.keyboard.register("input")
        self.assertFalse(self.keyboard.registered)

    MINE, OTHER = "/org/bluez/hci0/dev_5A_10_22_33_44_55", "/org/bluez/hci0/dev_11_22_33_44_55_66"

    def subscribe(self):
        for report in self.keyboard.reports.values():
            report.StartNotify()

    def write_leds(self, device):
        self.at[HID_PATH + "/s0/c5"].WriteValue(b"\x00", {"device": Variant("o", device)})

    async def test_the_owners_led_write_with_every_report_subscribed_is_its_word_that_it_has_the_keyboard(self):
        await self.keyboard.register("input")
        self.keyboard.owner(self.MINE, True)
        self.write_leds(self.MINE)
        self.assertFalse(self.keyboard.taken.is_set(), "no report has a subscriber yet")
        reports = list(self.keyboard.reports.values())
        for report in reports[:-1]:
            report.StartNotify()
        self.assertFalse(self.keyboard.taken.is_set(), "one report still has none")
        with self.assertLogs("ios-agent.hid", "INFO") as logs:
            reports[-1].StartNotify()
        self.assertTrue(self.keyboard.taken.is_set())
        self.assertIn("phone took the keyboard", logs.output[0])
        self.assertIn("it wrote the keyboard LEDs", logs.output[0])
        await self.keyboard.unregister("idle")
        self.assertFalse(self.keyboard.taken.is_set(), "offered again, it is to be taken again")
        await self.keyboard.register("input")
        self.keyboard.owner(self.MINE, True)
        self.assertFalse(self.keyboard.taken.is_set(), "and nothing of the last offer counts towards this one")
        self.assertFalse(any(report.notifying for report in reports))

    async def test_another_devices_led_write_is_not_the_owners(self):
        with patch.object(le_hid, "SUBSCRIBED_SETTLE_SECONDS", 0.01):
            await self.keyboard.register("pairing window")
            self.keyboard.owner(self.MINE, False)  # the owner is connected, and so is another paired device
            self.subscribe()
            self.write_leds(self.OTHER)
            self.at[HID_PATH + "/s0/c5"].WriteValue(b"\x00", {})  # and a write that names nobody
            await asyncio.sleep(0.02)
            self.assertFalse(self.keyboard.taken.is_set())
            self.keyboard.owner(self.MINE, True)  # the other one disconnected: its subscriptions may be what is left
            await asyncio.sleep(0.02)
            self.assertFalse(self.keyboard.taken.is_set())
            self.write_leds(self.MINE)
            self.assertTrue(self.keyboard.taken.is_set())

    async def test_a_write_from_before_the_daemon_knew_the_owners_device_counts_once_it_does(self):
        # A phone that has just paired writes before the daemon's next look has found it under its address.
        await self.keyboard.register("pairing window")
        self.keyboard.owner(None, True)
        self.subscribe()
        self.write_leds(self.MINE)
        self.assertFalse(self.keyboard.taken.is_set())
        self.keyboard.owner(self.MINE, True)
        self.assertTrue(self.keyboard.taken.is_set())

    async def test_a_phone_that_subscribes_and_writes_no_leds_has_it_after_the_wait_if_it_is_alone(self):
        with patch.object(le_hid, "SUBSCRIBED_SETTLE_SECONDS", 0.02), self.assertLogs("ios-agent.hid", "INFO") as logs:
            await self.keyboard.register("input")
            self.keyboard.owner(self.MINE, True)
            self.at[HID_PATH + "/s0/c7"].StartNotify()  # the consumer report alone
            await asyncio.sleep(0.03)
            self.assertFalse(self.keyboard.taken.is_set())
            self.subscribe()
            self.assertFalse(self.keyboard.taken.is_set())
            await asyncio.sleep(0.03)
            self.assertTrue(self.keyboard.taken.is_set())
        self.assertIn("it subscribed and wrote no keyboard LEDs", logs.output[-1])

    async def test_a_phone_that_left_after_subscribing_has_not_taken_it(self):
        with patch.object(le_hid, "SUBSCRIBED_SETTLE_SECONDS", 0.02):
            await self.keyboard.register("pairing window")
            self.keyboard.owner(self.MINE, True)
            self.subscribe()
            self.keyboard.owner(None, True)
            await asyncio.sleep(0.03)
        self.assertFalse(self.keyboard.taken.is_set())

    async def test_a_report_that_loses_its_last_subscriber_takes_the_keyboard_back_and_says_so(self):
        heard = []
        self.keyboard.changed = lambda: heard.append(1)
        await self.keyboard.register("input")
        self.keyboard.owner(self.MINE, True)
        self.subscribe()
        self.write_leds(self.MINE)
        self.assertTrue(self.keyboard.taken.is_set())
        self.keyboard.reports[1].StopNotify()
        self.assertFalse(self.keyboard.taken.is_set())
        self.assertEqual(heard, [1])
        self.keyboard.reports[1].StartNotify()  # it subscribes again: it has it again
        self.assertTrue(self.keyboard.taken.is_set())

    async def test_the_keyboard_counts_as_on_offer_from_the_moment_bluez_is_asked(self):
        seen = []
        self.bluez.register_application.side_effect = lambda path: seen.append(
            (self.keyboard.registering, self.keyboard.registered))
        await self.keyboard.register("input")
        self.assertEqual(seen, [(True, False)])
        self.assertEqual((self.keyboard.registering, self.keyboard.registered), (False, True))
        self.keyboard.registered = False
        self.bluez.register_application.side_effect = DBusError("org.bluez.Error.Failed", "busy")
        with self.assertRaises(DBusError):
            await self.keyboard.register("input")
        self.assertFalse(self.keyboard.registering)
