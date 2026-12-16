"""Root Bluetooth setup daemon using BlueZ GATT and encrypted owner setup grants."""

import asyncio
import logging
import os
from pathlib import Path
import re
import signal
import stat
import sys
import time

from dbus_fast import BusType, DBusError, Message, MessageType, PropertyAccess, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_property, method

from device.hardware.ios_agent import bluetoothd
from device.hardware.ios_agent.identity import attached_serial, phone_attached, phone_id
from device.hardware.ios_agent.paths import bluetooth_name
from .cloud_transport import CloudLinkHTTPError, DeviceHTTPS as HTTPSLinkTransport, _atomic_config
from .network_setup import NetworkManagerWiFi
from .controls import ControlsService, RootControlsServer
from .phone_setup import PAIRING_CLOSED, PhoneSetup, PhoneSetupError
from .plug_beacon import COMPANY_ID, CableWatch
from . import choose, mode, network_setup
from .setup_activity import setup_activity
from .setup_protocol import SetupError, SetupService, decode64, strict_json

# Its own name on purpose: the setup log of another change is called LOG in this module, and a second
# LOG here would quietly replace it.
STEP_LOG = logging.getLogger(__name__)


SERVICE_UUID = "70d51000-8c3f-4bd6-b6f6-3b8990e02001"
IDENTITY_UUID = "70d51001-8c3f-4bd6-b6f6-3b8990e02001"
ENROLLMENT_UUID = "70d51009-8c3f-4bd6-b6f6-3b8990e02001"
REQUEST_UUID = "70d51002-8c3f-4bd6-b6f6-3b8990e02001"
RESULT_UUID = "70d51003-8c3f-4bd6-b6f6-3b8990e02001"
COMPLETION_UUID = "70d51004-8c3f-4bd6-b6f6-3b8990e02001"
# One-tap pairing of the keyboard-and-pointer link, as the iPhone app's setup protocol expects.
# Anyone may read the state: one byte, phone_setup's PAIRING_CLOSED or PAIRING_OPEN.
PAIRING_STATE_UUID = "70d51005-8c3f-4bd6-b6f6-3b8990e02001"
# Readable only over an encrypted link, which is what makes the iPhone ask its owner to pair, and only
# while a phone pairing window is open. Its value is the same byte: there is no secret behind it.
PAIRING_UUID = "70d51006-8c3f-4bd6-b6f6-3b8990e02001"
# Present on a charger whose keyboard and pointer are Bluetooth LE only (one byte, 1). The app then pairs
# over the link it already has. Without it the keyboard is classic Bluetooth, and the app must remake its
# link with transport bridging before it pairs (the iPhone app's ChargerSetupBluetooth.setPairingLink).
LE_KEYBOARD_UUID = "70d51007-8c3f-4bd6-b6f6-3b8990e02001"
# Present only on a private charger (one byte, 1). The app then ends setup by asking for the address the
# owner pastes into their own AI (`private.link`, sealed like every setup result).
PRIVATE_UUID = "70d51008-8c3f-4bd6-b6f6-3b8990e02001"
ROOT = "/com/supercharger/setup"
SERVICE_PATH = ROOT + "/service0"
ADVERTISEMENT_PATH = "/com/supercharger/setup_advertisement"
AGENT_PATH = "/com/supercharger/setup_agent"
BLUEZ = "org.bluez"
GATT_SERVICE = BLUEZ + ".GattService1"
GATT_CHARACTERISTIC = BLUEZ + ".GattCharacteristic1"


def note(*parts):
    """One line in the charger's log for what setup did. Never a name, key, address or what the app sent:
    only the step, how it ended and how long it took. Setup used to log nothing, so a step the app showed
    as failed could not be explained from the charger."""
    print("setup:", *parts, file=sys.stderr, flush=True)


def peer_options(options):
    peer = options.get("device")
    value = peer.value if isinstance(peer, Variant) and peer.signature == "o" else None
    if not isinstance(value, str) or not re.fullmatch(r"/org/bluez/hci[0-9]+/dev_(?:[A-Fa-f0-9]{2}_){5}[A-Fa-f0-9]{2}", value):
        raise SetupError("peer_required")
    offset = options.get("offset", Variant("q", 0)).value
    if type(offset) is not int or not 0 <= offset <= 4096:
        raise SetupError("invalid_offset")
    return value, offset


class GattService(ServiceInterface):
    def __init__(self):
        super().__init__(GATT_SERVICE)

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return SERVICE_UUID

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> "b":
        return True


