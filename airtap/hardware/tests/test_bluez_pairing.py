"""Explicit HID pairing reclaims its agent after a setup-daemon restart."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from dbus_fast import DBusError, MessageType

from airtap.hardware.ios_agent.bluez import ADAPTER_PATH, AGENT_PATH, Agent, BlueZ, adapter_settings


class PairingAgentHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_local_setup_advertises_the_name_shown_in_the_browser(self):
        from airtap import charger
        from airtap.hardware.ios_agent import bluez

        async def exported(choice, name):
            bus = Mock()
            radio = BlueZ()
            radio._setup_adapter = radio._register_agent = radio._watch_connections = AsyncMock()
            radio._set, radio._get = AsyncMock(), AsyncMock(return_value=False)
            with patch.object(charger, "mode", return_value=choice), patch.object(bluez, "ALIAS", name), \
                    patch.object(bluez, "MessageBus", return_value=SimpleNamespace(connect=AsyncMock(return_value=bus))):
                await radio.start()
                ad, = [args[1] for args, _ in bus.export.call_args_list if args[0] == bluez.KEYBOARD_ADVERTISEMENT_PATH]
                return {prop.name: getattr(ad, prop.name) for prop in ad.introspect().properties}

        common = {"Appearance": 0x03C1, "Type": "peripheral", "Discoverable": True, "ServiceUUIDs": ["1812"]}
        for mode in ("connected", "legacy", "pending"):
            self.assertEqual(await exported(mode, "AirTap 1C9F"), common)
        self.assertEqual(await exported("local", "AirTap 1C9F"), {**common, "LocalName": "AirTap 1C9F"})
        self.assertEqual(await exported("local", "Long custom name for an office Pi"), common)

    async def test_the_charger_is_listed_in_settings_only_while_a_window_is_open(self):
        from airtap.hardware.ios_agent.bluez import KEYBOARD_ADVERTISEMENT_PATH, KeyboardAdvertisement
        self.assertEqual(KeyboardAdvertisement().ServiceUUIDs, ["1812"])
        manager = SimpleNamespace(call_request_default_agent=AsyncMock(), call_register_advertisement=AsyncMock(),
                                  call_unregister_advertisement=AsyncMock(side_effect=RuntimeError("does not exist")))
        bluez = BlueZ()
        bluez._iface, bluez._set = AsyncMock(return_value=manager), AsyncMock()
        bluez.close_pairing, bluez.bonded, bluez._watch_pairing = AsyncMock(), AsyncMock(return_value={}), AsyncMock()
        await bluez.open_pairing(5)
        await bluez._pairing_task
        manager.call_register_advertisement.assert_awaited_once_with(KEYBOARD_ADVERTISEMENT_PATH, {})
        bluez.pairing_until = 0.0
        await bluez._close_adapter_pairing()  # one that was never on the air must not stop the window closing
        manager.call_unregister_advertisement.assert_awaited_once_with(KEYBOARD_ADVERTISEMENT_PATH)
        bluez._set.assert_awaited_with("/org/bluez/" + ADAPTER_PATH.rsplit("/", 1)[1], "org.bluez.Adapter1", "Pairable", "b", False)

    async def test_the_keyboard_advertisement_calls_an_absent_phone_back_and_bluez_is_asked_only_on_a_change(self):
        # The daemon's link loop says every second whether the phone is on the cable, paired and not connected.
        from airtap.hardware.ios_agent.bluez import KEYBOARD_ADVERTISEMENT_PATH
        manager = SimpleNamespace(call_request_default_agent=AsyncMock(), call_register_advertisement=AsyncMock(),
                                  call_unregister_advertisement=AsyncMock())
        bluez = BlueZ()
        bluez._iface, bluez._set, bluez.bonded = AsyncMock(return_value=manager), AsyncMock(), AsyncMock(return_value={})
        on, off = manager.call_register_advertisement, manager.call_unregister_advertisement
        for _ in range(3):
            await bluez.list_in_settings(False)
        bluez._iface.assert_not_awaited()  # nothing to take off
        for _ in range(3):
            await bluez.list_in_settings(True)
        on.assert_awaited_once_with(KEYBOARD_ADVERTISEMENT_PATH, {})
        self.assertEqual(bluez._iface.await_count, 1)
        await bluez.open_pairing(5)  # a window on top of it: already on the air
        await bluez.close_pairing()  # and the window closing leaves it there while the phone is still away
        self.assertEqual((on.await_count, off.await_count), (1, 0))
        self.assertFalse(bluez.pairing_open())
        self.assertIsNotNone(bluez.pairing_refusal(), "listed, and still nobody can pair")
        bluez._set.assert_awaited_with(ADAPTER_PATH, "org.bluez.Adapter1", "Pairable", "b", False)
        from airtap.hardware.ios_agent.bluez import KeyboardAdvertisement
        KeyboardAdvertisement(released=bluez._unlisted).Release()  # BlueZ took it off the air itself
        await bluez.list_in_settings(True)
        self.assertEqual(on.await_count, 2, "put back at the next asking")
        await bluez.list_in_settings(False)  # it connected, or left the cable
        await bluez.list_in_settings(False)
        off.assert_awaited_once_with(KEYBOARD_ADVERTISEMENT_PATH)
        await bluez.open_pairing(5)
        await bluez.close_pairing()  # a window with nobody to call back takes it off as it closes
        self.assertEqual((on.await_count, off.await_count), (3, 2))

    async def test_an_advertisement_bluez_refused_is_asked_for_again_and_one_it_already_has_is_not(self):
        manager = SimpleNamespace(call_register_advertisement=AsyncMock(side_effect=DBusError("org.bluez.Error.Failed", "busy")),
                                  call_unregister_advertisement=AsyncMock())
        bluez = BlueZ()
        bluez._iface = AsyncMock(return_value=manager)
        await bluez.list_in_settings(True)
        await bluez.list_in_settings(True)
        self.assertEqual(manager.call_register_advertisement.await_count, 2)
        manager.call_register_advertisement.side_effect = DBusError("org.bluez.Error.AlreadyExists", "Already Exists")
        await bluez.list_in_settings(True)
        await bluez.list_in_settings(True)
        self.assertEqual(manager.call_register_advertisement.await_count, 3)

    async def test_explicit_window_reclaims_hid_agent_before_enabling_pairing(self):
        events = []

        async def select(path):
            events.append(("agent", path))

        async def set_property(path, interface, name, signature, value):
            events.append((name, value))

        manager = SimpleNamespace(call_request_default_agent=AsyncMock(side_effect=select))
        bluez = BlueZ()
        bluez._iface = AsyncMock(return_value=manager)
        bluez.close_pairing = AsyncMock()
        bluez._set = AsyncMock(side_effect=set_property)
        bluez.bonded = AsyncMock(return_value={})
        bluez._watch_pairing = AsyncMock()
        await bluez.open_pairing(5)
        await bluez._pairing_task
        manager.call_request_default_agent.assert_awaited_once_with(AGENT_PATH)
        self.assertLess(events.index(("agent", AGENT_PATH)), events.index(("Pairable", True)))
        self.assertNotIn("Discoverable", dict(events), "an LE pairing needs the charger pairable, not discoverable")
        self.assertTrue(bluez.pairing_open())

    async def test_failed_agent_handoff_never_opens_a_pairing_window(self):
        manager = SimpleNamespace(call_request_default_agent=AsyncMock(side_effect=RuntimeError("unavailable")))
        bluez = BlueZ()
        bluez._iface = AsyncMock(return_value=manager)
        bluez.close_pairing = AsyncMock()
        bluez._set = AsyncMock()
        bluez.bonded = AsyncMock(return_value={})
        bluez._watch_pairing = AsyncMock()
        with self.assertRaises(RuntimeError):
            await bluez.open_pairing(5)
        bluez._set.assert_not_awaited()
        self.assertFalse(bluez.pairing_open())
        self.assertIsNone(bluez._pairing_task)


class PairingWatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_phone_whose_old_pairing_was_dropped_is_trusted_when_it_pairs_again(self):
        # Bonded when the window opened, dropped once the phone refused its old keys, then paired anew.
        phone = {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "alias": "iPhone"}
        bluez = BlueZ()
        bluez.pairing_until = float("inf")
        looks = [{"AA:BB:CC:DD:EE:FF": phone}, {}, {"AA:BB:CC:DD:EE:FF": phone}, {"AA:BB:CC:DD:EE:FF": phone}]
        async def bonded():
            if len(looks) == 1:
                bluez.pairing_until = 0.0  # the window's time is up
            return looks.pop(0)
        bluez.bonded = bonded
        bluez._set = AsyncMock()
        bluez._close_adapter_pairing = AsyncMock()
        with patch.object(asyncio, "sleep", AsyncMock()):
            await bluez._watch_pairing({"AA:BB:CC:DD:EE:FF"})
        bluez._set.assert_awaited_once_with(phone["path"], "org.bluez.Device1", "Trusted", "b", True)
        self.assertEqual(looks, [], "a pairing does not close the window: it watched until its time was up")
        self.assertFalse(bluez.pairing_open())

    async def test_a_pairing_removed_in_the_window_is_new_when_it_comes_back_between_two_looks(self):
        phone = {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "alias": "iPhone"}
        bluez = BlueZ()
        bluez.pairing_until = float("inf")
        bluez._known = {"AA:BB:CC:DD:EE:FF"}
        adapter = SimpleNamespace(call_remove_device=AsyncMock())
        bluez._iface = AsyncMock(return_value=adapter)
        bluez.devices = AsyncMock(return_value={"AA:BB:CC:DD:EE:FF": phone})
        bluez.bonded = AsyncMock(return_value={})  # gone once removed
        self.assertTrue(await bluez.forget("aa:bb:cc:dd:ee:ff"))
        adapter.call_remove_device.assert_awaited_once_with(phone["path"])
        bluez.bonded = AsyncMock(return_value={"AA:BB:CC:DD:EE:FF": phone})  # paired again before the watcher looked
        bluez._set = AsyncMock()
        self.assertEqual(await bluez._trust_new(), {"AA:BB:CC:DD:EE:FF"})
        bluez._set.assert_awaited_once_with(phone["path"], "org.bluez.Device1", "Trusted", "b", True)

    async def test_closing_the_window_trusts_a_phone_that_paired_since_the_watcher_last_looked(self):
        # Setup closes the window as soon as the phone is linked; the watcher looks once a second.
        phone = {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "alias": "iPhone"}
        bluez = BlueZ()
        bluez.pairing_until = float("inf")
        bluez._known = set()
        bluez.bonded = AsyncMock(return_value={"AA:BB:CC:DD:EE:FF": phone})
        bluez._set = AsyncMock()
        bluez._close_adapter_pairing = AsyncMock()
        await bluez.close_pairing()
        bluez._set.assert_awaited_once_with(phone["path"], "org.bluez.Device1", "Trusted", "b", True)
        self.assertFalse(bluez.pairing_open())
        await bluez.close_pairing()  # a closed window trusts nothing
        bluez._set.assert_awaited_once()

    async def test_a_pairing_being_removed_is_never_taken_for_one_just_made(self):
        # The watcher looks while BlueZ is still removing the old pairing, or BlueZ keeps it listed.
        phone = {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "alias": "iPhone"}
        bluez = BlueZ()
        bluez.pairing_until = float("inf")
        bluez._known = {"AA:BB:CC:DD:EE:FF"}
        bluez.bonded = AsyncMock(return_value={"AA:BB:CC:DD:EE:FF": phone})
        bluez.devices = AsyncMock(return_value={"AA:BB:CC:DD:EE:FF": phone})
        bluez._set = AsyncMock()
        looks = []
        async def removing(path):
            looks.append(await bluez._trust_new())
        bluez._iface = AsyncMock(return_value=SimpleNamespace(call_remove_device=removing))
        await bluez.forget("AA:BB:CC:DD:EE:FF")
        looks.append(await bluez._trust_new())
        self.assertEqual(looks, [set(), set()])
        bluez._set.assert_not_awaited()


class OnlyThePhoneOnTheCableTests(unittest.IsolatedAsyncioTestCase):
    """An LE pairing is answered before its sender's own address is known, so who paired is checked after."""
    PHONE, STRANGER = "AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"

    def window(self, now):
        bluez = BlueZ()
        bluez.pairing_until = float("inf")
        bluez._known, bluez._only = set(), self.PHONE
        bluez.bonded = AsyncMock(side_effect=lambda: {a: d for a, d in now.items()})
        bluez.devices = bluez.bonded
        bluez._set = AsyncMock()
        self.adapter = SimpleNamespace(call_remove_device=AsyncMock(side_effect=lambda path: now.pop(
            next(a for a, d in now.items() if d["path"] == path))))
        bluez._iface = AsyncMock(return_value=self.adapter)
        return bluez

    async def test_the_phones_identity_address_is_the_one_read_over_usb_and_it_is_trusted(self):
        # In testing, the pairing came from a private address and BlueZ listed it under the phone's own, the
        # address `ideviceinfo -k BluetoothAddress` gave over the cable.
        phone = {"path": "/org/bluez/hci0/dev_5F_11_22_33_44_55", "alias": "iPhone"}
        bluez = self.window({self.PHONE: phone})
        with self.assertLogs("ios-agent.bluez", "WARNING"):
            self.assertEqual(await bluez._trust_new(), {self.PHONE})
        bluez._set.assert_awaited_once_with(phone["path"], "org.bluez.Device1", "Trusted", "b", True)
        self.adapter.call_remove_device.assert_not_awaited()

    async def test_a_pairing_under_any_other_address_is_removed_at_once_and_never_trusted(self):
        now = {self.STRANGER: {"path": "/org/bluez/hci0/dev_11_22_33_44_55_66", "alias": "Someone"}}
        bluez = self.window(now)
        with self.assertLogs("ios-agent.bluez", "ERROR") as logs:
            self.assertEqual(await bluez._trust_new(), set())
        self.adapter.call_remove_device.assert_awaited_once_with("/org/bluez/hci0/dev_11_22_33_44_55_66")
        bluez._set.assert_not_awaited()
        self.assertEqual(now, {})
        self.assertIn("not the phone on this charger's cable", logs.output[0])
        self.assertTrue(bluez.pairing_open(), "the window stays open for the phone")
        # The phone pairs after the stranger was turned away.
        now[self.PHONE] = {"path": "/org/bluez/hci0/dev_AA", "alias": "iPhone"}
        with self.assertLogs("ios-agent.bluez", "WARNING"):
            self.assertEqual(await bluez._trust_new(), {self.PHONE})

    async def test_a_stranger_bluez_will_not_remove_is_still_never_trusted(self):
        now = {self.STRANGER: {"path": "/org/bluez/hci0/dev_11", "alias": "Someone"}}
        bluez = self.window(now)
        self.adapter.call_remove_device.side_effect = RuntimeError("busy")
        with self.assertLogs("ios-agent.bluez", "ERROR"):
            self.assertEqual(await bluez._trust_new(), set())
            self.assertEqual(await bluez._trust_new(), set())
        self.assertEqual(self.adapter.call_remove_device.await_count, 2, "tried again at the next look")
        bluez._set.assert_not_awaited()

    async def test_closing_the_window_turns_away_a_stranger_that_paired_since_the_last_look(self):
        now = {self.STRANGER: {"path": "/org/bluez/hci0/dev_11", "alias": "Someone"}}
        bluez = self.window(now)
        bluez._close_adapter_pairing = AsyncMock()
        with self.assertLogs("ios-agent.bluez", "ERROR"):
            await bluez.close_pairing()
        self.assertEqual(now, {})
        self.assertIsNone(bluez._only)

    async def test_opening_a_window_records_whose_it_is(self):
        bluez = BlueZ()
        bluez._iface = AsyncMock(return_value=SimpleNamespace(call_request_default_agent=AsyncMock()))
        bluez.close_pairing, bluez._set, bluez._watch_pairing = AsyncMock(), AsyncMock(), AsyncMock()
        bluez.bonded = AsyncMock(return_value={})
        await bluez.open_pairing(5, only="aa:bb:cc:dd:ee:ff")
        await bluez._pairing_task
        self.assertEqual(bluez._only, self.PHONE)


