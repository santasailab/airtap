"""BlueZ plumbing: adapter setup, pairing agent, bond lookup, and the calls the LE keyboard needs.

The charger is a Bluetooth LE peripheral only. The phone always connects to it; the charger calls
nobody. Pairing is closed by default: the adapter is not pairable, and the pairing agent rejects
everything, until `iosctl pair` opens a short window.

A window pairs one phone: the one whose Bluetooth address setup read over the charger's USB cable.
An LE pairing arrives from a private address, so the agent cannot tell whose it is; BlueZ learns the
phone's own address as the pairing completes. Anything that has paired under another address is
removed at once (`_trust_new`).
"""
import asyncio
import logging
import os
import time

from dbus_fast import BusType, DBusError, Message, MessageType, PropertyAccess, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_property, method

from . import paths

log = logging.getLogger("ios-agent.bluez")

# How often an open window looks for what has paired in it. A pairing under another address than the
# phone's lives at most this long.
PAIRING_WATCH_SECONDS = 0.5
# How long one `btmgmt` command may take. The daemon's start waits on up to three of them, and setup
# waits ten seconds for the daemon's socket.
BTMGMT_SECONDS = 3


def adapter_settings(text):
    """The adapter's current settings from `btmgmt info` output, as a set of names; None if it has none."""
    for line in text.splitlines():
        name, _, value = line.strip().partition(":")
        if name.strip() == "current settings":
            return set(value.split())
    return None


BLUEZ = "org.bluez"
ADAPTER_PATH = f"/org/bluez/{paths.ADAPTER}"
AGENT_PATH = "/ios_agent/agent"
KEYBOARD_ADVERTISEMENT_PATH = "/ios_agent/keyboard_advertisement"
ALIAS = paths.bluetooth_name(os.environ.get("IOS_AGENT_BLUETOOTH_NAME"), paths.device_id())
if not 1 <= len(ALIAS) <= 64 or any(ord(char) < 32 or ord(char) == 127 for char in ALIAS):
    raise ValueError("Bluetooth name must be a short printable label")


class Agent(ServiceInterface):
    """Just-Works pairing agent that only says yes while a window is open.

    `refusal` gives the reason not to pair now, or None. The device is whatever address the pairing
    came from, which for Bluetooth LE is a private one: who it was is checked once it has paired.
    """

    def __init__(self, refusal):
        super().__init__("org.bluez.Agent1")
        self.refusal = refusal

    def _gate(self, what: str, device: str):
        reason = self.refusal()
        if reason:
            log.warning("rejected %s from %s (%s)", what, device, reason)
            raise DBusError("org.bluez.Error.Rejected", reason)
        log.info("accepted %s from %s", what, device)

    @method()
    def Release(self):
        pass

    @method()
    def RequestPinCode(self, device: "o") -> "s":
        self._gate("pin request", device)
        return "0000"

    @method()
    def DisplayPinCode(self, device: "o", pincode: "s"):
        self._gate("pin display", device)

    @method()
    def RequestPasskey(self, device: "o") -> "u":
        self._gate("passkey request", device)
        return 0

    @method()
    def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
        self._gate("passkey display", device)

    @method()
    def RequestConfirmation(self, device: "o", passkey: "u"):
        self._gate("confirmation", device)

    @method()
    def RequestAuthorization(self, device: "o"):
        self._gate("authorization", device)

    @method()
    def AuthorizeService(self, device: "o", uuid: "s"):
        # Services are only reachable by bonded devices anyway.
        pass

    @method()
    def Cancel(self):
        pass