class Characteristic(ServiceInterface):
    def __init__(self, service, kind, uuid, pairing=None):
        super().__init__(GATT_CHARACTERISTIC)
        self.service, self.kind, self.uuid = service, kind, uuid
        self.pairing = pairing or (lambda: PAIRING_CLOSED)  # PhoneSetup.pairing_state
        self._value = b""
        self._notifying = False

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self.uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> "o":
        return SERVICE_PATH

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        # A charger has no screen, so its pairing is Just Works: an encrypted link that proves nobody.
        # "encrypt-read" is the one flag that pairing satisfies; the two stricter ones would have the
        # phone pair, read again and be refused again.
        # Result and pairing_state also expose "notify" so modern apps wake immediately on completion
        # or window open/close without waiting out a polling interval; older apps keep polling ReadValue.
        return {
            "request": ["write"],
            "pairing": ["encrypt-read"],
            "result": ["read", "notify"],
            "pairing_state": ["read", "notify"],
        }.get(self.kind, ["read"])

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> "ay":
        return self._value

    @method()
    def StartNotify(self):
        self._notifying = True

    @method()
    def StopNotify(self):
        self._notifying = False

    def notify(self, value: bytes) -> bool:
        """Push a wake-up signal to subscribed centrals without exposing peer-specific payloads."""
        if not self._notifying:
            return False
        self._value = bytes(value)
        try:
            self.emit_properties_changed({"Value": self._value})
            return True
        except Exception:
            return False

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":
        return self.read_value(options)

    def read_value(self, options):
        try:
            peer, offset = peer_options(options)
            if self.kind == "identity":
                return self.service.read_identity(peer, offset)
            if self.kind == "enrollment":
                return self.service.read_enrollment(peer, offset)
            if self.kind == "result":
                return self.service.read_result(peer, offset)
            if self.kind == "completion":
                return self.service.read_completion(peer, offset)
            if self.kind in ("le_keyboard", "private"):
                return b"\x01"[offset:]
            if self.kind in ("pairing_state", "pairing"):
                state = self.pairing()
                # BlueZ has already required an encrypted link for "pairing". Outside a window that link
                # can only be an older pairing's, and there is nothing to pair: say no.
                if self.kind == "pairing" and state == PAIRING_CLOSED:
                    raise SetupError("pairing_closed", "Pairing is available only in the phone setup step.")
                return bytes([state])[offset:]
            raise SetupError("not_supported")
        except SetupError as error:
            raise DBusError("org.bluez.Error.NotPermitted", error.instruction) from None

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}"):
        self.write_value(value, options)

    def write_value(self, value, options):
        try:
            peer, offset = peer_options(options)
            if self.kind != "request" or offset != 0 or options.get("prepare-authorize", Variant("b", False)).value:
                raise SetupError("invalid_frame")
            self.service.write_frame(peer, bytes(value))
        except SetupError as error:
            if error.code != "invalid_frame":
                note("request refused before it ran:", error.code)
            raise DBusError("org.bluez.Error.NotPermitted", error.instruction) from None


class GattApplication(ServiceInterface):
    def __init__(self, service, pairing=None, private=False):
        super().__init__("org.freedesktop.DBus.ObjectManager")
        self.gatt_service = GattService()
        self.identity = Characteristic(service, "identity", IDENTITY_UUID)
        self.request = Characteristic(service, "request", REQUEST_UUID)
        self.result = Characteristic(service, "result", RESULT_UUID)
        self.completion = Characteristic(service, "completion", COMPLETION_UUID)
        self.pairing_state = Characteristic(service, "pairing_state", PAIRING_STATE_UUID, pairing)
        self.pairing = Characteristic(service, "pairing", PAIRING_UUID, pairing)
        self.le_keyboard = Characteristic(service, "le_keyboard", LE_KEYBOARD_UUID)
        self.objects = {SERVICE_PATH: self.gatt_service, SERVICE_PATH + "/identity": self.identity,
                        SERVICE_PATH + "/request": self.request, SERVICE_PATH + "/result": self.result,
                        SERVICE_PATH + "/completion": self.completion,
                        SERVICE_PATH + "/pairing_state": self.pairing_state, SERVICE_PATH + "/pairing": self.pairing,
                        SERVICE_PATH + "/le_keyboard": self.le_keyboard}
        if service.enrollment_public_key is not None:
            self.objects[SERVICE_PATH + "/enrollment"] = Characteristic(service, "enrollment", ENROLLMENT_UUID)
        if private:
            self.private = Characteristic(service, "private", PRIVATE_UUID)
            self.objects[SERVICE_PATH + "/private"] = self.private

    @method()
    def GetManagedObjects(self) -> "a{oa{sa{sv}}}":
        return self.managed_objects()

    def managed_objects(self):
        objects = {SERVICE_PATH: {GATT_SERVICE: {"UUID": Variant("s", SERVICE_UUID), "Primary": Variant("b", True)}}}
        for path, interface in self.objects.items():
            if isinstance(interface, Characteristic):
                objects[path] = {GATT_CHARACTERISTIC: {"UUID": Variant("s", interface.UUID),
                    "Service": Variant("o", SERVICE_PATH), "Flags": Variant("as", interface.Flags)}}
        return objects


