"""Tell the server when the enrolled iPhone gets a call or a notification from an app the person asked about.

Read over the phone's existing BlueZ link (Apple's notification service, ANCS). Of every new notification this
reads the app identifier and the date, to know whose it is. The title and message are read only for an app on the
list the server sent, and are held in memory until that alert is delivered. Notification contents are never logged.
"""

import asyncio
from collections import OrderedDict
from datetime import datetime, timezone
import logging
import re
import struct
import threading
import time
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

from .cloud_link import CloudLinkError, CloudLinkHTTPError

LOG = logging.getLogger(__name__)

ANCS = "7905f431-b5ce-4e99-a40f-4b1e122d00d0"
SOURCE = "9fbf120d-6301-42d9-8c58-25e699a21dbd"
CONTROL = "69d1d8f3-45e1-49a8-9821-9bbdfdaad9d9"
DATA = "22eac6e9-24d6-4bb5-be44-b36ace7c7bfb"
CHAR = "org.bluez.GattCharacteristic1"
PROPERTIES = "org.freedesktop.DBus.Properties"
DEVICE = "org.bluez.Device1"
DBUS = "org.freedesktop.DBus"
MANAGER = "org.freedesktop.DBus.ObjectManager"
ADDED = 0
PRE_EXISTING = 1 << 2
INCOMING_CALL = 1
RESUBSCRIBE_SECONDS = 60
# On subscribing the phone replays what is already on it: 56 notifications in 0.2 s in testing.
# ponytail: five seconds allows a phone holding far more. Only inside it does "is this new?" depend on clocks.
REPLAY_SECONDS = 5
TITLE_BYTES = 64
MESSAGE_BYTES = 180
TEXT_RESPONSE_SECONDS = 4
TEXT_RETRY_DELAY_SECONDS = 0.4
CONFIG_SECONDS = 5
# The server is asked for the list when something changed (`NotificationWatcher.run`), not on a short timer. These
# are the safety net: once a minute while watching, every five with nothing to watch, sooner after a failed ask.
REFRESH_SECONDS = 60
IDLE_REFRESH_SECONDS = 300
RETRY_SECONDS = 15
CONFIG_MAX_AGE_SECONDS = 300
MAX_AGE_SECONDS = 120
MAX_PENDING = 128


def source_event(value):
    if len(value) != 8:
        return None
    event, flags, category, _, uid = struct.unpack("<BBBBI", value)
    if event != ADDED or flags & PRE_EXISTING:
        return None
    return uid, category


def read_attributes(value, uid, wanted):
    """One Get Notification Attributes answer, which may still be arriving in fragments: {attribute: bytes}."""
    if len(value) < 5 or value[0] != 0 or struct.unpack_from("<I", value, 1)[0] != uid:
        return None
    found, offset = {}, 5
    while len(found) < len(wanted):
        if offset + 3 > len(value):
            return None
        attribute, size = struct.unpack_from("<BH", value, offset)
        offset += 3
        if attribute not in wanted or attribute in found or size > 255:
            raise ValueError("Invalid iPhone notification metadata")
        if offset + size > len(value):
            return None
        found[attribute] = bytes(value[offset:offset + size])
        offset += size
    return found


def notification_attributes(value, uid):
    """The app identifier (0) and date (5) of one notification, or None while fragments are missing."""
    found = read_attributes(value, uid, (0, 5))
    return found and (found[0].decode("ascii").rstrip("\0").lower(), found[5].decode("ascii").rstrip("\0"))


def tidy(raw):
    """A title or message as one line of text."""
    return " ".join(raw.decode("utf-8", "replace").replace("\0", " ").split())


def characteristic_paths(objects, address):
    peers = [path for path, interfaces in objects.items()
             if (device := interfaces.get(DEVICE, {})).get("Address", Variant("s", "")).value.upper() == address
             and device.get("Paired", Variant("b", False)).value
             and device.get("Connected", Variant("b", False)).value]
    if len(peers) != 1:
        return None
    peer = peers[0]
    services = [path for path, interfaces in objects.items()
                if (service := interfaces.get("org.bluez.GattService1", {})).get("UUID", Variant("s", "")).value == ANCS
                and service.get("Device", Variant("o", "/")).value == peer]
    if len(services) != 1:
        return None
    service = services[0]
    paths = {interfaces[CHAR]["UUID"].value: path for path, interfaces in objects.items()
             if path.startswith(service + "/") and CHAR in interfaces}
    if not {SOURCE, CONTROL, DATA} <= paths.keys():
        return None
    return peer, service, paths


class BluezError(Exception):
    pass


