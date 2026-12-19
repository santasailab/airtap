"""Transport-independent HID logic: report sending, key sequences, emergency stop.

HidCore sends each report through whatever link it was given (`attach`): the
daemon gives it the phone's HID over GATT keyboard (le_hid), the tests a
socketpair. It knows nothing about D-Bus or Bluetooth.

Safety: every outgoing report goes through _send(), which refuses anything
except all-zero "release" reports while input is paused (emergency stop).
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import logging
import os
import re
import uuid

from . import paths
from .hid_descriptor import absolute_report, consumer_report, keyboard_report, mouse_report
from .keymap import char_to_key, parse_combo, unsupported_chars

log = logging.getLogger("ios-agent.hid")
# A saved unlock gesture may hold and move for up to 15 seconds. Leave room
# for the Bluetooth link and the final button-up without rearming the limit.
MAX_HOLD_SECONDS = 18.0


class Paused(Exception):
    """Input is paused by the emergency stop."""


class NotConnected(Exception):
    """No iPhone has the charger's Bluetooth keyboard."""


def refusal(error, code):
    """`error`, carrying the fixed word that says why input was not sent.

    The sentence goes to whoever asked. The word is what the log keeps (`hid_daemon.Daemon._not_sent`) and
    what the answer carries beside the sentence, so that the runtime can log it too: a fixed word can be
    written anywhere, where a sentence built from an exception cannot.
    """
    error.code = code
    return error


def refusal_code(error) -> str:
    """The word for an input that was not sent: the one given where it was refused, else the error's class."""
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code) else type(error).__name__