class Advertisement(ServiceInterface):
    def __init__(self, device_id):
        super().__init__(BLUEZ + ".LEAdvertisement1")
        self.local_name = "WO-" + device_id[-4:]

    @dbus_property(access=PropertyAccess.READ)
    def Type(self) -> "s":
        return "peripheral"

    @dbus_property(access=PropertyAccess.READ)
    def Discoverable(self) -> "b":
        # The setup advertisement is always discoverable. Pairing is a separate
        # matter, open only in the phone pairing window (`open_pairing` in bluez.py).
        return True

    @dbus_property(access=PropertyAccess.READ)
    def ServiceUUIDs(self) -> "as":
        return [SERVICE_UUID]

    @dbus_property(access=PropertyAccess.READ)
    def LocalName(self) -> "s":
        return self.local_name

    @method()
    def Release(self):
        pass


class PlugAdvertisement(Advertisement):
    """The same advertisement, also saying whether an iPhone is on this charger's cable.

    The bytes are plug_beacon.py's, as the iPhone app's setup protocol expects.
    """

    def __init__(self, device_id):
        super().__init__(device_id)
        self.beacon = None

    @dbus_property(access=PropertyAccess.READ)
    def ManufacturerData(self) -> "a{qv}":
        return self.manufacturer_data()

    def manufacturer_data(self):
        return {} if self.beacon is None else {COMPANY_ID: Variant("ay", self.beacon)}

    def show(self, beacon):
        """Advertise these bytes from now on; BlueZ re-reads a property that changes."""
        if beacon == self.beacon:
            return False
        self.beacon = beacon
        self.emit_properties_changed({"ManufacturerData": self.manufacturer_data()})
        return True


class SetupPairingAgent(ServiceInterface):
    """Refuses every pairing: setup's own messages are encrypted GATT messages and need no bond.

    The phone does hold an operating-system bond with the charger, made over Bluetooth LE: it is the
    pairing of the keyboard and pointer, which are an LE device too (HID over GATT, le_hid.py). The
    phone starts it, from the app (the app reads the `pairing` characteristic and the iPhone asks its
    owner to pair) or from Settings › Bluetooth; the charger calls no phone and there is no classic
    key. The bond is made only inside the phone pairing window, when the HID daemon's agent is the
    default one (`open_pairing` in bluez.py) and answers in place of this one. Outside a window this
    agent, or the daemon's closed one, says no.
    Setup requests, results and receipts stay encrypted by their own keys whether or not a bond exists.
    """

    def __init__(self, call):
        super().__init__(BLUEZ + ".Agent1")
        self.call = call

    @staticmethod
    def reject_pairing():
        raise DBusError("org.bluez.Error.Rejected", "Pairing is available only in the phone setup step.")

    @method()
    def Release(self):
        pass

    @method()
    def RequestPinCode(self, device: "o") -> "s":
        self.reject_pairing()

    @method()
    def DisplayPinCode(self, device: "o", pincode: "s"):
        self.reject_pairing()

    @method()
    def RequestPasskey(self, device: "o") -> "u":
        self.reject_pairing()

    @method()
    def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
        self.reject_pairing()

    @method()
    def RequestConfirmation(self, device: "o", passkey: "u"):
        self.reject_pairing()

    @method()
    def RequestAuthorization(self, device: "o"):
        self.reject_pairing()

    @method()
    async def AuthorizeService(self, device: "o", uuid: "s"):
        # The owner-authenticated setup service remains reachable without a
        # Bluetooth bond. Existing bonds may reconnect without creating one.
        if uuid.lower() == SERVICE_UUID:
            return
        if re.fullmatch(r"/org/bluez/hci[0-9]+/dev_(?:[A-Fa-f0-9]{2}_){5}[A-Fa-f0-9]{2}", device):
            try:
                result = await self.call(device, "org.freedesktop.DBus.Properties", "Get", "ss", [BLUEZ + ".Device1", "Paired"])
                if len(result) == 1 and isinstance(result[0], Variant) and result[0].signature == "b" and result[0].value is True:
                    return
            except SetupError:
                pass
        self.reject_pairing()

    @method()
    def Cancel(self):
        pass