async def bluez_call(bus, path, interface, member, signature="", body=(), dest="org.bluez"):
    request = Message(destination=dest, path=path, interface=interface, member=member,
                      signature=signature, body=list(body))
    reply = await asyncio.wait_for(bus.call(request), 5)
    if reply.message_type != MessageType.METHOD_RETURN:
        raise BluezError(reply.error_name)
    return reply.body


class RecentNotifications:
    """Track recent UID and event times without retaining payload or notification text."""

    def __init__(self):
        self.events = OrderedDict()

    def add(self, source, uid, date, zone, since, now, live=False):
        # On subscribing the phone replays what is already on it, and some of those lack the pre-existing flag
        # (seen in testing). Inside that replay window a notification is new only when its own time says
        # so, which takes the phone's time zone and a charger clock that agrees with the phone's. After the window
        # (`live`) an added notification is new because it arrived: a stale zone or a wrong clock cannot drop it.
        if not live:
            try:
                local = datetime.strptime(date, "%Y%m%dT%H%M%S")
                candidates = {local.replace(tzinfo=zone, fold=fold).timestamp() for fold in (0, 1)}
            except ValueError:
                return False
            if not any(int(since) <= at <= now + 5 for at in candidates):
                return False
        while self.events and (len(self.events) >= 2048 or next(iter(self.events.values())) < now - MAX_AGE_SECONDS):
            self.events.popitem(last=False)
        key = source, date, uid
        if key in self.events:
            return False
        self.events[key] = now
        return True