class PairingAgentTests(unittest.TestCase):
    """The agent cannot tell whose pairing it is asked about; it can tell when none is allowed."""

    def ask(self, bluez):
        agent = Agent(bluez.pairing_refusal)
        agent._gate("authorization", "/org/bluez/hci0/dev_5F_11_22_33_44_55")

    def test_nothing_pairs_outside_a_window(self):
        bluez = BlueZ(may_pair=lambda: True)
        with self.assertLogs("ios-agent.bluez", "WARNING") as logs, self.assertRaises(DBusError):
            self.ask(bluez)
        self.assertIn("pairing window closed", logs.output[0])

    def test_nothing_pairs_in_a_window_with_the_phone_off_the_cable(self):
        on_cable = [False]
        bluez = BlueZ(may_pair=lambda: on_cable[0])
        bluez.pairing_until = float("inf")
        with self.assertLogs("ios-agent.bluez", "WARNING") as logs, self.assertRaises(DBusError):
            self.ask(bluez)
        self.assertIn("not on the charger's cable", logs.output[0])
        on_cable[0] = True
        with self.assertLogs("ios-agent.bluez", "INFO"):
            self.ask(bluez)



class LeOnlyTests(unittest.IsolatedAsyncioTestCase):
    """At start the classic radio is switched off, which the kernel allows only while the adapter is powered off."""
    INFO = "hci0:\tPrimary controller\n\taddr D8:3A:DD:00:00:01 version 12 manufacturer 305 class 0x000000\n" \
           "\tsupported settings: powered connectable bondable ssp br/edr le advertising secure-conn\n" \
           "\tcurrent settings: {}\n\tname charger\n"

    def adapter(self, *, switches=True, answers=True):
        bluez, self.steps = BlueZ(), []
        current = {"powered", "bondable", "ssp", "br/edr", "le", "secure-conn"}

        async def btmgmt(*words):
            self.steps.append(" ".join(words))
            if not answers:
                raise TimeoutError()
            if words == ("bredr", "off") and switches and "powered" not in current:
                current.discard("br/edr")
            return self.INFO.format(" ".join(sorted(current))) if words == ("info",) else ""

        async def set_property(path, interface, name, signature, value):
            self.assertEqual((path, name), (ADAPTER_PATH, "Powered"))
            self.steps.append("power " + ("on" if value else "off"))
            (current.add if value else current.discard)("powered")

        bluez._btmgmt, bluez._set = btmgmt, set_property
        return bluez

    def test_current_settings_are_read_from_btmgmt_info(self):
        self.assertEqual(adapter_settings(self.INFO.format("powered le secure-conn")), {"powered", "le", "secure-conn"})
        self.assertIsNone(adapter_settings("Invalid index\n"))

    async def test_classic_is_switched_off_with_the_adapter_powered_off_and_checked(self):
        bluez = self.adapter()
        with self.assertLogs("ios-agent.bluez", "INFO") as logs:
            await bluez.le_only()
        self.assertEqual(self.steps, ["info", "power off", "bredr off", "power on", "info"])
        self.assertIn("LE only", logs.output[0])
        self.steps.clear()
        await bluez.le_only()
        self.assertEqual(self.steps, ["info"], "already LE only: the adapter is not powered off again")

    async def test_an_adapter_that_keeps_classic_on_is_a_warning_and_is_left_powered(self):
        bluez = self.adapter(switches=False)
        with self.assertLogs("ios-agent.bluez", "WARNING") as logs:
            await bluez.le_only()
        self.assertEqual(self.steps[-2:], ["power on", "info"])
        self.assertIn("could not make the adapter LE only", logs.output[0])

    async def test_btmgmt_that_does_not_answer_is_a_warning_and_nothing_is_powered_off(self):
        bluez = self.adapter(answers=False)
        with self.assertLogs("ios-agent.bluez", "WARNING"):
            await bluez.le_only()  # the daemon still starts
        self.assertEqual(self.steps, ["info"])