# How often the charger advertises, in units of 0.625 ms: 152.5 ms, one of the intervals Apple asks
# accessories to use. Linux's own default is 2048 (1.28 s), read on a charger, and at that
# rate the iPhone sometimes did not list the charger at all.
ADVERTISING_INTERVAL = 244


def advertise_often(adapter, root="/sys/kernel/debug/bluetooth"):
    """Set the kernel's advertising interval for this adapter. Best effort: a charger that cannot is only slower to find."""
    try:
        for name in ("adv_min_interval", "adv_max_interval"):  # the smaller first: the kernel keeps min <= max
            Path(root, Path(adapter).name, name).write_text(str(ADVERTISING_INTERVAL))
    except (OSError, ValueError):
        return False
    return True


class BlueZSetupServer:
    def __init__(self, bus, service, *, beacon=None, pairing=None, before_start=None):
        self.bus, self.application = bus, GattApplication(service, pairing, network_setup.is_private())
        self.before_start = before_start
        self.device_id = service.device_id
        # Wake subscribed centrals immediately when an encrypted result transitions out of pending.
        # The single-byte signal carries no peer data; the app still reads its own framed Result.
        previous_ready = getattr(service, "on_result_ready", None)
        def _notify_result():
            if previous_ready is not None:
                previous_ready()
            self.application.result.notify(b"\x01")
        service.on_result_ready = _notify_result
        # The plug-in beacon is an addition: BlueZ that refuses it still advertises setup.
        self.advertisement = PlugAdvertisement(service.device_id) if beacon is not None else Advertisement(service.device_id)
        if beacon is not None:
            self.advertisement.beacon = beacon
        self.alias = service.bluetooth_name
        self.agent = SetupPairingAgent(self.call)
        self.adapter = None
        self.registered_application = self.registered_advertisement = False
        self.registered_agent = False

    async def call(self, path, interface, member, signature="", body=None):
        try:
            reply = await asyncio.wait_for(self.bus.call(Message(destination=BLUEZ, path=path, interface=interface,
                member=member, signature=signature, body=body or [])), timeout=10)
            if reply.message_type != MessageType.METHOD_RETURN:
                raise ValueError()
            return reply.body
        except Exception:
            raise SetupError("bluetooth_unavailable", "Charger Bluetooth setup could not start. Restart the charger.") from None

    async def start(self):
        managed = await self.call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
        if len(managed) != 1 or not isinstance(managed[0], dict):
            raise SetupError("bluetooth_unavailable")
        adapters = [path for path, interfaces in managed[0].items() if BLUEZ + ".GattManager1" in interfaces
                    and BLUEZ + ".LEAdvertisingManager1" in interfaces and re.fullmatch(r"/org/bluez/hci[0-9]+", path)]
        if len(adapters) != 1:
            raise SetupError("bluetooth_unavailable", "The charger needs one Bluetooth adapter that supports setup.")
        self.adapter = adapters[0]
        advertise_often(self.adapter)
        if self.before_start is not None:
            await self.before_start()
        self.bus.export(ROOT, self.application)
        for path, interface in self.application.objects.items():
            self.bus.export(path, interface)
        self.bus.export(ADVERTISEMENT_PATH, self.advertisement)
        self.bus.export(AGENT_PATH, self.agent)
        try:
            await self.call(self.adapter, "org.freedesktop.DBus.Properties", "Set", "ssv", [BLUEZ + ".Adapter1", "Powered", Variant("b", True)])
            await self.call(self.adapter, "org.freedesktop.DBus.Properties", "Set", "ssv", [BLUEZ + ".Adapter1", "Alias", Variant("s", self.alias)])
            await self.close_pairing()
            await self.call("/org/bluez", BLUEZ + ".AgentManager1", "RegisterAgent", "os", [AGENT_PATH, "NoInputNoOutput"])
            self.registered_agent = True
            await self.call("/org/bluez", BLUEZ + ".AgentManager1", "RequestDefaultAgent", "o", [AGENT_PATH])
            await self.call(self.adapter, BLUEZ + ".GattManager1", "RegisterApplication", "oa{sv}", [ROOT, {}])
            self.registered_application = True
            await self.close_pairing()
            try:
                await self.call(self.adapter, BLUEZ + ".LEAdvertisingManager1", "RegisterAdvertisement", "oa{sv}", [ADVERTISEMENT_PATH, {}])
            except SetupError:
                if not isinstance(self.advertisement, PlugAdvertisement):
                    raise
                # Setup matters more than the beacon: advertise as chargers did before it.
                self.bus.unexport(ADVERTISEMENT_PATH)
                self.advertisement = Advertisement(self.device_id)
                self.bus.export(ADVERTISEMENT_PATH, self.advertisement)
                await self.call(self.adapter, BLUEZ + ".LEAdvertisingManager1", "RegisterAdvertisement", "oa{sv}", [ADVERTISEMENT_PATH, {}])
            self.registered_advertisement = True
            # Registration can change the shared adapter state. Close and read
            # it back once; an explicit phone.bind later owns its HID window.
            await self.close_pairing()
            for name, expected in (("Pairable", False), ("Discoverable", False), ("Alias", self.alias)):
                value = await self.call(self.adapter, "org.freedesktop.DBus.Properties", "Get", "ss", [BLUEZ + ".Adapter1", name])
                if len(value) != 1 or not isinstance(value[0], Variant) or value[0].value != expected:
                    raise SetupError("bluetooth_unavailable", "Charger Bluetooth setup could not start safely. Restart the charger.")
        except BaseException:
            await self.stop()
            raise

    def show_beacon(self, beacon):
        """Put new plug-in bytes on the air; a charger advertising without them stays as it is."""
        if isinstance(self.advertisement, PlugAdvertisement) and self.registered_advertisement:
            return self.advertisement.show(beacon)
        return False

    async def close_pairing(self):
        for name in ("Pairable", "Discoverable"):
            await self.call(self.adapter, "org.freedesktop.DBus.Properties", "Set", "ssv", [BLUEZ + ".Adapter1", name, Variant("b", False)])

    async def stop(self):
        for registered, destination, interface, member, path in (
            (self.registered_advertisement, self.adapter, BLUEZ + ".LEAdvertisingManager1", "UnregisterAdvertisement", ADVERTISEMENT_PATH),
            (self.registered_application, self.adapter, BLUEZ + ".GattManager1", "UnregisterApplication", ROOT),
            (self.registered_agent, "/org/bluez", BLUEZ + ".AgentManager1", "UnregisterAgent", AGENT_PATH)):
            if registered:
                try:
                    await self.call(destination, interface, member, "o", [path])
                except SetupError:
                    pass
        self.registered_application = self.registered_advertisement = False
        self.registered_agent = False
        for path in (AGENT_PATH, ADVERTISEMENT_PATH, *self.application.objects, ROOT):
            self.bus.unexport(path)