class KeyboardAdvertisement(ServiceInterface):
    """What lists the charger under Other Devices in the iPhone's Settings › Bluetooth: the HID service and
    the keyboard appearance in an advertisement. With these an iPhone (iOS 27.2.1) listed a test charger
    and paired from Settings in under 3 s; setup's own advertisement has no room for them.

    On the air while a pairing window is open: Settings is the way round for a phone that does not show
    the app's pairing request. And while the phone on the cable is paired and not connected
    (hid_daemon, `_tend_link`): the charger calls nobody, so this is what brings the phone back after a
    link lost while idle. Being listed lets nobody pair: outside a window the adapter is not pairable and
    the agent says no (`pairing_refusal`). BlueZ takes turns between this advertisement and setup's.
    That iOS connects again by itself on seeing it has not been tried on a charger.
    """

    def __init__(self, released=None):
        super().__init__("org.bluez.LEAdvertisement1")
        self.released = released

    @dbus_property(access=PropertyAccess.READ)
    def Type(self) -> "s":
        return "peripheral"

    @dbus_property(access=PropertyAccess.READ)
    def ServiceUUIDs(self) -> "as":
        return ["1812"]

    @dbus_property(access=PropertyAccess.READ)
    def Appearance(self) -> "q":
        return 0x03C1  # keyboard

    @dbus_property(access=PropertyAccess.READ)
    def Discoverable(self) -> "b":
        return True

    @method()
    def Release(self):
        if self.released:  # BlueZ took it off the air itself: whoever wants it asks again
            self.released()


class LocalKeyboardAdvertisement(KeyboardAdvertisement):
    """Without the app's setup beacon, Settings needs the name shown on the local page."""

    @dbus_property(access=PropertyAccess.READ)
    def LocalName(self) -> "s":
        return ALIAS