class ConnectionWatchTests(unittest.TestCase):
    """bluetoothd's word on a device connecting or leaving reaches the daemon as it happens."""

    def signal(self, interface="org.bluez.Device1", changed=("Connected",), member="PropertiesChanged"):
        return SimpleNamespace(message_type=MessageType.SIGNAL, member=member,
                               body=[interface, {name: object() for name in changed}, []])

    def test_only_a_devices_connection_changing_is_passed_on(self):
        heard = []
        bluez = BlueZ(connection_changed=lambda: heard.append(1))
        bluez._on_message(self.signal())
        self.assertEqual(len(heard), 1)
        bluez._on_message(self.signal(changed=("RSSI",)))
        bluez._on_message(self.signal(interface="org.bluez.Adapter1"))
        bluez._on_message(SimpleNamespace(message_type=MessageType.METHOD_RETURN, member=None, body=[]))
        self.assertEqual(len(heard), 1)

    def test_a_device_that_is_removed_is_passed_on_too(self):
        # RemoveDevice takes a connected phone away without its Connected ever changing.
        heard = []
        bluez = BlueZ(connection_changed=lambda: heard.append(1))
        removed = lambda *interfaces: SimpleNamespace(message_type=MessageType.SIGNAL, member="InterfacesRemoved",
                                                      body=["/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", list(interfaces)])
        bluez._on_message(removed("org.freedesktop.DBus.Properties", "org.bluez.Device1"))
        self.assertEqual(len(heard), 1)
        bluez._on_message(removed("org.bluez.GattService1"))
        self.assertEqual(len(heard), 1)

    def test_both_signals_are_asked_of_the_bus(self):
        asked = []
        async def call(message):
            asked.append(message.body[0])
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN)
        bluez = BlueZ()
        bluez.bus = SimpleNamespace(call=call, add_message_handler=asked.append)
        asyncio.run(bluez._watch_connections())
        self.assertIn("member='PropertiesChanged',arg0='org.bluez.Device1'", asked[0])
        self.assertIn("interface='org.freedesktop.DBus.ObjectManager',member='InterfacesRemoved'", asked[1])
        self.assertEqual(asked[2], bluez._on_message)