class SetupDispatcher:
    def __init__(self, network, phone, *, activity=setup_activity, cable_fresh=None,
                 on_wifi_connected=None, on_phone_bound=None):
        self.network, self.phone, self.activity = network, phone, activity
        self.cable_fresh = cable_fresh
        self.on_wifi_connected = on_wifi_connected
        self.on_phone_bound = on_phone_bound
        self.phone_id = None  # The phone the last operation left trusted and paired here, if any.
        self.cable_confirmed = False  # Whether that phone was observed arriving on the cable freshly.

    async def __call__(self, action, authorization):
        started = time.monotonic()
        try:
            value = await self._run(action, authorization)
        except SetupError as error:
            note(action.get("kind"), "failed:", error.code, "after %.1f s" % (time.monotonic() - started))
            raise
        except BaseException as error:
            note(action.get("kind"), "ended with", type(error).__name__, "after %.1f s" % (time.monotonic() - started))
            raise
        note(action.get("kind"), "ok:", value.get("stage") if isinstance(value, dict) else None,
             "in %.1f s" % (time.monotonic() - started))
        return value

    async def _run(self, action, authorization):
        self.phone_id = None
        self.cable_confirmed = False
        authorization.ensure_authorized()
        with self.activity():
            async def effect():
                if action["kind"] in ("private.link", "private.rotate"):
                    rotating = action["kind"] == "private.rotate"
                    try:
                        link = await asyncio.to_thread(network_setup.hand_over, rotate=rotating)
                    except network_setup.LinkUnavailable as error:
                        raise SetupError(error.code, error.instruction) from None
                    return {"stage": "private_link", "privateLink": link,
                            "instruction": "Paste this address into your AI app as a connector. It lets your AI use your iPhone."}
                if action["kind"] == "wifi.scan":
                    return await self.network.scan(action, authorization)
                if action["kind"] == "wifi.configure":
                    value = await self.network.configure(action, authorization)
                    if value.get("stage") == "wifi_connected" and self.on_wifi_connected is not None:
                        try:
                            await self.on_wifi_connected()
                        except Exception:
                            pass  # Best-effort NTP/cloud-link wake must never fail a confirmed Wi-Fi join.
                    return value
                fresh_before = bool(self.cable_fresh()) if self.cable_fresh is not None else False
                if authorization.require_cable_proof and not fresh_before and phone_attached(self.phone.usb_root):
                    raise SetupError(
                        "cable_not_confirmed",
                        "The iPhone on this charger’s cable is set up under another account, and this iPhone is not confirmed on this charger.",
                    )
                function = getattr(self.phone, {"phone.status": "status", "phone.bind": "bind",
                                               "phone.prepare": "prepare", "phone.complete": "complete"}[action["kind"]])
                try:
                    value = await asyncio.to_thread(function, ensure_authorized=authorization.ensure_authorized,
                                                    remaining_seconds=authorization.remaining_seconds)
                except PhoneSetupError as error:
                    raise SetupError(error.code, error.instruction) from None
                # These stages need Trust and a Bluetooth bond made on the phone itself, so the
                # backend may link this phone to the account that ran setup. Others name no phone.
                if value.get("stage") in {"ready_to_calibrate", "phone_prepared", "complete"}:
                    confirmed = fresh_before or (bool(self.cable_fresh()) if self.cable_fresh is not None else False)
                    if authorization.require_cable_proof and not confirmed:
                        raise SetupError(
                            "cable_not_confirmed",
                            "The iPhone on this charger’s cable is set up under another account, and this iPhone is not confirmed on this charger.",
                        )
                    # Prefer the serial PhoneSetup just verified under Trust/pairing rather than
                    # a one-shot sysfs probe that can miss the phone during qvh USB re-enumeration.
                    serial = getattr(self.phone, "last_verified_serial", None) or attached_serial(self.phone.usb_root)
                    self.phone_id = phone_id(serial) if serial else None
                    self.cable_confirmed = bool(self.phone_id and confirmed)
                    if action["kind"] == "phone.bind" and self.on_phone_bound is not None:
                        try:
                            self.on_phone_bound()
                        except Exception:
                            pass
                return value
            # Cancellation must not drop the OTA lock while a privileged thread still runs.
            operation = asyncio.create_task(effect())
            try:
                return await asyncio.shield(operation)
            except SetupError as error:
                # The app is told why; until now the journal was not. Fixed words only: the step and its code.
                code = error.code if isinstance(error.code, str) and re.fullmatch(r'[a-z_]{1,40}', error.code) else 'error'
                STEP_LOG.warning('Setup step %s failed (%s)', action['kind'], code)
                raise
            except asyncio.CancelledError:
                try:
                    await operation
                finally:
                    raise