class BlueZ:
    def __init__(self, may_pair=None, connection_changed=None):
        self.bus: MessageBus | None = None
        self._connection_changed = connection_changed  # called when any device connects or leaves
        self.pairing_until = 0.0
        self._pairing_task: asyncio.Task | None = None
        self._known: set | None = None  # paired before the open window; what pairs in it is new
        self._only: str | None = None  # the one address the open window may pair; None trusts whatever pairs
        self._may_pair = may_pair  # the daemon's own condition: the phone is on the charger's cable
        self._reconnecting = False  # the daemon's word: the phone is on the cable, paired and not connected
        self._listed = False  # the keyboard advertisement is registered with BlueZ

    def pairing_open(self) -> bool:
        return time.monotonic() < self.pairing_until

    def pairing_refusal(self) -> str | None:
        """Why the agent must not pair now, or None while it may."""
        if not self.pairing_open():
            return "pairing window closed"
        if self._may_pair is not None and not self._may_pair():
            return "the phone is not on the charger's cable"
        return None

    # ------------------------------------------------------------- startup
    async def start(self) -> None:
        self.bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        self.bus.export(AGENT_PATH, Agent(self.pairing_refusal))
        from airtap.charger import mode
        # Leave the app's advertisement unchanged. Keep the 31-byte legacy packet within budget
        # even with flags (3), appearance (4), HID service (4) and the name field header (2).
        advertisement = KeyboardAdvertisement
        if mode() == "local" and len(ALIAS.encode("utf-8")) <= 18:
            advertisement = LocalKeyboardAdvertisement
        self.bus.export(KEYBOARD_ADVERTISEMENT_PATH, advertisement(released=self._unlisted))
        await self._setup_adapter()
        await self._register_agent()
        # Registration can leave the adapter pairable; lock it down last and verify.
        await self._close_adapter_pairing()
        a = "org.bluez.Adapter1"
        if await self._get(ADAPTER_PATH, a, "Pairable") or await self._get(ADAPTER_PATH, a, "Discoverable"):
            raise RuntimeError("adapter is still pairable/discoverable after lock-down")
        await self._watch_connections()

    async def _watch_connections(self) -> None:
        """Have bluetoothd's word, as it happens, on every device that connects or leaves.

        The keyboard's reports go to every phone that has subscribed, so the daemon has to hear of a
        second phone the moment it connects, not at its next look. A daemon that cannot must not run.
        """
        # A device that is removed (a pairing forgotten) goes without its `Connected` ever changing.
        for match in ("interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',arg0='org.bluez.Device1'",
                      "interface='org.freedesktop.DBus.ObjectManager',member='InterfacesRemoved'"):
            reply = await self.bus.call(Message(
                destination="org.freedesktop.DBus", path="/org/freedesktop/DBus", interface="org.freedesktop.DBus",
                member="AddMatch", signature="s", body=[f"type='signal',sender='{BLUEZ}',{match}"]))
            if reply.message_type != MessageType.METHOD_RETURN:
                raise RuntimeError("could not watch Bluetooth connections")
        self.bus.add_message_handler(self._on_message)

    def _on_message(self, message) -> None:
        if message.message_type != MessageType.SIGNAL or len(message.body) < 2 or not self._connection_changed:
            return
        if (message.member == "PropertiesChanged" and message.body[0] == "org.bluez.Device1"
                and "Connected" in message.body[1]):
            self._connection_changed()
        elif message.member == "InterfacesRemoved" and "org.bluez.Device1" in message.body[1]:
            self._connection_changed()

    async def _iface(self, path: str, name: str):
        intro = await self.bus.introspect(BLUEZ, path)
        return self.bus.get_proxy_object(BLUEZ, path, intro).get_interface(name)

    async def _set(self, path: str, iface: str, prop: str, sig: str, value) -> None:
        props = await self._iface(path, "org.freedesktop.DBus.Properties")
        await props.call_set(iface, prop, Variant(sig, value))

    async def _get(self, path: str, iface: str, prop: str):
        props = await self._iface(path, "org.freedesktop.DBus.Properties")
        return (await props.call_get(iface, prop)).value

    async def _setup_adapter(self) -> None:
        a = "org.bluez.Adapter1"
        await self.le_only()
        await self._set(ADAPTER_PATH, a, "Powered", "b", True)
        await self._set(ADAPTER_PATH, a, "Alias", "s", ALIAS)
        await self._set(ADAPTER_PATH, a, "PairableTimeout", "u", 0)
        # Nothing here makes the adapter discoverable any more: this undoes what an older release, which
        # did for the length of a pairing window, may have left saved.
        await self._set(ADAPTER_PATH, a, "Discoverable", "b", False)
        await self._set(ADAPTER_PATH, a, "Pairable", "b", False)

    async def _btmgmt(self, *words) -> str:
        # stdin is a pipe held open until btmgmt is done, never /dev/null. btmgmt runs nothing when it
        # cannot poll its stdin (bt_shell_attach in BlueZ's shell.c), and /dev/null cannot be polled:
        # with /dev/null it never answered under the service ("could not read the adapter's
        # settings" on every start). The pipe has not yet run on a charger.
        proc = await asyncio.create_subprocess_exec(
            "btmgmt", "--index", paths.ADAPTER.removeprefix("hci"), *words, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            return (await asyncio.wait_for(proc.stdout.read(), BTMGMT_SECONDS)).decode(errors="replace")
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    async def le_only(self) -> None:
        """Switch the controller's classic radio (BR/EDR) off: the charger is a Bluetooth LE peripheral and no more.

        Done here and not with `ControllerMode = le` in /etc/bluetooth/main.conf, which an over-the-air
        update cannot rewrite. The kernel lets BR/EDR be switched off only while the adapter is powered
        off, so this powers it off and on again, which drops every Bluetooth link there is. It is done
        only while BR/EDR is on: once for each bluetoothd, which turns it back on when it starts. What
        the setup service has registered stays: bluetoothd keeps GATT applications and advertisements
        whatever the power, and Linux puts the advertisements back on the air at power on
        (hci_powered_update_sync, read in 6.12; BlueZ's mgmt-api.txt says both that a power down
        invalidates them and that they are programmed once powered). Not yet seen on a charger.

        Best effort. Without it the daemon runs on an adapter that still has its classic radio, which
        was not what was measured in testing: the warning says so.
        """
        try:
            settings = adapter_settings(await self._btmgmt("info"))
            if settings is None:
                raise RuntimeError("btmgmt printed no settings")
            if "br/edr" not in settings:
                return
            try:
                await self._set(ADAPTER_PATH, "org.bluez.Adapter1", "Powered", "b", False)
                await self._btmgmt("bredr", "off")
            finally:
                await self._set(ADAPTER_PATH, "org.bluez.Adapter1", "Powered", "b", True)
            settings = adapter_settings(await self._btmgmt("info"))
            if settings is None or "br/edr" in settings:
                raise RuntimeError("btmgmt did not switch it off")
            log.info("classic Bluetooth (BR/EDR) switched off; the adapter is LE only")
        except Exception as e:  # noqa: BLE001 - best effort
            log.warning("could not make the adapter LE only (%s: %s); classic Bluetooth may still be on",
                        type(e).__name__, e)

    async def _register_agent(self) -> None:
        am = await self._iface("/org/bluez", "org.bluez.AgentManager1")
        await am.call_register_agent(AGENT_PATH, "NoInputNoOutput")
        await am.call_request_default_agent(AGENT_PATH)

    async def register_application(self, path: str) -> None:
        await (await self._iface(ADAPTER_PATH, "org.bluez.GattManager1")).call_register_application(path, {})

    async def unregister_application(self, path: str) -> None:
        await (await self._iface(ADAPTER_PATH, "org.bluez.GattManager1")).call_unregister_application(path)

    # ------------------------------------------------------------- devices
    async def devices(self) -> dict:
        """address -> {path, paired, trusted, connected, alias}"""
        om = await self._iface("/", "org.freedesktop.DBus.ObjectManager")
        objs = await om.call_get_managed_objects()
        out = {}
        for path, ifaces in objs.items():
            d = ifaces.get("org.bluez.Device1")
            if d:
                out[d["Address"].value] = {
                    "path": path,
                    "paired": d.get("Paired", Variant("b", False)).value,
                    "trusted": d.get("Trusted", Variant("b", False)).value,
                    "connected": d.get("Connected", Variant("b", False)).value,
                    "alias": d.get("Alias", Variant("s", "")).value,
                }
        return out

    async def bonded(self) -> dict:
        return {a: d for a, d in (await self.devices()).items() if d["paired"]}

    async def disconnect(self, path: str) -> None:
        await (await self._iface(path, "org.bluez.Device1")).call_disconnect()

    async def drop(self, address: str, path: str) -> None:
        """End the link to a paired phone at once.

        `Device1.Disconnect` waits out BlueZ's own two-second disconnect timer: asked at 16:16:15.94, it
        went on the air at 16:16:18.41 (radio capture), and the person was waiting on it. The
        management command goes out immediately. A paired iPhone is listed under its identity address,
        which is public (type 1). Anything but a plain success falls back to the slow way.
        """
        try:
            said = await self._btmgmt("disconnect", "-t", "1", address.upper())
            if "disconnected" in said.lower() and "fail" not in said.lower():
                return
            log.info("btmgmt did not end the link to %s (%s); asking BlueZ", address, " ".join(said.split())[:120])
        except Exception as e:  # noqa: BLE001 - the slow way is still there
            log.info("btmgmt could not end the link to %s (%s: %s); asking BlueZ", address, type(e).__name__, e)
        await self.disconnect(path)

    async def forget(self, addr: str) -> bool:
        addr = addr.upper()
        dev = (await self.devices()).get(addr)
        if not dev:
            return False
        adapter = await self._iface(ADAPTER_PATH, "org.bluez.Adapter1")
        await adapter.call_remove_device(dev["path"])
        # Pairing again in this window is then a new pairing, to be trusted. Only once BlueZ no longer lists
        # it: forgotten any sooner, the watcher takes the pairing being removed for one just made.
        if self._known is not None and addr not in await self.bonded():
            self._known.discard(addr)
        return True

    # -------------------------------------------------------------- pairing
    async def open_pairing(self, seconds: float = 180.0, only: str | None = None) -> None:
        """Open the window. `only` is the one address it may pair: the phone on the charger's cable."""
        await self.close_pairing()
        # Root setup may have restarted and installed its rejecting default
        # agent. Only this explicit, bounded HID window reclaims pairing.
        am = await self._iface("/org/bluez", "org.bluez.AgentManager1")
        await am.call_request_default_agent(AGENT_PATH)
        self.pairing_until = time.monotonic() + seconds
        self._only = only.upper() if only else None
        a = "org.bluez.Adapter1"
        await self._set(ADAPTER_PATH, a, "Pairable", "b", True)
        await self.list_in_settings()
        log.warning("PAIRING WINDOW OPEN for %ds", seconds)
        before = self._known = set(await self.bonded())
        self._pairing_task = asyncio.get_running_loop().create_task(self._watch_pairing(before))

    async def _watch_pairing(self, before: set) -> None:
        """Watch what pairs until the window's time is up or the daemon closes it.

        A pairing does not close the window: a pairing is not yet a keyboard. The daemon closes the
        window when the phone has taken the keyboard (hid_daemon, `_watch_window`).
        """
        self._known = before
        try:
            while self.pairing_open():
                try:
                    await self._trust_new()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("pairing watcher could not look at what has paired")
                await asyncio.sleep(PAIRING_WATCH_SECONDS)
        finally:
            self.pairing_until = 0.0
            await self._close_adapter_pairing()

    async def _trust_new(self) -> set:
        """Trust the window's phone if it has paired since the window opened, and remove anyone else.

        Returns the addresses newly trusted.
        """
        now = await self.bonded()
        # A pairing dropped during the window (the phone had forgotten the charger)
        # leaves the known set, so that phone pairing again counts as new and is trusted.
        self._known &= set(now)
        new = set(now) - self._known
        trusted = set()
        for addr in new:
            if self._only and addr != self._only:
                # Not the phone on the cable. An LE pairing is answered before its sender's own address is
                # known, so this is where a stranger's is refused: it is gone before it is ever trusted.
                log.error("refusing the pairing with %s (%s): it is not the phone on this charger's cable; removing it",
                          addr, now[addr]["alias"])
                try:
                    await self.forget(addr)
                except Exception:
                    log.exception("could not remove the pairing with %s", addr)
                continue
            log.warning("paired with %s (%s); trusting", addr, now[addr]["alias"])
            await self._set(now[addr]["path"], "org.bluez.Device1", "Trusted", "b", True)
            trusted.add(addr)
        self._known |= trusted
        return trusted

    def _unlisted(self) -> None:
        self._listed = False

    async def list_in_settings(self, reconnecting: bool | None = None) -> None:
        """Have the keyboard advertisement on the air while a window is open or the daemon wants the phone
        back (`reconnecting`, as last told), and off otherwise.

        Asked every second by the daemon's link loop, so BlueZ is called only when the answer changes.
        Best effort: without it a phone still pairs from the app's request, and one that is back in range
        may not connect again by itself. A call BlueZ refused is made again at the next asking.
        """
        if reconnecting is not None:
            self._reconnecting = reconnecting
        listed = self.pairing_open() or self._reconnecting
        if listed == self._listed:
            return
        try:
            manager = await self._iface(ADAPTER_PATH, "org.bluez.LEAdvertisingManager1")
            if listed:
                await manager.call_register_advertisement(KEYBOARD_ADVERTISEMENT_PATH, {})
            else:
                await manager.call_unregister_advertisement(KEYBOARD_ADVERTISEMENT_PATH)
        except Exception as e:  # noqa: BLE001
            log.debug("keyboard advertisement %s: %s", "on" if listed else "off", e)
            if getattr(e, "type", "") not in ("org.bluez.Error.AlreadyExists", "org.bluez.Error.DoesNotExist"):
                return
        self._listed = listed
        # A test phone once stayed away 10 minutes on the cable, and nothing said whether this was on.
        log.info("keyboard advertisement %s", "on" if listed else "off")

    async def _close_adapter_pairing(self) -> None:
        a = "org.bluez.Adapter1"
        await self.list_in_settings()
        try:
            await self._set(ADAPTER_PATH, a, "Pairable", "b", False)
            log.warning("pairing window closed")
        except Exception:
            log.exception("failed to close pairing window")

    async def close_pairing(self) -> None:
        was_open = self.pairing_open()
        self.pairing_until = 0.0
        t, self._pairing_task = self._pairing_task, None
        if t and not t.done():
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        # The window closes as soon as the phone has the keyboard, which can be before the watcher's
        # next look: look once more, so that a stranger who paired since is still removed.
        if was_open and self._known is not None:
            try:
                await self._trust_new()
            except Exception:
                log.exception("could not trust a phone that paired as the window closed")
        self._known = None
        self._only = None
        await self._close_adapter_pairing()
