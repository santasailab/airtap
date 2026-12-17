"""The charger's keyboard and pointer as HID over GATT: Bluetooth LE only, no classic channel.

Two GATT applications, as in testing. The HID service is one of its own so that it can be taken away
and put back while the LE link stays up: iOS drops the keyboard when the service goes and takes it
again 0.6-0.7 s after it returns (a test charger and an iPhone on iOS 27.2.1, 3 runs of 3). While it
is away the phone shows its own on-screen keyboard. Device Information and Battery stay registered
for as long as the daemon runs.

Every HID value needs an encrypted link, so only a paired phone can read the report map, subscribe or
write. BlueZ notifies every central that has subscribed; keeping that to the one phone on the cable is
the daemon's job (hid_daemon, `_see_phone`).

Who took the keyboard: BlueZ names the device with a write (`options["device"]`) and with nothing else.
`StartNotify` comes once, for a report's first subscriber, and `StopNotify` when its last one has gone;
neither says who. So the keyboard counts as taken by the phone on the cable when every input report has
a subscriber and that phone's device wrote the keyboard LEDs. Any paired central could do both before
a review, and another person's iPhone had paired during someone else's setup.
"""
import asyncio
import logging
import time

from dbus_fast import DBusError, PropertyAccess, Variant
from dbus_fast.service import ServiceInterface, dbus_property, method

from .hid_descriptor import (ABSOLUTE_POINTER, REPORT_ABSOLUTE, REPORT_CONSUMER, REPORT_DESCRIPTOR, REPORT_KEYBOARD,
                             REPORT_MOUSE)

log = logging.getLogger("ios-agent.hid")

HID_PATH = "/ios_agent/hid"  # the keyboard and pointer: registered only while input is being sent
BASE_PATH = "/ios_agent/base"  # device information and battery: always registered
INPUT, OUTPUT = 1, 2  # report types in a Report Reference descriptor
# iOS subscribes to the input reports and then writes the keyboard LED report; that write is its word that
# it has taken the keyboard. In testing it subscribed to all four (keyboard, absolute pointer, consumer,
# mouse) and wrote 30-120 ms after the last (an iPhone on iOS 27.2.1). An iOS that subscribed and wrote
# nothing is taken to have it this long after, and only with no other paired device connected since the
# keyboard was offered: a subscription names nobody.
# ponytail: one iPhone measured, and it always wrote; this is the knob if another iOS does not.
SUBSCRIBED_SETTLE_SECONDS = 1.0


class Service(ServiceInterface):
    def __init__(self, path, uuid):
        super().__init__("org.bluez.GattService1")
        self.path, self.uuid = path, uuid

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self.uuid

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> "b":
        return True

    def props(self):
        return {"UUID": Variant("s", self.uuid), "Primary": Variant("b", True)}


class Characteristic(ServiceInterface):
    def __init__(self, path, service, uuid, flags, value=b"", on_write=None, on_subscribe=None, on_unsubscribe=None):
        super().__init__("org.bluez.GattCharacteristic1")
        self.path, self.service, self.uuid, self.flags = path, service, uuid, flags
        self.value, self.on_write = bytes(value), on_write
        self.on_subscribe, self.on_unsubscribe = on_subscribe, on_unsubscribe
        self.notifying = False  # BlueZ's word that at least one central has subscribed

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self.uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> "o":
        return self.service

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        return self.flags

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> "ay":
        return self.value

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":
        return self.value[options["offset"].value if "offset" in options else 0:]

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}"):
        if self.on_write:
            device = options.get("device")  # the BlueZ object path of whoever wrote
            self.on_write(device.value if device is not None else None)

    @method()
    def StartNotify(self):
        self.notifying = True
        if self.on_subscribe:
            self.on_subscribe()

    @method()
    def StopNotify(self):
        self.notifying = False
        if self.on_unsubscribe:
            self.on_unsubscribe()

    def send(self, value: bytes) -> None:
        """Notify whoever has subscribed. BlueZ sends on every change signal, a repeated value included."""
        self.value = bytes(value)
        self.emit_properties_changed({"Value": self.value})

    def props(self):
        return {"UUID": Variant("s", self.uuid), "Service": Variant("o", self.service), "Flags": Variant("as", self.flags)}


class Descriptor(ServiceInterface):
    def __init__(self, path, characteristic, uuid, value):
        super().__init__("org.bluez.GattDescriptor1")
        self.path, self.characteristic, self.uuid, self.value = path, characteristic, uuid, bytes(value)

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self.uuid

    @dbus_property(access=PropertyAccess.READ)
    def Characteristic(self) -> "o":
        return self.characteristic

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        return ["read"]

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":
        return self.value

    def props(self):
        return {"UUID": Variant("s", self.uuid), "Characteristic": Variant("o", self.characteristic),
                "Flags": Variant("as", ["read"])}