class HidCore:
    def __init__(self, estop_flag: str = paths.ESTOP_FLAG,
                 key_hold: float = 0.02, key_gap: float = 0.02, before_send=None,
                 max_hold_seconds: float = MAX_HOLD_SECONDS):
        self.estop_flag = estop_flag
        self.key_hold = key_hold
        self.key_gap = key_gap
        self.peer: str | None = None
        self.link_id: str | None = None
        self._sequence_link = ContextVar("sequence_link", default=None)
        self._link = None  # sends one report to `peer`; None while no phone has the keyboard
        self.buttons = 0
        self._expired_buttons = 0
        self._hold_watchdog = None
        self.max_hold_seconds = max_hold_seconds
        self.paused = os.path.exists(estop_flag)
        self.lock = asyncio.Lock()  # serialises input sequences
        self.before_send = before_send

    # ------------------------------------------------------------------ link
    @property
    def connected(self) -> bool:
        return self._link is not None

    def attach(self, addr: str, send) -> None:
        """`addr` has the keyboard. `send(report)` delivers one report, report ID first, and raises
        OSError once the link is gone."""
        self.detach("replaced by new connection")
        self.peer, self._link = addr, send
        # The same phone can reconnect with the same sender, even after a daemon restart.
        self.link_id = uuid.uuid4().hex
        log.info("HID connected to %s", addr)

    def detach(self, why: str = "") -> None:
        self._cancel_hold_watchdog()
        self._expired_buttons = 0
        if self.peer is not None:
            log.info("HID disconnected from %s %s", self.peer, why)
        self.peer = self._link = self.link_id = None
        self.buttons = 0

    # ------------------------------------------------------------ primitives
    def require_link(self, link_id: str | None) -> None:
        if link_id != self.link_id:
            if self.paused:
                raise refusal(Paused("input is paused (emergency stop); run `iosctl resume`"), "paused")
            raise refusal(NotConnected("Bluetooth link changed during input"), "link_changed")

    @asynccontextmanager
    async def _sequence(self):
        # A disconnect can happen while queued for the lock or between reports. Emergency
        # release runs outside this lock and must remain free to clear the current link.
        link_id = self.link_id
        async with self.lock:
            self.require_link(link_id)
            token = self._sequence_link.set(link_id)
            try:
                yield
            finally:
                self._sequence_link.reset(token)

    async def _send(self, report: bytes) -> None:
        if (bound := self._sequence_link.get()) is not None:
            self.require_link(bound)
        if self.paused and any(report[1:]):
            raise refusal(Paused("input is paused (emergency stop); run `iosctl resume`"), "paused")
        if not self.connected:
            raise refusal(NotConnected("no iPhone has the charger's Bluetooth keyboard"), "no_keyboard")
        if any(report[1:]) and self.before_send is not None:
            try:
                self.before_send()
            except Exception:
                await self.release_all()
                raise
        try:
            self._link(report)
        except OSError as e:
            self.detach(f"(send failed: {e})")
            raise refusal(NotConnected("Bluetooth link dropped"), "send_failed") from e

    async def release_all(self) -> None:
        """Send all-zero keyboard, mouse and consumer reports. Never refused."""
        self._cancel_hold_watchdog()
        self._expired_buttons = 0
        self.buttons = 0
        if not self.connected:
            return
        for rep in (keyboard_report(0), mouse_report(), consumer_report(0)):
            try:
                await self._send(rep)
            except (NotConnected, Paused):
                break

    async def estop(self, source: str = "human") -> None:
        """Pause all input immediately and release everything. Takes no locks.

        `source` is recorded in the flag file: a stop by a "human" stays latched
        until `resume()`; a stop by the "agent" may also be cleared by an
        automatic resume (`resume(auto=True)`). A human stop always wins.
        """
        self.paused = True
        try:
            os.makedirs(os.path.dirname(self.estop_flag), exist_ok=True)
            prior = self.estop_source()
            with open(self.estop_flag, "w") as f:
                f.write(("human" if prior == "human" else source) + "\n")
        except OSError as e:
            log.error("could not persist estop flag: %s", e)
        await self.release_all()
        # A handback can arrive while a request is queued. Keep those old reports
        # invalid even after resume, without tearing down the Bluetooth pairing.
        if self.connected:
            self.link_id = uuid.uuid4().hex
        log.warning("EMERGENCY STOP (%s): input paused, all keys/buttons released", source)

    def estop_source(self) -> str | None:
        """Who engaged the current stop: "human", "agent", or None if not stopped."""
        try:
            with open(self.estop_flag) as f:
                s = f.read().strip()
        except FileNotFoundError:
            return None
        return "agent" if s == "agent" else "human"  # old flag files count as human

    def resume(self, auto: bool = False) -> bool:
        """Clear the stop. An automatic resume only clears an agent-initiated stop."""
        if auto and self.estop_source() == "human":
            log.warning("automatic resume refused: the stop was engaged by a human")
            return False
        self.paused = False
        try:
            os.remove(self.estop_flag)
        except FileNotFoundError:
            pass
        log.warning("input resumed%s", " (automatic)" if auto else "")
        return True

    # -------------------------------------------------------------- keyboard
    async def key_press(self, mods: int, keys, hold: float | None = None) -> None:
        await self._send(keyboard_report(mods, keys))
        await asyncio.sleep(self.key_hold if hold is None else hold)
        await self._send(keyboard_report(0))
        await asyncio.sleep(self.key_gap)

    async def press_combo(self, combo: str) -> None:
        mods, keys = parse_combo(combo)
        async with self._sequence():
            if mods and not keys:
                await self.key_press(mods, [])
            else:
                # Modifiers first, then the keys, then release: iOS drops
                # chords whose modifier and key arrive in the same report.
                await self._send(keyboard_report(mods))
                await asyncio.sleep(self.key_hold)
                await self._send(keyboard_report(mods, keys))
                await asyncio.sleep(self.key_hold)
                await self._send(keyboard_report(mods))
                await asyncio.sleep(self.key_hold)
                await self._send(keyboard_report(0))
                await asyncio.sleep(self.key_gap)

    async def type_text(self, text: str) -> int:
        bad = unsupported_chars(text)
        if bad:
            raise ValueError("cannot type these characters on a US keyboard: " + repr("".join(bad)))
        n = 0
        async with self._sequence():
            for ch in text:
                mods, usage = char_to_key(ch)
                await self.key_press(mods, [usage])
                n += 1
        return n

    async def consumer(self, usage: int, hold: float = 0.05) -> None:
        async with self._sequence():
            await self._send(consumer_report(usage))
            await asyncio.sleep(hold)
            await self._send(consumer_report(0))

    # ----------------------------------------------------------------- mouse
    async def mouse_move(self, dx: int, dy: int, interval: float = 0.008) -> None:
        """Relative move, split into <=127 steps. Honours any held button (drag)."""
        async with self._sequence():
            dx, dy = int(dx), int(dy)
            while dx or dy:
                sx = max(-127, min(127, dx))
                sy = max(-127, min(127, dy))
                await self._send(mouse_report(self.buttons, sx, sy))
                dx -= sx
                dy -= sy
                await asyncio.sleep(interval)

    async def mouse_stream(self, dx: int, dy: int, n: int, interval: float = 0.008) -> None:
        """Send `n` identical reports of (dx, dy) on a fixed schedule.

        iOS applies pointer acceleration based on speed, so calibration and
        precise positioning use constant small steps at a constant rate.
        """
        dx, dy, n = max(-127, min(127, int(dx))), max(-127, min(127, int(dy))), int(n)
        loop = asyncio.get_running_loop()
        async with self._sequence():
            nxt = loop.time()
            for _ in range(n):
                await self._send(mouse_report(self.buttons, dx, dy))
                nxt += interval
                await asyncio.sleep(max(0.0, nxt - loop.time()))

    async def mouse_absolute(self, x: int, y: int, buttons: int = 0, settle: float = 0.03, *, wake: bool = True) -> None:
        """Put the pointer at an absolute position (absolute descriptor only). A zero relative report first
        wakes the pointer, as iPhoneMirror found needed after a reconnect or a scroll. When `wake=False`
        (e.g. a subsequent tap in a tap run while the cursor is already active), send the absolute report
        directly without the extra wake pause. Clicks stay on the relative mouse: on iOS 18 a button in the
        absolute report moved the pointer but did not press."""
        async with self._sequence():
            if wake:
                await self._send(mouse_report(self.buttons))
                await asyncio.sleep(settle)
            await self._send(absolute_report(buttons, x, y))

    def _cancel_hold_watchdog(self) -> None:
        task, self._hold_watchdog = self._hold_watchdog, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _release_expired_hold(self) -> None:
        await asyncio.sleep(self.max_hold_seconds)
        self._hold_watchdog = None
        if self.buttons:
            self._expired_buttons |= self.buttons
            self.buttons = 0
            log.warning("Mouse hold timed out; releasing buttons")
            try:
                await self._send(mouse_report())
            except NotConnected:
                pass

    async def _set_button(self, mask: int, down: bool) -> None:
        if self._expired_buttons & mask:
            # One refusal per timed-out hold, press or release: a hold whose owner never came
            # back to release it must not refuse every later tap.
            self._expired_buttons &= ~mask
            raise ValueError("Mouse hold timed out; observe before trying again")
        previous = self.buttons
        self.buttons = (previous | mask) if down else (previous & ~mask)
        try:
            await self._send(mouse_report(self.buttons))
        except BaseException:
            if previous:
                await self.release_all()
            else:
                self.buttons = 0
            raise
        if self.buttons and not previous:
            self._hold_watchdog = asyncio.create_task(self._release_expired_hold())
        elif not self.buttons:
            self._cancel_hold_watchdog()

    async def mouse_button(self, mask: int, down: bool) -> None:
        async with self._sequence():
            await self._set_button(mask, down)

    async def mouse_click(self, mask: int = 1, hold: float = 0.06) -> None:
        if not 0 <= hold < self.max_hold_seconds:
            raise ValueError("Mouse click hold is outside the supported range")
        async with self._sequence():
            await self._set_button(mask, True)
            try:
                await asyncio.sleep(hold)
            finally:
                await self._set_button(mask, False)
            await asyncio.sleep(0.03)

    async def scroll(self, dy: int = 0, dx: int = 0, interval: float = 0.01) -> None:
        """Wheel ticks. Positive dy scrolls the wheel up (content moves down)."""
        async with self._sequence():
            dy, dx = int(dy), int(dx)
            while dy or dx:
                sy = max(-127, min(127, dy))
                sx = max(-127, min(127, dx))
                await self._send(mouse_report(self.buttons, 0, 0, sy, sx))
                dy -= sy
                dx -= sx
                await asyncio.sleep(interval)

    async def scroll_stream(self, dy: int, dx: int, n: int, interval: float = 0.016) -> None:
        """`n` identical wheel reports on a fixed schedule (no fling/momentum)."""
        dy, dx, n = max(-127, min(127, int(dy))), max(-127, min(127, int(dx))), int(n)
        loop = asyncio.get_running_loop()
        async with self._sequence():
            nxt = loop.time()
            for _ in range(n):
                await self._send(mouse_report(self.buttons, 0, 0, dy, dx))
                nxt += interval
                await asyncio.sleep(max(0.0, nxt - loop.time()))

    # ---------------------------------------------------------------- status
    def status(self) -> dict:
        return {"connected": self.connected, "peer": self.peer,
                "paused": self.paused, "buttons_down": self.buttons}