class NotificationWatcher:
    def __init__(self, transport, address, attachment):
        self.transport = transport
        self.address = address.upper()
        self.attachment = attachment
        self.state = "connecting"
        self.config = None
        self.attachment_id = None
        self.recent = RecentNotifications()
        self.deliveries = set()
        self.reported = None  # the state the server was last told
        self._refresh = threading.Event()

    def refresh(self):
        """Ask the server for the list again now. Safe from any thread: the link calls it when the server says
        something it holds for this charger changed, so nothing here has to ask on a short timer."""
        self._refresh.set()

    def current(self):
        try:
            return self.attachment()
        except (OSError, RuntimeError):
            return None

    async def deliver(self, source, item, config, attachment):
        received_at = time.time()
        body = {"deviceId": self.transport.device_id, "attachmentId": attachment,
                "revision": config["revision"], "id": str(uuid4()), "source": source, "count": 1,
                "items": [item] if item is not None else [],
                "receivedAt": datetime.fromtimestamp(received_at, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
        while self.config == config and self.current() == attachment and time.time() - received_at < MAX_AGE_SECONDS:
            try:
                answer = await asyncio.to_thread(self.transport.post, "/v1/device-link/notification-batches", body)
                if isinstance(answer, dict) and answer.get("accepted") is False:
                    self.refresh()  # the server turned it down: its list is no longer the one held here
                return
            except CloudLinkHTTPError as error:
                if error.status < 500 and error.status != 429:
                    return
            except CloudLinkError:
                pass
            await asyncio.sleep(2)

    async def listen(self, stop, attachment):
        bus = None
        subscribed = []
        paths = {}
        try:
            self.state = "connecting"
            bus = await asyncio.wait_for(MessageBus(bus_type=BusType.SYSTEM).connect(), 5)
            objects, = await bluez_call(bus, "/", MANAGER, "GetManagedObjects")
            found = characteristic_paths(objects, self.address)
            if not found:
                return
            peer, service, paths = found
            pending = asyncio.Queue(maxsize=MAX_PENDING)
            disconnected = asyncio.Event()
            seen = OrderedDict()
            response = None
            expected = None
            wanted = ()
            buffer = bytearray()
            started = time.monotonic()
            subscribed_at = time.monotonic()
            resubscribing = False

            def changed(message):
                if message.message_type != MessageType.SIGNAL or len(message.body) < 2:
                    return
                if message.interface == MANAGER and message.member == "InterfacesRemoved":
                    if message.body[0] in (peer, service, *paths.values()):
                        disconnected.set()
                    return
                if message.interface != PROPERTIES or message.member != "PropertiesChanged":
                    return
                interface, values = message.body[:2]
                if message.path == peer and interface == DEVICE and "Connected" in values and not values["Connected"].value:
                    disconnected.set()
                if interface != CHAR:
                    return
                if (message.path in (paths[SOURCE], paths[DATA]) and "Notifying" in values and not values["Notifying"].value
                        and not resubscribing):
                    disconnected.set()
                if "Value" not in values:
                    return
                value = bytes(values["Value"].value)
                if message.path == paths[SOURCE]:
                    self.state = "receiving"
                    event = source_event(value)
                    if event and not pending.full() and event[0] not in seen:
                        seen[event[0]] = None
                        if len(seen) > 2048:
                            seen.popitem(last=False)
                        pending.put_nowait((*event, time.monotonic()))
                elif message.path == paths[DATA] and response is not None and not response.done():
                    if len(buffer) + len(value) > 521:
                        response.set_exception(ValueError("iPhone notification metadata is too large"))
                        return
                    buffer.extend(value)
                    try:
                        found = read_attributes(buffer, expected, wanted)
                        if found is not None:
                            response.set_result(found)
                    except ValueError as error:
                        response.set_exception(error)

            async def ask(uid, request, attributes, *, response_seconds=2):
                """Get Notification Attributes for one notification: {attribute: bytes}, or None with no whole answer."""
                nonlocal response, expected, wanted
                expected, wanted = uid, attributes
                buffer.clear()
                response = asyncio.get_running_loop().create_future()
                try:
                    await bluez_call(bus, paths[CONTROL], CHAR, "WriteValue", "aya{sv}",
                                     [struct.pack("<BI", 0, uid) + request, {"type": Variant("s", "request")}])
                    return await asyncio.wait_for(response, response_seconds)
                except (asyncio.TimeoutError, ValueError):
                    return None
                finally:
                    if not response.done():
                        response.cancel()
                    response = None

            bus.add_message_handler(changed)
            for match in (
                f"interface='{PROPERTIES}',member='PropertiesChanged',path_namespace='{peer}'",
                f"interface='{MANAGER}',member='InterfacesRemoved'",
            ):
                await bluez_call(bus, "/org/freedesktop/DBus", DBUS, "AddMatch", "s",
                                 [f"type='signal',sender='org.bluez',{match}"], dest=DBUS)
            self.state = "waiting_for_notification"
            for uuid in (DATA, SOURCE):
                await bluez_call(bus, paths[uuid], CHAR, "StartNotify")
                subscribed.append(paths[uuid])
            subscribed_at = time.monotonic()
            subscribe_again = subscribed_at + RESUBSCRIBE_SECONDS
            while not stop.is_set() and not disconnected.is_set() and bus.connected and self.current() == attachment:
                config = self.config
                if not config or not config["active"]:
                    return
                try:
                    uid, category, arrived = await asyncio.wait_for(pending.get(), 0.25)
                except asyncio.TimeoutError:
                    if self.state == "waiting_for_notification" and time.monotonic() >= subscribe_again:
                        # Nothing has arrived since subscribing. Until the person allows sharing, iOS accepts the
                        # subscription and stays silent, with no error and `Notifying` still true (seen in testing).
                        # Once they allow it, new notifications do arrive on the subscription already open, but
                        # nothing says so until one does. A new subscription replays what is on the phone, which
                        # moves the state to "receiving" within a minute, so the settings page can say it worked.
                        # Events from before it count as old, as at the first subscribe. Ending and remaking it on
                        # one connection was run on a test phone.
                        # ponytail: once a minute. Not yet seen with the first-time Allow prompt on the screen.
                        resubscribing = True
                        try:
                            for uuid in (SOURCE, DATA):
                                await bluez_call(bus, paths[uuid], CHAR, "StopNotify")
                            started = time.monotonic()
                            for uuid in (DATA, SOURCE):
                                await bluez_call(bus, paths[uuid], CHAR, "StartNotify")
                        finally:
                            resubscribing = False
                        subscribed_at = time.monotonic()
                        subscribe_again = subscribed_at + RESUBSCRIBE_SECONDS
                    continue
                if not config["apps"] and not (config["callApps"] and category == INCOMING_CALL):
                    continue
                # The app identifier and the date: this much is read of every new notification, to know whose it is.
                found = await ask(uid, struct.pack("<BB", 0, 5), (0, 5))
                try:
                    app, date = found[0].decode("ascii").rstrip("\0").lower(), found[5].decode("ascii").rstrip("\0")
                except (TypeError, ValueError):
                    continue
                if self.config != config or self.current() != attachment:
                    continue
                source = "call" if category == INCOMING_CALL and app in config["callApps"] else app
                if source != "call" and source not in config["apps"]:
                    continue
                # A charger powered up with the phone keeps last night's time until NTP sets it, often mid-replay
                # (in testing: 18 hours behind, set 18 s after boot, and the morning's news went out as alerts).
                # So when listening began is kept on the monotonic clock and read as the wall clock says now.
                now = time.time()
                if self.recent.add(source, uid, date, config["zone"], now - (time.monotonic() - started), now,
                                   live=arrived - subscribed_at > REPLAY_SECONDS):
                    # Request text only for notifications the person asked to hear about.
                    request = struct.pack("<BHBH", 1, TITLE_BYTES, 3, MESSAGE_BYTES)
                    text = await ask(uid, request, (1, 3), response_seconds=2 if source == "call" else TEXT_RESPONSE_SECONDS)
                    item = {"title": tidy(text[1]), "message": tidy(text[3])} if text is not None else None
                    if source != "call" and item is not None and not item["message"]:
                        # A complete but empty reply can arrive before the body is available. Retry the
                        # same alert once, after its first response has finished.
                        await asyncio.sleep(TEXT_RETRY_DELAY_SECONDS)
                        if self.config != config or self.current() != attachment or stop.is_set() or disconnected.is_set():
                            continue
                        text = await ask(uid, request, (1, 3), response_seconds=TEXT_RESPONSE_SECONDS)
                        if text is not None:
                            item = {"title": tidy(text[1]) or item["title"], "message": tidy(text[3])}
                    if source != "call" and (item is None or not item["message"]):
                        LOG.info("Phone notification body unavailable (%s)", "incomplete response" if text is None else "empty body")
                    if self.config == config and self.current() == attachment and len(self.deliveries) < MAX_PENDING:
                        task = asyncio.create_task(self.deliver(source, item, config, attachment))
                        self.deliveries.add(task)
                        task.add_done_callback(self.deliveries.discard)
        except BluezError as error:
            cause = str(error).lower()
            self.state = "waiting_for_permission" if any(word in cause for word in ("authorized", "permitted", "security")) else "connecting"
        except (OSError, asyncio.TimeoutError):
            self.state = "connecting"
        finally:
            if bus is not None:
                for path in reversed(subscribed):
                    try:
                        await bluez_call(bus, path, CHAR, "StopNotify")
                    except (OSError, asyncio.TimeoutError, BluezError):
                        pass
                bus.disconnect()

    def clear(self):
        self.config = None
        for task in self.deliveries:
            task.cancel()

    async def run(self, stop):
        listener = None
        next_check = 0
        next_connection = 0
        confirmed = 0
        settle = 0
        try:
            while not stop.is_set():
                attachment = self.current()
                if attachment != self.attachment_id:
                    self.clear()
                    self.recent = RecentNotifications()
                    self.state = "connecting"
                    self.reported = None
                    self.attachment_id = attachment
                    next_check = 0
                    next_connection = 0
                now = time.monotonic()
                # The server is asked when something changed: the phone was docked, the server said its side changed
                # (`refresh`, from the link the charger already keeps open), or the feed's state moved. Earlier
                # this asked every five seconds, on top of the link's own report every five.
                changed = self._refresh.is_set() or (self.config is not None and self.state != self.reported and now >= settle)
                if attachment and (changed or now >= next_check):
                    self._refresh.clear()
                    state = self.state
                    body = {"deviceId": self.transport.device_id, "attachmentId": attachment, "state": state}
                    if self.config:
                        body["revision"] = self.config["revision"]
                    delay = REFRESH_SECONDS
                    try:
                        new = await asyncio.to_thread(self.transport.post, "/v1/device-link/notification-watchers", body)
                        apps = new.get("apps")
                        call_apps = new.get("callApps")
                        if not isinstance(new.get("active"), bool) or not isinstance(apps, list) or not isinstance(call_apps, list):
                            raise ValueError("Notification watcher configuration is invalid")
                        if not all(isinstance(app, str) for app in apps + call_apps) or not re.fullmatch("[0-9a-f]{64}", new.get("revision", "")):
                            raise ValueError("Notification watcher configuration is invalid")
                        if not new["active"]:
                            delay = IDLE_REFRESH_SECONDS
                        new["zone"] = ZoneInfo(new.pop("timeZone"))
                        self.reported, confirmed = state, time.monotonic()
                        if new != self.config or self.current() != attachment:
                            self.clear()
                            if self.current() == attachment:
                                self.config = new
                    except CloudLinkHTTPError as error:
                        # Refused, or a server without this route: stop, and look again in a while. A server that is
                        # busy or restarting keeps the list held here until it answers.
                        if error.status in (401, 403, 404):
                            self.clear()
                            delay = IDLE_REFRESH_SECONDS
                        else:
                            delay = RETRY_SECONDS
                    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
                        self.clear()
                    except CloudLinkError:
                        delay = RETRY_SECONDS
                    next_check = time.monotonic() + delay
                    settle = time.monotonic() + 5
                # A list the server has not confirmed for five minutes is no longer acted on.
                if self.config and self.config["active"] and time.monotonic() - confirmed > CONFIG_MAX_AGE_SECONDS:
                    self.clear()
                if listener and (listener.done() or not self.config or not self.config["active"]):
                    if not listener.done():
                        listener.cancel()
                    await asyncio.gather(listener, return_exceptions=True)
                    listener = None
                    next_connection = time.monotonic() + CONFIG_SECONDS
                if listener is None and self.config and self.config["active"] and time.monotonic() >= next_connection:
                    listener = asyncio.create_task(self.listen(stop, attachment))
                await asyncio.sleep(0.5)
        finally:
            self.clear()
            if listener:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