def root_json(path, *, owner_uid=0):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode) or details.st_uid != owner_uid or details.st_mode & 0o777 != 0o600 or details.st_nlink != 1:
            raise ValueError("Setup configuration must be a root-owned private regular file")
        raw = os.read(descriptor, 4097)
        if len(raw) > 4096:
            raise ValueError("Setup configuration is too large")
        return strict_json(raw)
    finally:
        os.close(descriptor)


class SetupHealth:
    def __init__(self, device_id, path=Path("/var/lib/supercharger-setup/health.json"), *,
                 pid=None, clock=time.time, owner_uid=0):
        self.device_id, self.path = device_id, Path(path)
        self.pid, self.clock, self.owner_uid = pid or os.getpid(), clock, owner_uid

    def publish(self):
        if not self.path.parent.exists():
            self.path.parent.mkdir(mode=0o700, parents=True)
            self.path.parent.chmod(0o700)
        details = self.path.parent.lstat()
        if not stat.S_ISDIR(details.st_mode) or details.st_uid != self.owner_uid or details.st_mode & 0o777 != 0o700:
            raise ValueError("Setup health directory must be private")
        _atomic_config(self.path, {"deviceId": self.device_id, "pid": self.pid, "updatedAt": self.clock(), "ready": True})

    def clear(self):
        try:
            value = root_json(self.path, owner_uid=self.owner_uid)
            if value.get("pid") == self.pid and value.get("deviceId") == self.device_id:
                self.path.unlink()
        except (OSError, ValueError, SetupError):
            pass


async def _nudge_after_wifi():
    """Best-effort nudge to sync wall clock (for TLS on clockless Pis) and wake cloud_link right after Wi-Fi joins."""
    for argv in (
        ("systemctl", "try-restart", "systemd-timesyncd.service"),
        ("systemctl", "kill", "--signal=HUP", "--kill-who=main", "supercharger-device.service"),
    ):
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await asyncio.wait_for(proc.wait(), timeout=3)
        except Exception:
            pass


def first_grant(dispatcher):
    """Only SetupService's authenticated, decrypted and scoped command reaches this point."""
    ready = False

    async def dispatch(action, authorization):
        nonlocal ready
        if ready:
            return await dispatcher(action, authorization)
        authorization.ensure_authorized()
        choose('connected')
        child = await asyncio.create_subprocess_exec(
            'systemctl', '--no-block', 'start', 'supercharger-device.service', 'supercharger-update.timer')
        if await child.wait():
            raise SetupError("setup_unavailable", "Restart the charger and try again.")
        ready = True
        return await dispatcher(action, authorization)
    return dispatch