class Application(ServiceInterface):
    def __init__(self, objects):
        super().__init__("org.freedesktop.DBus.ObjectManager")
        self.objects = objects

    @method()
    def GetManagedObjects(self) -> "a{oa{sa{sv}}}":
        return {o.path: {o.name: o.props()} for o in self.objects}


class Keyboard:
    """The two applications, and whether the phone has taken the keyboard since it was last offered.

    `bluez` registers and unregisters an application by its path (bluez.BlueZ) and holds the bus.
    `changed` is called when a report loses its last subscriber, so that the daemon looks again at once.
    """

    def __init__(self, bluez, changed=None):
        self.bz = bluez
        self.changed = changed
        self.registered = False  # the HID application is registered: the keyboard is on offer to the phone
        self.registering = False  # BlueZ has been asked to register it and has not answered yet
        self.taken = asyncio.Event()  # the phone on the cable has taken it since
        self.reports: dict[int, Characteristic] = {}  # report ID -> its input characteristic
        self._objects: list = []
        self._lock = asyncio.Lock()  # one registration or removal at a time
        self._offered_at = 0.0
        self._settle: asyncio.TimerHandle | None = None
        self._owner: str | None = None  # the phone on the cable as BlueZ's device path, while paired and connected
        self._crowded = False  # another paired device has been connected since the keyboard was offered
        self._led_writers: set = set()  # device paths that wrote the keyboard LEDs since it was offered
        self._build()

    def _build(self) -> None:
        def service(path, uuid):
            self._objects.append(Service(path, uuid))
            return path

        def characteristic(service, n, uuid, flags, value=b"", **hooks):
            c = Characteristic(f"{service}/c{n}", service, uuid, flags, value, **hooks)
            self._objects.append(c)
            return c

        def report(n, report_id, kind, size, **hooks):
            flags = (["read", "notify", "encrypt-read", "encrypt-notify"] if kind == INPUT
                     else ["read", "write", "write-without-response", "encrypt-read", "encrypt-write"])
            c = characteristic(hid, n, "2a4d", flags, bytes(size), **hooks)
            self._objects.append(Descriptor(f"{c.path}/d0", c.path, "2908", bytes([report_id, kind])))
            return c

        hid = service(f"{HID_PATH}/s0", "1812")
        characteristic(hid, 0, "2a4e", ["read", "write-without-response"], b"\x01")  # protocol mode: report
        characteristic(hid, 1, "2a4b", ["read", "encrypt-read"], REPORT_DESCRIPTOR)  # report map
        characteristic(hid, 2, "2a4a", ["read"], bytes([0x11, 0x01, 0x00, 0x02]))  # HID 1.11, normally connectable
        characteristic(hid, 3, "2a4c", ["write-without-response"])  # control point (suspend): nothing to do
        taking = {"on_subscribe": self._look, "on_unsubscribe": self._unsubscribed}
        self.reports[REPORT_KEYBOARD] = report(4, REPORT_KEYBOARD, INPUT, 8, **taking)
        report(5, REPORT_KEYBOARD, OUTPUT, 1, on_write=self._leds_written)
        if ABSOLUTE_POINTER:
            self.reports[REPORT_ABSOLUTE] = report(6, REPORT_ABSOLUTE, INPUT, 5, **taking)
        self.reports[REPORT_CONSUMER] = report(7, REPORT_CONSUMER, INPUT, 2, **taking)
        self.reports[REPORT_MOUSE] = report(8, REPORT_MOUSE, INPUT, 5, **taking)
        information = service(f"{BASE_PATH}/s1", "180a")
        characteristic(information, 0, "2a29", ["read"], b"AirTap")  # manufacturer
        # PnP ID: a USB vendor ID (0x02), the Linux Foundation's 0x1D6B, product 0x0246, version 1.00.
        characteristic(information, 1, "2a50", ["read"], bytes([0x02, 0x6B, 0x1D, 0x46, 0x02, 0x00, 0x01]))
        characteristic(service(f"{BASE_PATH}/s2", "180f"), 0, "2a19", ["read", "notify"], b"\x64")  # battery: 100 %

    async def start(self) -> None:
        """Put both applications on the bus and register the one that stays."""
        for root in (HID_PATH, BASE_PATH):
            self.bz.bus.export(root, Application([o for o in self._objects if o.path.startswith(root)]))
        for o in self._objects:
            self.bz.bus.export(o.path, o)
        await self.bz.register_application(BASE_PATH)

    async def register(self, reason: str) -> None:
        """Offer the phone the keyboard. `reason` goes in the journal: input, pairing window, pairing check."""
        async with self._lock:
            if self.registered:
                return
            self._nothing()
            self._offered_at = time.monotonic()
            self.registering = True  # on offer to whoever is connected from here on, before BlueZ has answered
            try:
                await self.bz.register_application(HID_PATH)
            except DBusError as error:
                if error.type != "org.bluez.Error.AlreadyExists":
                    raise
            finally:
                self.registering = False
            self.registered = True
            # With the unregistered line below, this is how a "my keyboard vanished" report is read.
            log.info("keyboard registered (%s)", reason)

    async def unregister(self, reason: str) -> None:
        """Take the keyboard away, so that the phone shows its own again."""
        async with self._lock:
            if not self.registered:
                return
            self.registered = False  # at once: nothing more is to be sent through a keyboard that is going
            self.lost()
            try:
                await self.bz.unregister_application(HID_PATH)
            except DBusError as error:
                if error.type != "org.bluez.Error.DoesNotExist":
                    self.registered = True  # the phone still has it: whoever asked tries again
                    raise
            self._nothing()
            log.info("keyboard unregistered (%s)", reason)

    def _nothing(self) -> None:
        """As BlueZ has it on either side of a registration: no subscriber, and nobody has written."""
        self.lost()
        self._crowded = False
        self._led_writers.clear()
        for report in self.reports.values():
            report.notifying = False
            report.value = bytes(len(report.value))

    def lost(self) -> None:
        """Whoever had taken the keyboard no longer has it: it is to be taken again."""
        self.taken.clear()
        if self._settle:
            self._settle.cancel()
            self._settle = None

    def owner(self, path: str | None, alone: bool) -> None:
        """The daemon's word at each look: the BlueZ device path of the phone on the cable while it is paired
        and connected, else None, and whether it is then the only paired device connected.

        The path is looked up by the phone's address and never read for one: BlueZ keeps the path it gave
        a phone when it first connected, which is named after the private address it paired from.
        """
        self._owner = path
        self._crowded = self._crowded or not alone
        if path is None:
            self.lost()
        self._look()

    def _leds_written(self, device: str | None) -> None:
        if device:  # BlueZ names the writer; a write that names nobody is nobody's word
            self._led_writers.add(device)
        self._look()

    def _unsubscribed(self) -> None:
        """A report lost its last subscriber: reports sent now reach nobody, so the keyboard is to be
        taken again and the daemon is to look (it fails the next input unless the phone has)."""
        self.lost()
        if self.changed:
            self.changed()
        # Forget any held state before a new subscriber can read it. If only one
        # report went away, release held inputs on the remaining subscriptions.
        for report_id in (REPORT_KEYBOARD, REPORT_MOUSE, REPORT_CONSUMER):
            report = self.reports[report_id]
            held = report.value[0] if report_id == REPORT_MOUSE else any(report.value)
            report.value = bytes(len(report.value))
            if held and report.notifying:
                report.send(report.value)

    def _look(self, settled: bool = False) -> None:
        """Whether the phone on the cable has now taken the keyboard. Called when anything it rests on changes."""
        if settled:
            self._settle = None
        if self.taken.is_set() or self._owner is None or not all(r.notifying for r in self.reports.values()):
            return  # a report sent before every one is subscribed could be the one iOS never gets
        if self._owner in self._led_writers:
            self._took("it wrote the keyboard LEDs")
        elif self._crowded:
            return  # a subscription names nobody, and another paired device may have left these behind
        elif settled:
            self._took("it subscribed and wrote no keyboard LEDs")
        elif self._settle is None:
            self._settle = asyncio.get_running_loop().call_later(SUBSCRIBED_SETTLE_SECONDS, self._look, True)

    def _took(self, how: str) -> None:
        if self._settle:
            self._settle.cancel()
            self._settle = None
        if not self.taken.is_set():
            self.taken.set()
            log.info("phone took the keyboard %d ms after it was registered: %s",
                     round((time.monotonic() - self._offered_at) * 1000), how)

    def send(self, report: bytes) -> None:
        """Send one report as hid_descriptor builds it. Its first byte is the report ID, which over GATT is
        the characteristic the rest goes to and is not sent."""
        target = self.reports[report[0]]
        if not target.notifying:
            raise OSError("HID report has no subscriber")
        target.send(report[1:])
