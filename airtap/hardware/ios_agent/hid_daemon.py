"""ios-agent HID daemon: Bluetooth LE keyboard + pointer peripheral for the iPhone.

The keyboard is HID over GATT (le_hid). The phone always connects to the charger; the charger
calls nobody. Run as root: it sets up the Bluetooth adapter. Local clients talk to it over a Unix
socket. The AirTap runtime (airtap/charger) owns the action/session boundary above it.
"""
import asyncio
import contextvars
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import pwd
import re
import signal
import sys
import time

from . import bluetoothd, charging, paths
from .hid_core import HidCore, NotConnected, Paused, refusal, refusal_code
from .identity import SAME_PLUG_IN_SECONDS, HardwareUnavailable, USBPhoneGuard
from .keymap import WAKE_COMBO

log = logging.getLogger("ios-agent.hid")

# How long input waits for the phone to take a keyboard the charger has just registered: it reads the report
# map again, subscribes, and writes the keyboard LEDs. In testing that took 0.6-0.7 s; in the first real
# task it took 1.4 s at the start, and once more than 3 s, five seconds after the keyboard had been taken
# away from it. The tap was not delivered and the task was cut off as a lost connection. This bounds one
# handshake with the phone; it is not a limit on the work.
KEYBOARD_TAKE_SECONDS = 8
# A phone that has just paired in the window and has not taken the keyboard has its link dropped, this long
# after the pairing was first seen, so that it connects again. An iPhone reads a charger's services when it
# connects and not afterwards: the keyboard registered when the window opened is announced ("services
# changed") to a phone that connected a moment earlier, which confirms the notice and never looks, paired or
# not. Three more announcements over the paired link changed nothing (radio capture: paired at 16:09:56,
# announced at :58, :00 and :02, keyboard taken at 16:10:46). What made it look, every time, was a new
# connection: it read the services at once and took the keyboard 2.5 s later. Until now that connection
# came from the person restarting the app after forty seconds to a minute.
# Dropped once more, later, if the first new connection did not do it. The app connects again by itself
# (one second later in that capture). A local Settings pairing has no app to bring the link back. Give it
# the usual keyboard handshake time before forcing a new connection.
# The first run with the drop took 8.0 s from the person's tap on Pair to the keyboard: 0.3 s for BlueZ to
# report the pairing, 1.5 s waited here, 2.5 s for BlueZ to end the link (`bluez.drop` now does that at
# once), 1.0 s for the app to connect again, 2.6 s for the phone to read the services and take the keyboard.
RELOOK_SECONDS = 0.5
RELOOK_AGAIN_SECONDS = 12
# How often an open window looks for the phone's pairing and whether it has taken the keyboard.
PAIRING_LOOK_SECONDS = 0.5
# The phone keeps the charger's keyboard for as long as a task has it, and gets its own back when the task is
# over: the runtime says so (`release`) when the server closes the session, when the task stands aside for
# the person using the phone, and when the charger loses the server. The phone leaving ends it too.
# Earlier, the keyboard was taken back twenty seconds after the last input. A task that waited on
# purpose (two "wait" steps while a video played, 26 s between taps) lost it in the middle, the phone did not
# take it again in time, and the task stopped. A task may as well be watching a one-hour video, so no
# timeout fits here. How long a task may go without touching the phone is for the server to say, not for
# a timer on the keys.
# How long BlueZ gets to answer a Disconnect. It answers when its own 2 s disconnect timer has run, and never
# if the device is removed meanwhile (BlueZ 5.82); dbus-fast calls have no timeout.
DISCONNECT_SECONDS = 3
# And for the management command that ends a link at once, before the slow way is tried (`bluez.drop`).
BTMGMT_DROP_SECONDS = 5
# In a pairing window, a pairing BlueZ held before the window opened is given this long, with the phone
# connected, to take the keyboard, and is then removed as dead (`_watch_window`). Long beside the 0.7 s a
# working one needs: removing one that works leaves the phone to be told to forget the charger.
PAIRING_CHECK_SECONDS = 6