def after_first_grant(notify):
    """Setup reports failures too. Keep them offline if local setup won the choice."""
    async def completed(hold_id, phone, cable_confirmed=False):
        if mode() == 'connected':
            await notify(hold_id, phone, cable_confirmed)
    return completed


async def serve():
    if os.geteuid() != 0:
        raise ValueError("Bluetooth setup must run as root")
    # This root service starts on every card from the signed runtime, so it also takes a private card's
    # flash-time choice and keeps its phone tools published (network_setup.py).
    choice = mode()
    if choice == 'local':
        from .local_setup import serve as local_setup
        return await local_setup()
    if choice == 'legacy':
        network_setup.start_private_network()
    try:
        restarting = bluetoothd.stop_battery_client()
    except Exception:  # noqa: BLE001 - setup with the battery client is better than no setup
        restarting = False
        note("bluetoothd's battery client could not be turned off; the first Pair tap may go unanswered")
    if restarting:
        # systemd stops this program as it restarts bluetoothd, and starts it again afterwards.
        note("bluetoothd is being started again without its battery client")
        await asyncio.sleep(20)
        raise RuntimeError("bluetoothd was restarted")
    setup = root_json(Path("/etc/supercharger/setup.json"))
    cloud = root_json(Path("/etc/supercharger/ota.json"))
    if (set(setup) != {"deviceId", "setupKey"} or set(cloud) != {"backendUrl", "deviceId", "token"}
            or setup["deviceId"] != cloud["deviceId"]):
        raise ValueError("Setup identity does not match the enrolled charger")
    enrollment_path = Path("/etc/supercharger/enrollment.json")
    enrollment_key = None
    if enrollment_path.exists() or enrollment_path.is_symlink():
        enrollment = root_json(enrollment_path)
        if set(enrollment) != {"deviceId", "publicKey"} or enrollment["deviceId"] != setup["deviceId"]:
            raise ValueError("Enrollment identity does not match the charger")
        enrollment_key = enrollment["publicKey"]
    transport = HTTPSLinkTransport(cloud["backendUrl"], cloud["deviceId"], cloud["token"])
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    phone = PhoneSetup()
    wifi = NetworkManagerWiFi(bus, device_id=setup["deviceId"])
    try:
        await wifi.keep_phone_cable_network_unused()
    except SetupError:
        note("the iPhone's cable network could not be kept unused; a phone hotspot may carry the charger's traffic")
    # Factory images boot with Wi-Fi disabled; enabling the radio and kicking off a background scan
    # at startup avoids a 5-8 s wait when the buyer opens Step 2 (Wi-Fi). Best effort only.
    await wifi.warm_up()
    cable = CableWatch()
    initial_beacon = cable.note(phone_attached(phone.usb_root))
    def cable_fresh():
        cable.note(phone_attached(phone.usb_root))
        return cable.fresh_plug()
    warm_tasks = set()
    def schedule_wifi_warm_up():
        if warm_tasks:
            return
        task = asyncio.create_task(wifi.warm_up())
        warm_tasks.add(task)
        task.add_done_callback(warm_tasks.discard)
    dispatcher = SetupDispatcher(wifi, phone, cable_fresh=cable_fresh,
                                 on_wifi_connected=_nudge_after_wifi, on_phone_bound=schedule_wifi_warm_up)
    controls = ControlsService(setup["deviceId"], decode64(setup["setupKey"], 32), phone,
                               Path('/var/lib/supercharger-setup'))
    control_server = RootControlsServer(controls)
    async def completed(hold_id, phone, cable_confirmed=False):
        payload = {"deviceId": setup["deviceId"], "holdId": hold_id, **({"phoneId": phone} if phone else {})}
        if phone and cable_confirmed:
            try:
                await asyncio.to_thread(transport.post, "/v1/device-link/setup-complete", {**payload, "cableConfirmed": True})
                return
            except CloudLinkHTTPError as error:
                if error.status not in {400, 422}:
                    raise
        await asyncio.to_thread(transport.post, "/v1/device-link/setup-complete", payload)
    dispatch = first_grant(dispatcher) if choice == 'pending' else dispatcher
    notify = after_first_grant(completed) if choice == 'pending' else completed
    service = SetupService(setup["deviceId"], decode64(setup["setupKey"], 32), dispatch, completed=notify,
                           bluetooth_name=bluetooth_name(os.environ.get("IOS_AGENT_BLUETOOTH_NAME"), setup["deviceId"]),
                           phone_id=lambda: dispatcher.phone_id, cable_confirmed=lambda: dispatcher.cable_confirmed,
                           enrollment_public_key=enrollment_key)
    # The classic radio is switched off here, as the charger starts and before any phone is linked:
    # switching it off power-cycles the adapter, and the keyboard daemon, which does the same when it
    # finds the radio on, first starts in the middle of a setup step with the app's link up.
    from device.hardware.ios_agent.bluez import BlueZ
    radio = BlueZ()
    radio.bus = bus
    server = BlueZSetupServer(bus, service, beacon=initial_beacon,
                              pairing=phone.pairing_state, before_start=radio.le_only)
    loop = asyncio.get_running_loop()
    def notify_pairing_state(state):
        try:
            loop.call_soon_threadsafe(server.application.pairing_state.notify, bytes([state]))
        except RuntimeError:
            pass
    phone.on_pairing_change = notify_pairing_state
    stop, health = asyncio.Event(), SetupHealth(setup["deviceId"])
    heartbeat = follower = watcher = beacon = None
    lost_bluetoothd = False
    async def watch_bluetoothd(registered_with):
        # The GATT service and advertisement live in bluetoothd's memory; see bluetoothd.py.
        nonlocal lost_bluetoothd
        await bluetoothd.watch(bus, registered_with)
        lost_bluetoothd = True
        stop.set()
    async def refresh_health():
        while not stop.is_set():
            health.publish()
            try:
                await asyncio.wait_for(stop.wait(), 5)
            except TimeoutError:
                pass
    async def follow_phone():
        # Point the hardware at a phone set up here earlier as soon as it is plugged in.
        while not stop.is_set():
            try:
                await asyncio.to_thread(phone.activate, setup_activity)
            except Exception:
                pass  # Setup or an update holds the charger, or the switch failed; the next pass retries.
            try:
                await asyncio.wait_for(stop.wait(), 3)
            except TimeoutError:
                pass
    async def watch_cable():
        # The app picks the charger this iPhone was just plugged into from what this advertises.
        said = None
        while not stop.is_set():
            try:
                # A phone set up here lets the app rule this charger out when it cannot tell chargers apart
                # by time (three chargers nearby, each with a phone plugged in minutes earlier).
                try:
                    own = phone.finished_here(attached_serial(phone.usb_root))
                except Exception:
                    own = False  # An unreadable record says nothing; the beacon still says what is on the cable.
                server.show_beacon(cable.note(phone_attached(phone.usb_root), own))
                # One line each time the cable changes: what the app was told when it picked, or did not
                # pick, this charger (two chargers nearby, and the list took most of a minute).
                saying = "no iPhone" if not cable.present else "an iPhone, plugged in just now" if cable.since is not None else "an iPhone, since before this was watching"
                saying += ", set up here" if own else ""
                if saying != said:
                    said = saying
                    note("cable advertises:", saying)
            except Exception:
                pass  # The beacon is a convenience; setup carries on without it.
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except TimeoutError:
                pass
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    try:
        await control_server.start()
        await server.start()
        health.publish()  # Registration and advertising both succeeded before factory readiness is visible.
        heartbeat = asyncio.create_task(refresh_health())
        follower = asyncio.create_task(follow_phone())
        beacon = asyncio.create_task(watch_cable())
        watcher = asyncio.create_task(watch_bluetoothd(await bluetoothd.owner(bus)))
        await stop.wait()
    finally:
        stop.set()
        if watcher is not None:
            watcher.cancel()
        try:
            await controls.close()
            await control_server.close()
            if heartbeat is not None:
                await heartbeat
            if follower is not None:
                await follower
            if beacon is not None:
                await beacon
            await service.wait()
        finally:
            health.clear()
            await server.stop()
            bus.disconnect()
    if lost_bluetoothd:
        raise RuntimeError("bluetoothd was restarted")  # exit non-zero so systemd starts setup again


def failure_cause(error):
    """Name why setup stopped without repeating text that could carry a secret.

    The journal previously held one fixed sentence for every failure, so a
    charger that could not start setup looked the same whether its
    configuration was wrong or Bluetooth had restarted underneath it. The
    exception class and, for a D-Bus refusal, the error name BlueZ or
    NetworkManager gave are fixed identifiers, never configuration values.
    """
    cause = type(error).__name__
    if isinstance(error, DBusError) and re.fullmatch(r"[A-Za-z0-9_.]{1,120}", str(error.type or "")):
        cause += " " + str(error.type)
    return cause


def main():
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        raise SystemExit("Bluetooth setup is unavailable; check the trusted charger installation.") from None
    except Exception as error:
        raise SystemExit("Bluetooth setup is unavailable ({}); check the trusted charger installation."
                         .format(failure_cause(error))) from None


if __name__ == "__main__":
    main()
