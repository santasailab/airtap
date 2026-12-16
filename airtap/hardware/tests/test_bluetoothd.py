import asyncio
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from dbus_fast import MessageType

from airtap.hardware.ios_agent import bluetoothd


class Bus:
    def __init__(self, answers):
        self.answers = list(answers)

    async def call(self, message):
        assert (message.member, message.body) == ("GetNameOwner", ["org.bluez"])
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            return SimpleNamespace(message_type=MessageType.ERROR, body=["no owner"],
                                   error_name="org.freedesktop.DBus.Error.NameHasNoOwner")
        return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[answer], error_name=None)


class BluetoothdTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_is_the_name_none_when_it_is_not_running_and_unknown_when_the_bus_does_not_say(self):
        self.assertEqual(await bluetoothd.owner(Bus([":1.5"])), ":1.5")
        self.assertIsNone(await bluetoothd.owner(Bus([None])))
        self.assertIs(await bluetoothd.owner(Bus([TimeoutError()])), bluetoothd.UNKNOWN)

    def test_only_a_clear_answer_counts_as_replaced(self):
        self.assertFalse(bluetoothd.replaced(":1.5", ":1.5"))
        self.assertTrue(bluetoothd.replaced(":1.5", ":1.9"), "crashed and was started again")
        self.assertTrue(bluetoothd.replaced(":1.5", None), "crashed and is not back")
        self.assertFalse(bluetoothd.replaced(":1.5", bluetoothd.UNKNOWN), "a slow bus says nothing about bluetoothd")
        self.assertFalse(bluetoothd.replaced(bluetoothd.UNKNOWN, ":1.9"))

    async def test_the_watch_ends_only_when_bluetoothd_is_a_different_one(self):
        slept = []
        async def sleep(seconds):
            slept.append(seconds)
        with self.assertLogs("ios-agent.bluetoothd", "CRITICAL") as logs:
            await bluetoothd.watch(Bus([":1.5", TimeoutError(), ":1.5", ":1.9"]), ":1.5", every=5, sleep=sleep)
        self.assertEqual(len(slept), 4)
        self.assertIn("was restarted", logs.output[0])

    async def test_the_hid_daemon_ends_itself_for_a_restart(self):
        from unittest.mock import AsyncMock, Mock
        from airtap.hardware.ios_agent.hid_daemon import Daemon
        bluez = Mock()
        bluez.bus = Bus([":1.5", ":1.9"])
        daemon = Daemon("AA:BB:CC:DD:EE:FF", guard=Mock(), bluez=bluez)
        original = bluetoothd.watch
        async def quick(bus, registered_with):
            return await original(bus, registered_with, every=0, sleep=AsyncMock())
        bluetoothd.watch = quick
        try:
            with self.assertLogs("ios-agent.bluetoothd", "CRITICAL"):
                await asyncio.wait_for(daemon._watch_bluetoothd(), 2)
        finally:
            bluetoothd.watch = original
        self.assertTrue(daemon.lost_bluetoothd)
        self.assertTrue(daemon.stop.is_set())


class BatteryClientTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.drop_in = self.root / "run/bluetooth.service.d/zz.conf"
        self.calls = []

    def run_with(self, cmdline, pid="798"):
        (self.root / "proc" / pid).mkdir(parents=True, exist_ok=True)
        (self.root / "proc" / pid / "cmdline").write_bytes(b"\0".join(cmdline) + b"\0")
        def run(argv, **options):
            self.calls.append(argv)
            return SimpleNamespace(stdout=pid + "\n", returncode=0)
        return bluetoothd.stop_battery_client(run=run, drop_in=self.drop_in, proc=self.root / "proc")

    def test_a_charger_imaged_before_the_fix_restarts_bluetoothd_without_its_battery_client_once(self):
        # What an older image starts: `-P input`. The client reads the phone's battery and asks it to pair.
        self.assertTrue(self.run_with([b"/usr/libexec/bluetooth/bluetoothd", b"-P", b"input"]))
        self.assertEqual(self.drop_in.read_text(),
                         "[Service]\nExecStart=\nExecStart=/usr/libexec/bluetooth/bluetoothd -P input,a2dp,avrcp,battery\n")
        self.assertEqual(self.calls[1:], [["systemctl", "daemon-reload"],
                                          ["systemctl", "--no-block", "restart", "bluetooth.service"]])
        # Asked once per start of the charger, whatever bluetoothd runs with afterwards.
        self.calls.clear()
        self.assertFalse(self.run_with([b"/usr/libexec/bluetooth/bluetoothd", b"-P", b"input"]))
        self.assertEqual(self.calls, [])

    def test_a_bluetoothd_already_without_the_client_is_left_alone(self):
        for arguments in ([b"bluetoothd", b"-P", b"input,a2dp,avrcp,battery"], [b"bluetoothd", b"--noplugin=battery"],
                          [b"bluetoothd", b"-Pbattery,input"]):
            self.assertFalse(self.run_with(arguments), arguments)
            self.assertFalse(self.drop_in.exists())
        self.assertFalse(self.run_with([b"bluetoothd"], pid="0"))  # not running: nothing to restart

    def test_the_line_is_the_one_new_images_are_made_with(self):
        bootstrap = (Path(__file__).resolve().parents[3] / "installer/bootstrap.py").read_text()
        self.assertIn("ExecStart=" + bluetoothd.WITHOUT_BATTERY_CLIENT + "\\n", bootstrap)