def validated_input_scope(value):
    """Only cloud task flags beneath the configured permission directory are read."""
    if value is None:
        return None  # Explicit local calibration/operator operations have no cloud grant.
    if not isinstance(value, dict) or set(value) != {"expiresAt", "cancelFile"}:
        raise refusal(HardwareUnavailable("Task input scope is invalid"), "scope_invalid")
    expiry, filename = value["expiresAt"], value["cancelFile"]
    if (not isinstance(expiry, (int, float)) or isinstance(expiry, bool) or not math.isfinite(expiry)
            or not time.time() < expiry <= time.time() + 120 or not isinstance(filename, str)):
        raise refusal(HardwareUnavailable("Task input scope expired or is invalid"), "scope_expired")
    root = Path(os.environ.get("AIRTAP_STATE_DIR", "/var/lib/airtap")) / "permissions" / "retired"
    path = Path(filename)
    if (not root.is_absolute() or not path.is_absolute() or path.is_symlink()
            or path.parent.resolve() != root.resolve() or not re.fullmatch(r"[0-9a-f]{64}\.stop", path.name)):
        raise refusal(HardwareUnavailable("Task cancellation scope is invalid"), "scope_invalid")
    return {"expiresAt": expiry, "cancelFile": str(path)}


def phone_address(value: str) -> str:
    address = value.upper()
    if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address):
        raise ValueError("IOS_AGENT_PHONE_ADDRESS must identify the expected Bluetooth phone")
    return address


class Daemon:
    def __init__(self, expected_address=None, guard=None, bluez=None, keyboard=None):
        self.expected_address = phone_address(expected_address or os.environ.get("IOS_AGENT_PHONE_ADDRESS", ""))
        self.guard = guard or USBPhoneGuard(
            os.environ.get("AIRTAP_PHONE_SERIAL", ""),
            os.environ.get("AIRTAP_STOP_FILE", "/var/lib/airtap-hardware/STOP"),
        )
        self._attachment = contextvars.ContextVar("hid_attachment", default=None)
        self._input_scope = contextvars.ContextVar("hid_input_scope", default=None)
        self.core = HidCore(before_send=self._before_send)
        self._changed = asyncio.Event()  # BlueZ said a device connected or left; the link loop looks at once
        if bluez is None:
            from .bluez import BlueZ
            bluez = BlueZ(may_pair=self._may_pair, connection_changed=self._changed.set)
        self.bz = bluez
        if keyboard is None:
            from .le_hid import Keyboard
            keyboard = Keyboard(bluez, changed=self._changed.set)
        self.keyboard = keyboard
        self.tasks: list[asyncio.Task] = []
        self._window: asyncio.Task | None = None
        self._leaving: dict[str, asyncio.Task] = {}  # device path -> the Disconnect asked of BlueZ for another paired device
        self._refused = False  # the phone, paired and connected, did not take the keyboard that input offered it
        self._absent = False  # at the last look the phone was paired and not connected
        self._cable_seen = float("-inf")  # time.monotonic() when the configured phone was last on the cable
        self._said = paths.SaidOnChange(log)  # why input is not being sent, written when the reason changes
        self.stop = asyncio.Event()
        self.lost_bluetoothd = False  # ended because its registrations are gone; main exits non-zero

    async def _watch_bluetoothd(self) -> None:
        bus = getattr(self.bz, "bus", None)
        if bus is None:
            return
        await bluetoothd.watch(bus, await bluetoothd.owner(bus))
        self.lost_bluetoothd = True
        self.stop.set()

    def _before_send(self):
        if self.core.peer != self.expected_address:
            raise refusal(HardwareUnavailable("Bluetooth input is not connected to the configured phone"), "wrong_peer")
        expected = self._attachment.get()
        if expected is None or self.guard.attachment_id() != expected:
            raise refusal(HardwareUnavailable("The USB phone attachment changed during input"), "attachment_changed")
        scope = self._input_scope.get()
        if scope and (time.time() >= scope["expiresAt"] or Path(scope["cancelFile"]).exists()):
            raise refusal(HardwareUnavailable("Task permission ended during input"), "permission_ended")
        if any(not leaving.done() for leaving in self._leaving.values()):
            # BlueZ keeps a device it was asked to disconnect for about 2 s more (DISCONNECT_SECONDS), and
            # notifies it of every report if it has subscribed. Nothing but releases is sent until it is gone.
            raise refusal(HardwareUnavailable("Another paired phone is connected to the charger's keyboard"),
                          "other_phone_connected")

    # ---------------------------------------------------------------- link
    def _up(self, devices: dict) -> bool:
        """Whether BlueZ holds a pairing with the configured phone and the phone is connected."""
        mine = devices.get(self.expected_address)
        return bool(mine and mine["paired"] and mine["connected"])

    def _only_the_phone(self, devices: dict) -> list:
        """Ask BlueZ to disconnect every other paired device, and return the requests still unanswered.

        BlueZ sends the keyboard's reports to every central that has subscribed, and only the phone on
        the cable may receive input: another phone set up on this charger earlier connects by itself
        whenever it is near. Nothing here waits for BlueZ's answer, which comes about 2 s later or never
        (DISCONNECT_SECONDS): earlier, every status request and the link loop waited on it, and a
        device removed in those 2 s stopped the loop for good.
        """
        for path, leaving in list(self._leaving.items()):
            if leaving.done():
                del self._leaving[path]
        for address, device in devices.items():
            if (address != self.expected_address and device["paired"] and device["connected"]
                    and device["path"] not in self._leaving):
                log.warning("disconnecting %s (%s): the keyboard is for the phone on the cable only",
                            address, device["alias"])
                self._leaving[device["path"]] = asyncio.get_running_loop().create_task(
                    self._disconnect(address, device["path"]))
        return list(self._leaving.values())

    async def _disconnect(self, address: str, path: str) -> None:
        try:
            await asyncio.wait_for(self.bz.disconnect(path), DISCONNECT_SECONDS)
        except Exception as error:  # noqa: BLE001 - still connected at the next look, it is asked again
            log.debug("disconnecting %s: %s: %s", address, type(error).__name__, error)

    async def _drop(self, address: str, path: str) -> None:
        try:
            await asyncio.wait_for(self.bz.drop(address, path), DISCONNECT_SECONDS + BTMGMT_DROP_SECONDS)
        except Exception as error:  # noqa: BLE001 - asked once more later in the window
            log.debug("dropping the link to %s: %s: %s", address, type(error).__name__, error)

    async def _see_phone(self) -> dict:
        """Read from BlueZ who is connected and hold the keyboard to it. Returns BlueZ's devices by address.

        Linked (`core.connected`) means all of: the keyboard is registered, the configured phone is paired
        and connected, and it has taken the keyboard. Outside a pairing window a phone that has gone leaves
        no keyboard registered behind it: it gets one again with the next input, as measured in testing.
        """
        devices = await self.bz.devices()
        if self.keyboard.registered or self.keyboard.registering:
            self._only_the_phone(devices)
        mine = devices.get(self.expected_address) or {}
        up = self._up(devices)
        alone = not any(device["paired"] and device["connected"]
                        for address, device in devices.items() if address != self.expected_address)
        self.keyboard.owner(mine["path"] if up else None, alone)  # with no phone, whoever had it has lost it
        self._absent = bool(mine.get("paired")) and not mine.get("connected")
        if not mine.get("paired"):
            self._refused = False  # what an earlier pairing did not take says nothing of the next
        if not up and self.keyboard.registered and not self._in_window():
            await self._withdraw_keyboard("the phone disconnected")
        has_it = up and self.keyboard.registered and self.keyboard.taken.is_set()
        if has_it:
            self._refused = False
        if has_it and not self.core.connected:
            self.core.attach(self.expected_address, self.keyboard.send)
        elif not has_it and self.core.connected:
            self.core.detach("(the phone no longer has the keyboard)")
        return devices

    async def _offer_keyboard(self, reason: str) -> None:
        leaving = self._only_the_phone(await self.bz.devices())
        if leaving:
            # Gone before the keyboard is on offer: an input or a window with another paired phone connected
            # waits BlueZ's 2 s here. Each request ends by itself after DISCONNECT_SECONDS.
            await asyncio.wait(leaving)
        await self.keyboard.register(reason)

    async def _withdraw_keyboard(self, reason: str) -> None:
        """Take the keyboard away from the phone: everything released first, then the application unregistered."""
        await self.core.release_all()
        self.core.detach(f"({reason})")
        await self.keyboard.unregister(reason)

    async def _taken(self, seconds: float) -> dict:
        """Wait up to `seconds` for the phone to take the registered keyboard, then look. Returns the devices."""
        try:
            await asyncio.wait_for(self.keyboard.taken.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        return await self._see_phone()

    # ------------------------------------------------------- pairing window
    def _in_window(self) -> bool:
        """A pairing window is open, or its watcher has still to take back the keyboard it registered."""
        return self.bz.pairing_open() or bool(self._window and not self._window.done())

    async def _watch_window(self, old: bool) -> None:
        """While a pairing window is open: wait for the configured phone to pair and take the keyboard.

        The phone does both. The keyboard is registered for the whole window, so iOS attaches it as soon
        as the pairing is made: under 3 s from the pairing request in testing (an iPhone on iOS 27.2.1).
        A pairing alone ends nothing; only the keyboard taken by the phone BlueZ lists under the
        configured address closes the window as paired. A window that ends any other way leaves no
        keyboard registered.

        `old` is that BlueZ already held a pairing for the phone when the window opened. One that works
        takes the keyboard at once and there is nothing to pair. One whose phone is connected and still
        has not taken it after PAIRING_CHECK_SECONDS is dead, as after Forget This Device on the phone,
        and is removed, once, so that the phone can pair afresh: BlueZ turns away a new pairing from a
        phone it still holds one for (`JustWorksRepairing` in its main.conf, "never" unless set), which
        is how a one-tap pairing once failed. Being connected proves nothing by itself: the
        app's own link to the setup service shows the phone as connected, keys or no keys. A phone that
        is not connected keeps its pairing: its Bluetooth may only be off. A pairing made in this window
        is never removed here.
        """
        from airtap.charger import mode
        first_relook = KEYBOARD_TAKE_SECONDS if mode() == "local" else RELOOK_SECONDS
        addr, up_since = self.expected_address, None
        paired_since, relooks = None, 0  # a pairing made in this window that has not taken the keyboard yet
        try:
            while self.bz.pairing_open():
                devices = {}
                try:
                    devices = await self._see_phone()
                except Exception:
                    log.exception("pairing window: could not read who is connected")
                if self.core.connected:
                    log.warning("pairing window: %s has paired and taken the keyboard. Closing the window", addr)
                    await self.bz.close_pairing()
                    return
                old = old and bool(devices.get(addr, {}).get("paired"))
                mine = devices.get(addr, {})
                if old or not mine.get("paired"):
                    paired_since = None
                elif mine.get("connected"):
                    paired_since = paired_since or time.monotonic()
                    due = (first_relook, RELOOK_AGAIN_SECONDS)[relooks] if relooks < 2 else None
                    if due is not None and time.monotonic() - paired_since >= due and mine["path"] not in self._leaving:
                        relooks += 1
                        log.warning("pairing window: %s has paired and not taken the keyboard; dropping its link so "
                                    "that it connects again and reads the charger's services (%d of 2)", addr, relooks)
                        self._leaving[mine["path"]] = asyncio.get_running_loop().create_task(
                            self._drop(addr, mine["path"]))
                if not self._up(devices):
                    up_since = None
                elif old:
                    up_since = up_since or time.monotonic()
                    if time.monotonic() - up_since >= PAIRING_CHECK_SECONDS and self._may_pair():
                        old = False
                        await self._remove_dead_pairing()
                await asyncio.sleep(PAIRING_LOOK_SECONDS)
        finally:
            if not self.core.connected:
                await self._withdraw_keyboard("pairing window closed")

    async def _remove_dead_pairing(self) -> None:
        addr = self.expected_address
        try:
            await self.bz.forget(addr)
            listed = addr in await self.bz.bonded()
        except Exception:
            log.exception("pairing window: could not remove the old pairing with %s", addr)
            return
        if listed:
            log.error("pairing window: %s did not take the keyboard with its old pairing, and BlueZ still lists "
                      "the pairing after removing it", addr)
        else:
            log.warning("pairing window: %s was connected for %ds and did not take the keyboard with its old pairing; "
                        "removed the pairing from BlueZ so that the phone can pair again", addr, PAIRING_CHECK_SECONDS)

    async def _stop_window(self) -> None:
        task, self._window = self._window, None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _link(self) -> None:
        """Before input: the phone must have the charger's keyboard. Register it if it is not, and wait
        for the phone to take it."""
        leaving = [task for task in self._leaving.values() if not task.done()]
        if leaving:
            await asyncio.wait(leaving)  # another paired phone is on its way out: wait for it, sooner than fail
        if self.core.connected and not self._changed.is_set():
            return
        # It may have taken a keyboard already on offer. Or BlueZ has said something changed (a device
        # connected, left or was removed, a report lost its subscriber) and the link loop has not looked yet.
        devices = await self._see_phone()
        if not self.core.connected:
            if not self._up(devices):
                if devices.get(self.expected_address, {}).get("paired"):
                    raise refusal(NotConnected("the phone is paired with the charger but not connected to it over Bluetooth"),
                                  "not_connected")
                raise refusal(NotConnected("the phone is not paired with the charger"), "not_paired")
            await self._offer_keyboard("input")
            devices = await self._taken(KEYBOARD_TAKE_SECONDS)
        if not self.core.connected:
            if not self._up(devices):
                raise refusal(NotConnected("the phone dropped its Bluetooth connection to the charger"), "link_dropped")
            if not self._in_window():
                # Status says so (`keys_refused`) until the phone takes a keyboard or its pairing goes: the
                # app is then told to pair again. Standby would have the runtime send input that cannot
                # arrive, as after Forget This Device on the iPhone with the app's own link still up.
                self._refused = True
                # Offered again from nothing by the next input: the one way of taking it measured in testing.
                await self._withdraw_keyboard("the phone did not take it")
            raise refusal(NotConnected("the phone is connected over Bluetooth but did not take the charger's keyboard"),
                          "keyboard_not_taken")

    async def _link_loop(self) -> None:
        # Look once at the start: a phone that is paired and not connected then (the charger or bluetoothd
        # has just started) is called back without waiting for something to change (`_tend_link`).
        self._changed.set()
        while True:
            try:
                await asyncio.wait_for(self._changed.wait(), 1)
            except asyncio.TimeoutError:
                pass
            try:
                if self._changed.is_set():
                    self._changed.clear()
                    await self._see_phone()
                await self._tend_link()
            except Exception:
                log.exception("link loop error")

    async def _tend_link(self) -> None:
        """Call an absent phone back. Nothing else does: the charger calls nobody, and a link lost while
        idle (a charger or bluetoothd restart, `le_only`'s power cycle, the phone out of range and back)
        otherwise stayed lost until the app was opened. The keyboard advertisement is what iOS connects
        to, so it is on the air while the phone is on the cable, paired and not connected.
        """
        # Each second: `_may_pair` allows for a phone that was on the cable a moment ago.
        await self.bz.list_in_settings(self._phone_on_cable() and self._absent)

    def _phone_on_cable(self) -> bool:
        try:
            self.guard.physical_attachment_id()
        except HardwareUnavailable:
            return False
        self._cable_seen = time.monotonic()
        return True

    def _may_pair(self) -> bool:
        """Whether the pairing agent may say yes: only while the configured phone is on the charger's cable.

        A pairing window is opened for the phone that is plugged in, and setup closes it when the phone
        leaves; this holds the same line for a window opened any other way. A phone gone for a moment
        while the charger selects its video configuration (SAME_PLUG_IN_SECONDS) is still plugged in.
        """
        return self._phone_on_cable() or time.monotonic() - self._cable_seen <= SAME_PLUG_IN_SECONDS

    # ------------------------------------------------------ control socket
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                try:
                    resp = await self.dispatch(json.loads(line))
                except (Paused, NotConnected, HardwareUnavailable, ValueError, KeyError) as e:
                    resp = {"ok": False, "error": (e.args[0] if e.args and isinstance(e.args[0], str) else str(e)) or type(e).__name__}
                    if isinstance(e, (Paused, NotConnected, HardwareUnavailable)):
                        resp["code"] = refusal_code(e)  # the fixed word, for the runtime's own log (hid_client.HidError)
                except Exception as e:  # noqa: BLE001 - report, don't crash the daemon
                    log.exception("command failed")
                    resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                writer.write((json.dumps(resp) + "\n").encode())
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def dispatch(self, req: dict) -> dict:
        # A socket client alone cannot turn on diagnostics or supply arbitrary log text.
        tag, cmd = req.get("gesture_trace"), req.get("cmd")
        if not (isinstance(tag, str) and os.environ.get("IOS_AGENT_GESTURE_TRACE") == "1"
                and cmd in ("mouse_abs", "mouse_click", "mouse_button", "mouse_stream", "mouse_move")
                and re.fullmatch(r"(tap|drag|scroll)-[a-f0-9]{16}", tag)):
            return await self._guarded_dispatch(req)
        token = self.core.gesture_tag.set(tag)
        try:
            response = await self._guarded_dispatch(req)
            if cmd == "mouse_abs":
                self.core.trace_phase("absolute_sent")
            elif cmd in ("mouse_stream", "mouse_move"):
                self.core.trace_phase("motion_finished")
            return response
        except BaseException:
            self.core.trace_phase("request_failed")
            raise
        finally:
            self.core.gesture_tag.reset(token)

    async def _guarded_dispatch(self, req: dict) -> dict:
        input_commands = {"type", "key", "consumer", "mouse_move", "mouse_stream",
                          "scroll_stream", "mouse_button", "mouse_click", "scroll", "mouse_abs"}
        if req.get("cmd") not in input_commands:
            return await self._dispatch(req)
        try:
            attachment = self.guard.attachment_id()
            if req.get("expected_attachment") != attachment:
                raise refusal(HardwareUnavailable("The input request does not belong to this phone attachment"),
                              "attachment_mismatch")
            scope = validated_input_scope(req.get("input_scope"))
        except HardwareUnavailable as error:
            self._not_sent(req["cmd"], "admitted", error)
            await self.core.release_all()
            raise
        token = self._attachment.set(attachment)
        scope_token = self._input_scope.set(scope)
        # Only this fixed, nonprinting key gets transport evidence. Never log
        # request arguments: ordinary key/type requests can contain secrets.
        wake = req.get("cmd") == "key" and req.get("combo") == WAKE_COMBO
        started, phase = time.monotonic(), "admitted"
        def evidence(value):
            if wake:
                log.info("Phone wake transport phase=%s elapsed_ms=%d", value,
                         max(0, round((time.monotonic() - started) * 1000)))
        try:
            if self.core.paused:
                raise refusal(Paused("input is paused (emergency stop); run `iosctl resume`"), "paused")
            evidence(phase)
            await self._link()
            self._before_send()
            phase = "linked"; evidence(phase)
            result = await self._dispatch(req)
            # Socket send completion is not an acknowledgment from iOS.
            phase = "reports_sent"; evidence(phase)
            self._said.over(logging.INFO, "input is being sent again; it was not, for: %s")
            return result
        except Exception as error:
            evidence("failed_" + phase)
            self._not_sent(req["cmd"], phase, error)
            raise
        finally:
            self._attachment.reset(token)
            self._input_scope.reset(scope_token)

    def _not_sent(self, cmd: str, phase: str, error: Exception) -> None:
        """Say in the log why an input did not go out, once for as long as the reason is the same.

        Earlier, the reason went back to the caller and nowhere else, and the runtime passed on
        "Bluetooth input is not ready": the log of a task that could not tap showed the keyboard coming and
        going and never why input was refused. Only the fixed word for the reason and the kind of input are
        written. Never the request: a key or type request can hold a secret.

        `phase` is how far the input had come. One that fails after `linked` failed while its reports were
        going out, and part of it may have reached the phone.
        """
        code = refusal_code(error)
        if phase == "linked":
            self._said.say("sending_" + code, logging.WARNING,
                           "input failed while it was being sent: %s (%s); part of it may have reached the phone", code, cmd)
        else:
            self._said.say(code, logging.WARNING, "input not sent: %s (%s)", code, cmd)

    async def _dispatch(self, req: dict) -> dict:
        c, cmd = self.core, req.get("cmd")
        if cmd == "status":
            devices = await self._see_phone()
            # Standby: paired and connected, with no keyboard from the charger; the next input registers it.
            # Not in a pairing window, where only the keyboard taken counts as paired. A phone that is paired
            # and not connected is neither connected nor standby. Nor is one that did not take the keyboard
            # the last input offered it (`_link`): that one is "keys_refused".
            refused = self._refused and self._up(devices)
            standby = not c.connected and self._up(devices) and not self.bz.pairing_open() and not refused
            return {"ok": True, **c.status(), "standby": standby, "expected_peer": self.expected_address,
                    "pairing_open": self.bz.pairing_open(), "keys_refused": refused,
                    "bonded": [{"address": a, "name": d["alias"], "trusted": d["trusted"], "connected": d["connected"]}
                               for a, d in devices.items() if d["paired"]]}
        if cmd == "estop":
            await c.estop(source="agent" if req.get("source") == "agent" else "human")
            return {"ok": True, "paused": True}
        if cmd == "resume":
            ok = c.resume(auto=bool(req.get("auto")))
            return {"ok": True, "paused": c.paused, "resumed": ok}
        if cmd == "pair":
            await self._stop_window()
            seconds = float(req.get("seconds", 180))
            devices = await self._see_phone()
            if c.connected:
                await self.bz.close_pairing()
                return {"ok": True, "seconds": seconds, "paired": True}
            # Only the phone whose address setup read over the cable may pair in this window.
            await self.bz.open_pairing(seconds, only=self.expected_address)
            # On offer before the phone pairs, so that iOS attaches the keyboard as soon as it has.
            await self._offer_keyboard("pairing window")
            old = bool(devices.get(self.expected_address, {}).get("paired"))
            self._window = asyncio.get_running_loop().create_task(self._watch_window(old))
            return {"ok": True, "seconds": seconds}
        if cmd == "cancel_pair":
            await self._stop_window()
            await self.bz.close_pairing()
            return {"ok": True}
        if cmd == "forget":
            return {"ok": await self.bz.forget(req["address"])}
        if cmd == "disconnect":
            await self._withdraw_keyboard("requested")
            return {"ok": True}
        if cmd == "release":
            # The task that had the keyboard is over (see the note on the keyboard above `DISCONNECT_SECONDS`). A sequence being sent finishes
            # first, and a pairing window keeps the keyboard it is waiting on.
            if self.keyboard.registered and not self._in_window():
                async with c.lock:
                    await self._withdraw_keyboard("the task ended")
            return {"ok": True}
        if cmd == "release_all":
            await c.release_all()
            return {"ok": True}

        # Everything below produces input and is refused while paused.
        if c.paused:
            raise refusal(Paused("input is paused (emergency stop); run `iosctl resume`"), "paused")
        if cmd == "type":
            return {"ok": True, "typed": await c.type_text(req["text"])}
        if cmd == "key":
            await c.press_combo(req["combo"])
            return {"ok": True}
        if cmd == "consumer":
            await c.consumer(int(req["usage"]))
            return {"ok": True}
        if cmd == "mouse_move":
            await c.mouse_move(req.get("dx", 0), req.get("dy", 0), req.get("interval", 0.008))
            return {"ok": True}
        if cmd == "mouse_stream":
            await c.mouse_stream(req.get("dx", 0), req.get("dy", 0), req["n"], req.get("interval", 0.008))
            return {"ok": True}
        if cmd == "scroll_stream":
            await c.scroll_stream(req.get("dy", 0), req.get("dx", 0), req["n"], req.get("interval", 0.016))
            return {"ok": True}
        if cmd == "mouse_button":
            await c.mouse_button(int(req.get("mask", 1)), bool(req["down"]))
            return {"ok": True}
        if cmd == "mouse_click":
            await c.mouse_click(int(req.get("mask", 1)), float(req.get("hold", 0.06)))
            return {"ok": True}
        if cmd == "mouse_abs":
            await c.mouse_absolute(int(req["x"]), int(req["y"]), wake=bool(req.get("wake", True)))
            return {"ok": True}
        if cmd == "scroll":
            await c.scroll(req.get("dy", 0), req.get("dx", 0))
            return {"ok": True}
        raise ValueError(f"unknown command {cmd!r}")

    async def _serve_control(self) -> None:
        os.makedirs(paths.RUN_DIR, exist_ok=True)
        try:
            os.remove(paths.HID_SOCKET)
        except FileNotFoundError:
            pass
        server = await asyncio.start_unix_server(self._client, path=paths.HID_SOCKET)
        # The folder belongs to the runtime account: act on the socket itself, never on a link put in its place.
        os.chmod(paths.HID_SOCKET, 0o660, follow_symlinks=False)
        owner = os.environ.get("IOS_AGENT_USER")
        if owner:
            pw = pwd.getpwnam(owner)
            os.chown(paths.HID_SOCKET, pw.pw_uid, pw.pw_gid, follow_symlinks=False)
            os.chown(paths.RUN_DIR, pw.pw_uid, pw.pw_gid)
        self._server = server

    # ----------------------------------------------------------------- run
    async def run(self) -> None:
        os.makedirs(paths.RUN_DIR, exist_ok=True)
        lock_path = os.path.join(paths.RUN_DIR, "hid-owner.lock")
        with paths.open_private(lock_path) as owner_lock:
            try:
                fcntl.flock(owner_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise HardwareUnavailable("Another hardware daemon owns this HID socket") from None
            await self._run()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stop.set)
        await self.bz.start()
        await self.keyboard.start()
        await self._serve_control()
        self.tasks = [
            loop.create_task(self._link_loop()),
            loop.create_task(self._watch_bluetoothd()),
            loop.create_task(charging.keep_charging(self.stop)),
        ]
        log.info("ready (paused=%s)", self.core.paused)
        await self.stop.wait()
        log.info("shutting down")
        try:
            await self._stop_window()
            await self._withdraw_keyboard("shutdown")
            await self.bz.close_pairing()
        except Exception:  # a bluetoothd that is gone has no keyboard to take back and no window to close
            if not self.lost_bluetoothd:
                raise
        for t in self.tasks:
            t.cancel()
        self._server.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if os.geteuid() != 0:
        sys.exit("ios-agent-hid must run as root (it sets up the Bluetooth adapter)")
    paths.keep_log(logging.getLogger(), "hid.log")  # survives a power cut; the link reads it (paths._KeptLog)
    daemon = Daemon()
    asyncio.run(daemon.run())
    if daemon.lost_bluetoothd:
        sys.exit(1)  # Restart=on-failure starts it again, to register with the new bluetoothd


if __name__ == "__main__":
    main()
