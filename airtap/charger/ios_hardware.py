"""Connect the Pi drivers (airtap/hardware/ios_agent) to the AirTap runtime.

The model never receives access to the raw Bluetooth daemon. The HTTP runtime
owns serialization, observation checks, and durable receipts for these adapters.
"""

import asyncio
import logging
import math
import os
import re
import time
from dataclasses import replace

from airtap.hardware.ios_agent.identity import HardwareUnavailable, StaleCapture, USBPhoneGuard
from airtap.hardware.ios_agent.keymap import WAKE_COMBO, normalize_typing_punctuation
from airtap.hardware.ios_agent.mirror_daemon import USB_CAPTURE_SILENT
from airtap.hardware.ios_agent.paths import SaidOnChange

from .adapters import SCROLL_FINGER, Frame, InputNotSent, UnlockEntryChanged, scroll_path
from .phone_status import bluetooth_reason
from .screen_comparison import (TapRunReference, distinctive_patch, entered_field_changed, same_button_label,
                                same_patch, same_screen, same_target, screen_check_applies, screen_patch)
from .unlock_profiles import unlock_screen_matches, valid_entry_evidence, valid_unlock_gesture
from .unlock_timing import (UNLOCK_FRAME_WAIT_SECONDS, UNLOCK_OPEN_CHECK_SECONDS, UNLOCK_OPEN_WAIT_SECONDS,
                            UNLOCK_STILL_SECONDS, retry_watch_seconds)

NOTIFICATION_CENTER_KEY = 'NOTIFICATION_CENTER'
NOTIFICATION_CENTER_SWIPE_END = .65
UNLOCK_WAKE_COMBO = WAKE_COMBO
UNLOCK_SWIPE_END = 0.35  # the swipe runs up the middle from the bottom edge to this fraction of the height
UNLOCK_SETTLE_SECONDS = .2
# ponytail: calibration knobs from one recording of one iPhone: after the swipe the Lock Screen stays 1.1 s,
# the Face ID try then shows the wallpaper unchanged for 2.4 s, and "Enter Passcode" appears at 3.7 s and
# stays lit past 10 s. So watch the whole OPEN_WAIT window and send the last screen, which must have held
# still for STILL. A phone whose Face ID try runs longer needs a bigger OPEN_WAIT.
# ponytail: iOS ignored the first key after the Bluetooth keyboard reconnected from idle, twice (no picture
# in 2 s, the second press woke it). Press again when no picture comes this soon. A second Shift on a phone
# that did wake is harmless.
UNLOCK_KEY_RETRY_SECONDS = 1.2
# ponytail: a real phone that had gone dark on its passcode screen woke to the Lock Screen
# and ignored the next swipe, three runs out of three. So the opening waits for the woken screen to stop brightening
# (at most WAKE_SETTLE), and when the bottom of the screen (the Lock Screen's flashlight and camera buttons) is
# unchanged OPEN_CHECK after the gesture, it swipes once more. Only the bottom: the line under the clock changes
# by itself ("92% Charged" became the date) and fooled a whole-screen comparison.
UNLOCK_WAKE_SETTLE_SECONDS = 1.0
UNLOCK_PHASE_SECONDS = 15.0
# Commit may need to wake a dimmed screen, wait out Face ID, retry one ignored swipe,
# and still type and submit the passcode (inside the 45 s command timeout and 90 s grant).
UNLOCK_COMMIT_PHASE_SECONDS = 25.0
UNLOCK_TYPE_MARGIN_SECONDS = {'auto': 2.0, 'return': 4.0, 'tap': 4.0}
UNLOCK_SUBMIT_GRACE_SECONDS = 10.0
UNLOCK_METHODS = {'swipe_up', 'home', 'already_ready'}
LOG = logging.getLogger(__name__)
# ponytail: measured once on Uber: parking the cursor right after a click cancelled the tap on a search result
# (the app acts a moment after the touch ends). One second fixed it there; other apps may need tuning.
PARK_AFTER_SECONDS = 1.0
# Absolute pointer (on unless IOS_AGENT_ABSOLUTE_POINTER=0; must match the HID daemon's descriptor).
# Measured on one iPhone: the pointer lands within a pixel of an absolute position in one report, and
# the relative mouse's button then clicks there. iOS does not follow absolute positions while a button is held,
# so a scroll aims its start absolutely and drags with relative movement.
ABSOLUTE_MAX = 32767
ABSOLUTE_SETTLE_SECONDS = 0.15
# While the cursor is already active (recent absolute tap on the same attachment), one absolute report with a
# brief settle moves it without needing the cold double-send cursor wake.
ABSOLUTE_ACTIVE_SETTLE_SECONDS = 0.04
POINTER_ACTIVE_SECONDS = 1.5
# Consumer Page (0x0C) Menu (0x0040): the iPhone's Home button, over the existing GATT Report ID 3. Cmd+H does nothing
# on App Library. In testing: from App Library one press went to the Home Screen page beside it; from an
# app opened from App Library one press went back to App Library and a second reached the Home Screen; from a Home
# Screen page one press went to page 1.
HOME_CONSUMER_USAGE = 0x0040
SPOTLIGHT_COMBO = "cmd+space"
ZOOM_PAN_CHANGED_FRACTION = 0.55


def warn_if_zoom_pan(before, after) -> bool:
    """Zero-capture-latency check on frames already in memory around an unpressed pointer move."""
    if before is None or after is None or before.image is None or after.image is None:
        return False
    changed = TapRunReference(before).changed_fraction(after)
    if changed is not None and changed >= ZOOM_PAN_CHANGED_FRACTION:
        LOG.warning("Unpressed pointer aim shifted %d%% of the screen; iOS Accessibility Zoom viewport panning may be active",
                    round(changed * 100))
        return True
    return False


def parks_pointer() -> bool:
    """Parking only keeps a fading cursor from looking like a screen change to the screen-changed check. With the
    check off (AIRTAP_SCREEN_GUARD=off, the default) it costs a second
    per input, and a click whose jump the phone dropped landed in the parking corner (rows at the bottom of
    Settings opened instead of the back button)."""
    return screen_check_applies("assist")


def bottom_changed(before, after, threshold=40):
    """Whether the bottom sixth of the screen changed: the Lock Screen's buttons and home indicator leave it once
    the Lock Screen opens. Compared on a coarse grid of gray levels so codec noise does not count."""
    import io
    import numpy as np
    from PIL import Image

    def band(frame):
        with Image.open(io.BytesIO(frame.image)) as image:
            gray = image.convert('L')
            width, height = gray.size
            return np.asarray(gray.crop((0, int(height * .84), width, height)).resize((40, 8)), dtype=np.int16)
    try:
        return int(np.abs(band(before) - band(after)).max()) > threshold
    except Exception:
        return True  # unreadable pictures: do not swipe again blind


class _NoUnlockFrame(HardwareUnavailable):
    """No new capture arrived within the local observation window."""


class _ApprovedEntry:
    """The model identifies the empty field; the Pi checks it is still there when the digits land."""

    def __init__(self, reference, evidence, submission):
        self.reference = reference
        self.region = self.button = None
        if evidence is None and submission != 'tap':
            if reference.image is None or not same_screen(reference, reference):
                raise HardwareUnavailable('The approved passcode screen cannot be read')
            return
        if not valid_entry_evidence(evidence, submission, reference.width, reference.height):
            raise HardwareUnavailable('Invalid passcode entry evidence')
        field = evidence['field']
        self.region = tuple(field[key] for key in ('left', 'top', 'right', 'bottom'))
        self.field = screen_patch(reference, self.region)
        if not distinctive_patch(self.field):
            raise HardwareUnavailable('The approved area has no visible passcode field')
        self.button = evidence['button']
        if self.button is not None:
            x, y = self.button['x'], self.button['y']
            rx, ry = max(8, round(reference.width * .024)), max(6, round(reference.width * .013))
            self.label_region = (max(0, x - rx), max(0, y - ry),
                                 min(reference.width, x + rx + 1), min(reference.height, y + ry + 1))
            self.label = screen_patch(reference, self.label_region)
            if not distinctive_patch(self.label):
                raise HardwareUnavailable('The approved submit control has no visible label')

    def same_size(self, screen):
        return (screen.width, screen.height) == (self.reference.width, self.reference.height)

    def empty(self, screen):
        if not self.same_size(screen):
            return False
        if self.region is None:
            if unlock_screen_matches(self.reference, screen):
                return True
            if screen.image is None or not same_screen(screen, screen):
                raise HardwareUnavailable('Current passcode screen cannot be read')
            return False
        current = screen_patch(screen, self.region)
        if current is None:
            raise HardwareUnavailable('Current passcode screen cannot be read')
        return same_patch(self.field, current)

    def can_type(self, screen):
        # empty() already checked the strict field. A small banner elsewhere is
        # fine; wholesale replacement by another screen invalidates the choice.
        if self.region is None:
            return True
        if self.button is not None and not same_button_label(self.label, screen_patch(screen, self.label_region)):
            return False
        return same_target(self.reference, screen)

    def submission_state(self, screen, *, check_label=True):
        if not self.same_size(screen) or not same_target(self.reference, screen):
            return 'changed', None
        current = screen_patch(screen, self.region)
        if current is None:
            return 'changed', None
        # The model's rectangle tightly encloses the title above the input.
        # The title must remain and the formerly empty input must have changed.
        middle = self.field.shape[0] // 2
        if (not middle or not distinctive_patch(self.field[:middle])
                or not same_patch(self.field[:middle], current[:middle])):
            return 'changed', None
        if entered_field_changed(self.field[middle:], current[middle:]):
            if not check_label or same_button_label(self.label, screen_patch(screen, self.label_region)):
                return 'ready', current
        return 'waiting', None


class UnconfiguredIOSHardware:
    """Keep cloud updates available before the owner binds their intended phone."""

    input_enabled = False

    def __init__(self):
        self.guard = self

    def attachment_id(self):
        return None

    def capture(self):
        raise HardwareUnavailable("Phone setup is required before capture or input is available")

    def validate_execution(self, command, observation):
        raise HardwareUnavailable("Phone setup is required before capture or input is available")

    def execute(self, command, observation):
        self.validate_execution(command, observation)

    def unlock(self, passcode):
        raise HardwareUnavailable("Phone setup is required before capture or input is available")

    def close(self):
        pass


class IOSHardware:
    message_clipboard_available = True
    notification_center_available = True
    # A scroll may start at the action's point (adapters.scroll_path), as when dragging the AssistiveTouch menu button.
    scroll_from_available = True
    # A drag holds the button along an ordered polyline of screen points (curves, arcs, dials, sliders).
    drag_path_available = True
    # A two-point drag with `flick` is let go while still moving, as a finger throws a card away or turns a page.
    flick_available = True
    # A move, its follow-up steps and the look after them can be asked for as one command (sequences.py).
    sequence_available = True
    # It types private details as text; the runtime holds the screen back after them (runtime._private_withheld).
    private_input_available = True

    def __init__(self, guard, expected_peer, *, input_enabled=False,
                 max_frame_age=2.0, frame_reader=None, state_reader=None,
                 hid_call=None, pointer=None, clock=time.time, monotonic=time.monotonic, request_capture=None):
        """request_capture: called before each capture (screen.request_capture by default); False never asks,
        for the status check that must not turn the capture on."""
        if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", expected_peer):
            raise ValueError("IOS_AGENT_PHONE_ADDRESS must be the paired phone's Bluetooth address")
        if not math.isfinite(max_frame_age) or max_frame_age <= 0:
            raise ValueError("Frame age must be positive and finite")
        if frame_reader is None or state_reader is None or hid_call is None or pointer is None:
            from airtap.hardware.ios_agent import hid_client, screen
            from airtap.hardware.ios_agent.pointer import Pointer
            frame_reader = frame_reader or screen.latest_frame
            state_reader = state_reader or screen.mirror_state
            hid_call = hid_call or hid_client.call
            pointer = pointer or Pointer()
            if request_capture is None:
                request_capture = screen.request_capture
        self.request_capture = request_capture or (lambda **_: None)
        self.guard, self.expected_peer = guard, expected_peer.upper()
        self.input_enabled, self.max_frame_age = input_enabled, max_frame_age
        self.frame_reader, self.state_reader = frame_reader, state_reader
        self.hid_call, self.pointer, self.clock = hid_call, pointer, clock
        self.monotonic = monotonic
        self.absolute = os.environ.get("IOS_AGENT_ABSOLUTE_POINTER", "1") == "1"
        self._pointer_active_at = None
        self._pointer_active_attachment = None
        self._bluetooth_said = SaidOnChange(LOG, clock=monotonic)  # why Bluetooth input is not ready (_bluetooth_ready)
        self.last_timing = None
        self._loop = asyncio.new_event_loop()

    @classmethod
    def from_environment(cls, *, allow_unconfigured=False):
        serial = os.environ.get("AIRTAP_PHONE_SERIAL", "")
        address = os.environ.get("IOS_AGENT_PHONE_ADDRESS", "")
        if allow_unconfigured and (not serial or not address):
            return UnconfiguredIOSHardware()
        guard = USBPhoneGuard(
            serial,
            os.environ.get("AIRTAP_STOP_FILE", "/var/lib/airtap-hardware/STOP"),
        )
        enabled = os.environ.get("AIRTAP_INPUT_ENABLED", "false").lower()
        if enabled not in {"true", "false"}:
            raise ValueError("AIRTAP_INPUT_ENABLED must be true or false")
        return cls(guard, address,
                   input_enabled=enabled == "true")

    def close(self):
        self._loop.close()

    def refresh_prepared_input(self, enabled):
        """Called only after the root-owned preparation interface was verified."""
        if type(enabled) is not bool:
            raise ValueError('Prepared input readiness must be a boolean')
        self.input_enabled = enabled

    def capture(self):
        attachment = self.guard.attachment_id()
        self.request_capture()
        state = self.state_reader()
        if state.get("state") != "mirroring" or state.get("backend") != "usb":
            raise HardwareUnavailable("Verified USB capture is not active")
        source = self.frame_reader()
        age = self.clock() - source.mtime
        if not 0 <= age <= self.max_frame_age:
            raise StaleCapture("Captured frame is stale")
        if self.guard.attachment_id() != attachment:
            raise HardwareUnavailable("Phone changed during capture")
        # Keep the captured JPEG and native dimensions without decoding or reencoding.
        return Frame(source.width, source.height, image=source.jpeg,
                     mime_type="image/jpeg", attachment_id=attachment,
                     source_timestamp=source.mtime)

    def execute(self, command, observation):
        self.last_timing = None
        self.validate_execution(command, observation)
        self._loop.run_until_complete(self._execute(command, observation))

    def trigger_screenshot(self, reference: Frame, admission) -> None:
        """Send one iPhone screenshot shortcut after USB file access is ready."""
        from airtap.hardware.ios_agent.hid_client import expected_attachment

        attachment = reference.attachment_id
        if not attachment or self.guard.attachment_id() != attachment:
            raise HardwareUnavailable("Phone changed before screenshot")
        if not self.input_enabled:
            raise HardwareUnavailable("Physical input is disabled")
        status = self._loop.run_until_complete(self.hid_call("status"))
        if not self._bluetooth_ready(status):
            raise HardwareUnavailable("Phone input is unavailable")
        # The phone will save this image to Photos. Even with the general screen
        # guard off, require the same orientation and a match down to codec noise.
        current = self.capture()
        if current.attachment_id != attachment or reference.image is None or not same_screen(reference, current):
            raise HardwareUnavailable("Screen changed before screenshot")
        admission()
        if not self.input_enabled or self.guard.attachment_id() != attachment:
            raise HardwareUnavailable("Phone input is unavailable")
        if current.source_timestamp is None or not 0 <= self.clock() - current.source_timestamp <= self.max_frame_age:
            raise StaleCapture("Captured frame is stale")
        token = expected_attachment.set(attachment)
        try:
            self._loop.run_until_complete(self.hid_call("key", combo="cmd+shift+3"))
        finally:
            expected_attachment.reset(token)

    def execute_run_tap(self, command, observation, current):
        self.last_timing = None
        self.validate_execution(command, observation)
        self._loop.run_until_complete(self._execute_run_tap(command, observation, current))

    def unlock(self, passcode):
        raise HardwareUnavailable("Prepare and verify the passcode-entry screen before unlocking")

    def prepare_unlock(self, method):
        return self._loop.run_until_complete(self._unlock_phase(method))

    def prepare_learned_unlock(self, method, reference, submission, evidence):
        """Photograph a learned opening; the flag requires a fresh, stable match."""
        if method not in ('swipe_up', 'home', 'already_ready'):
            return self.prepare_unlock(method), False
        try:
            approved = _ApprovedEntry(reference, evidence, submission)
        except (HardwareUnavailable, ValueError):
            return self.prepare_unlock(method), False
        return self._loop.run_until_complete(self._unlock_phase(method, learned_entry=approved))

    def commit_unlock(self, passcode, method, reference, submission, evidence=None, *, before_typing=None):
        """False proves no passcode key was dispatched; exceptions after typing remain uncertain."""
        if not isinstance(passcode, str) or not passcode or not isinstance(reference, Frame):
            return False
        return self._loop.run_until_complete(self._unlock_phase(
            method, passcode, reference, submission, evidence, before_typing=before_typing))

    @staticmethod
    def matches_unlock_entry(reference, current, submission, evidence):
        try:
            approved = _ApprovedEntry(reference, evidence, submission)
            return approved.empty(current) and approved.can_type(current)
        except (HardwareUnavailable, ValueError):
            return False

    @staticmethod
    def _capture_silent(state):
        return (state.get('backend') == 'usb' and state.get('state') == 'connecting'
                and state.get('detail') == USB_CAPTURE_SILENT)

    async def _check_capture_loss(self, check):
        # A healthy capture can stop producing frames when a phone sleeps.
        # A failed mirror, changed peer or ended grant calls for a terminal result.
        from airtap.hardware.ios_agent.hid_client import input_scope
        check()
        status = self.state_reader()
        mirroring = status.get('backend') == 'usb' and status.get('state') == 'mirroring'
        if not mirroring and not self._capture_silent(status):
            raise HardwareUnavailable('USB capture is unavailable')
        if not self.input_enabled or not self._bluetooth_ready(await self.hid_call('status')):
            raise HardwareUnavailable('Phone input is unavailable')
        check()
        scope = input_scope.get()
        if scope and (self.clock() >= scope['expiresAt'] or os.path.exists(scope['cancelFile'])):
            raise HardwareUnavailable('Unlock permission ended')

    async def _unlock_frame(self, after, check, wait=UNLOCK_FRAME_WAIT_SECONDS):
        deadline = self.monotonic() + wait
        while True:
            check()
            try:
                frame = self.capture()
            except StaleCapture:
                frame = None
            except HardwareUnavailable:
                if not self._capture_silent(self.state_reader()):
                    raise
                frame = None
            if (frame is not None and frame.source_timestamp is not None
                    and after < frame.source_timestamp <= self.clock()):
                return frame
            if self.monotonic() >= deadline:
                raise _NoUnlockFrame("No fresh screen arrived during unlock preparation")
            await asyncio.sleep(.02)

    async def _open_unlock(self, method, screen, check, deadline, approved=None, learned_entry=None):
        if method == 'already_ready':
            if approved is not None:
                raise UnlockEntryChanged('The previously open passcode field changed')
            if learned_entry is not None:
                # A single matching frame immediately after wake can be a transition.
                # Return the last fresh picture for a new decision on mismatch.
                try:
                    stable, current = await self._entry_stays(screen, learned_entry, check, UNLOCK_STILL_SECONDS)
                    return current, stable
                except _NoUnlockFrame:
                    await self._check_capture_loss(check)
                    return await self._wake_picture(check), False
            return screen
        screen = await self._woken(screen, check)
        target = approved or learned_entry
        recipe = None
        if target is not None and target.same_size(screen):
            saved = target.reference.unlock_gesture
            if (valid_unlock_gesture(saved, screen.width, screen.height)
                    and saved['holdSeconds'] + saved['dragSeconds'] < deadline - self.monotonic() - UNLOCK_STILL_SECONDS):
                recipe = saved
        observed = await self._opening_gesture(method, screen, check, recipe)
        ended = self.clock()
        first_ended = self.monotonic()
        retry_after = None
        if recipe and recipe['retryAfterSeconds'] is not None:
            retry_after = retry_watch_seconds(recipe, target.reference.unlock_wait_seconds,
                                              default_wait=UNLOCK_OPEN_WAIT_SECONDS, grace=UNLOCK_FRAME_WAIT_SECONDS)
        try:
            if target is None:
                await asyncio.sleep(UNLOCK_OPEN_CHECK_SECONDS)
                progress = await self._unlock_frame(self.clock(), check)
                repeat = not bottom_changed(screen, progress)
            else:
                # Leave room to photograph a cold phone if learned preparation
                # loses the live frame. Commit owns a separate phase deadline.
                watch_until = deadline if approved else deadline - 2 * UNLOCK_FRAME_WAIT_SECONDS - UNLOCK_SETTLE_SECONDS
                matched, progress = await self._replayed_entry(ended, target, check, watch_until,
                                                                stable_target=learned_entry is not None,
                                                                retry_after=retry_after)
                if matched:
                    final = replace(progress, unlock_wait_seconds=progress.source_timestamp - ended, unlock_gesture=observed)
                    return (final, True) if learned_entry else final
                # Without a measured retry, a learned look returns the current
                # screen to the model. A secret commit retains one bounded replay.
                window = target.reference.unlock_wait_seconds or UNLOCK_OPEN_WAIT_SECONDS
                repeat = ((approved is not None or retry_after is not None) and not bottom_changed(screen, progress)
                          and (retry_after is None or self.clock() - ended >= retry_after)
                          and self.monotonic() + window + UNLOCK_STILL_SECONDS < deadline)
                if repeat:
                    live = await self._unlock_frame(self.clock(), check)
                    repeat = not bottom_changed(screen, live)
                    progress = live
            if repeat:
                LOG.info('Phone unlock opening was ignored; opening again')
                check()
                interval = self.monotonic() - first_ended
                observed = await self._opening_gesture(method, progress, check, recipe)
                if observed is not None:
                    observed['retryAfterSeconds'] = interval
                ended = self.clock()
            if target is None:
                wait = max(0, UNLOCK_OPEN_WAIT_SECONDS - (self.clock() - ended))
                final = await self._still_frame(ended, check, wait)
                return replace(final, unlock_wait_seconds=final.source_timestamp - ended, unlock_gesture=observed)
            if repeat:
                matched, progress = await self._replayed_entry(ended, target, check, watch_until,
                                                                stable_target=learned_entry is not None)
                if matched:
                    final = replace(progress, unlock_wait_seconds=progress.source_timestamp - ended, unlock_gesture=observed)
                    return (final, True) if learned_entry else final
            if learned_entry:
                return replace(progress, unlock_wait_seconds=progress.source_timestamp - ended, unlock_gesture=observed), False
            raise UnlockEntryChanged('The opening did not restore the approved empty passcode field')
        except _NoUnlockFrame:
            if approved is not None:
                raise
            await self._check_capture_loss(check)
            LOG.info('Phone unlock preparation lost the screen; waking for a fresh picture')
            picture = await self._wake_picture(check)
            return (picture, False) if learned_entry is not None else picture

    async def _replayed_entry(self, ended, approved, check, deadline, *, stable_target=False, retry_after=None):
        # Measure the same gesture to the approved photo on this phone. If iOS
        # takes longer this time, keep looking for the field until the grace period
        # ends. Neither the delay nor a quiet Lock Screen establishes readiness.
        measured = approved.reference.unlock_wait_seconds or UNLOCK_OPEN_WAIT_SECONDS
        watch = retry_watch_seconds(None, measured, default_wait=UNLOCK_OPEN_WAIT_SECONDS, grace=UNLOCK_FRAME_WAIT_SECONDS)
        if retry_after is not None:
            watch = max(watch, retry_after + UNLOCK_STILL_SECONDS)
        stop = min(ended + watch,
                   self.clock() + deadline - self.monotonic() - .25)
        stable_since = None
        after = ended
        while True:
            screen = await self._unlock_frame(after, check)
            after = screen.source_timestamp
            if approved.empty(screen) and (not stable_target or approved.can_type(screen)):
                if stable_since is None:
                    stable_since = after
                if after - stable_since >= UNLOCK_STILL_SECONDS:
                    return stable_target or approved.can_type(screen), screen
            else:
                stable_since = None
            if after >= stop or (retry_after is not None and stable_since is None and after >= ended + retry_after):
                return False, screen
            await asyncio.sleep(.1)

    async def _entry_stays(self, screen, approved, check, seconds):
        started = screen.source_timestamp
        while approved.empty(screen):
            if screen.source_timestamp - started >= seconds:
                return approved.can_type(screen), screen
            await asyncio.sleep(.1)
            screen = await self._unlock_frame(screen.source_timestamp, check)
        return False, screen

    async def _tap_unlock_submit(self, approved, check):
        typed_at = self.clock()
        await asyncio.sleep(UNLOCK_SETTLE_SECONDS)
        until = self.monotonic() + UNLOCK_FRAME_WAIT_SECONDS
        after = typed_at
        filled, since = None, None
        while self.monotonic() < until:
            current = await self._unlock_frame(after, check)
            after = current.source_timestamp
            state, field = approved.submission_state(current)
            if state == 'changed':
                return
            if state == 'waiting':
                filled, since = None, None
            elif filled is not None and same_patch(filled, field):
                if after - since >= UNLOCK_SETTLE_SECONDS:
                    break
            else:
                filled, since = field, after
            await asyncio.sleep(.1)
        else:
            return
        x, y = approved.button['x'], approved.button['y']
        if self.absolute and current.height > current.width:
            await self._aim(x, y, current)
        else:
            position = await self.pointer.move_to(x, y, verify=True)
            if not position.confirmed or position.measured is None or position.clamped:
                return
        # A phone may auto-open, even between moving the pointer and clicking.
        # Skip re-checking label_region here because the AssistiveTouch cursor now sits over it.
        newer = await self._unlock_frame(self.clock(), check)
        warn_if_zoom_pan(current, newer)
        state, field = approved.submission_state(newer, check_label=False)
        if state == 'ready' and same_patch(filled, field):
            check()
            await self.hid_call('mouse_click', mask=1, hold=.08)

    async def _woken(self, screen, check):
        """The woken screen once two pictures a quarter second apart match, or after WAKE_SETTLE."""
        deadline = self.monotonic() + UNLOCK_WAKE_SETTLE_SECONDS
        while self.monotonic() < deadline:
            await asyncio.sleep(.25)
            later = await self._unlock_frame(screen.source_timestamp, check)
            if same_screen(screen, later):
                return later
            screen = later
        return screen

    async def _opening_gesture(self, method, screen, check, recipe=None):
        if method == 'home':
            await self.hid_call('key', combo='cmd+h')
            return None

        check()
        left, top, right, bottom = self.pointer.bounds()
        absolute = self.absolute and screen.height > screen.width
        if recipe:
            sx, sy = recipe['start']['x'], recipe['start']['y']
            ex, ey = recipe['end']['x'], recipe['end']['y']
            hold, duration = recipe['holdSeconds'], recipe['dragSeconds']
        else:
            sx = ex = screen.width / 2
            sy = screen.height - 1 if absolute else bottom
            ey = screen.height * UNLOCK_SWIPE_END
            hold, duration = (.12 if absolute else .18), None
        pacing = {'duration': duration} if duration is not None else {}
        if absolute:
            # The native last row denotes the absolute endpoint (HID 32767).
            # Relative travel begins at the calibrated reachable cursor center.
            await self._aim(sx, screen.height if sy == screen.height - 1 else sy, screen)
            check()
            try:
                await self.hid_call('mouse_button', mask=1, down=True)
                pressed = self.monotonic()
                await asyncio.sleep(hold)
                check()
                moving = self.monotonic()
                dx = ex - min(max(sx, left), right)
                dy = ey - min(max(sy, top), bottom)
                await self.pointer.move_by(dx, dy, fling=True, **pacing)
                finished = self.monotonic()
            finally:
                await self.hid_call('mouse_button', mask=1, down=False)
            actual_hold, actual_drag = moving - pressed, finished - moving
        else:
            sx, sy = min(max(sx, left), right), min(max(sy, top), bottom)
            ex, ey = min(max(ex, left), right), min(max(ey, top), bottom)
            result = await self.pointer.drag(sx, sy, ex, ey, fling=True, verify=True, hold_seconds=hold, **pacing)
            if result is None or result.hold_seconds is None or result.drag_seconds is None:
                return None
            actual_hold, actual_drag = result.hold_seconds, result.drag_seconds
        return {'start': {'x': round(sx), 'y': round(sy)}, 'end': {'x': round(ex), 'y': round(ey)},
                'holdSeconds': actual_hold, 'dragSeconds': actual_drag, 'retryAfterSeconds': None}

    async def _still_frame(self, after, check, wait=UNLOCK_OPEN_WAIT_SECONDS):
        """The newest frame at the end of UNLOCK_OPEN_WAIT_SECONDS, unchanged for its last UNLOCK_STILL_SECONDS
        when the screen settles that soon.

        Not the first still moment: the Face ID try holds still for seconds before the passcode screen appears.

        A screen that never holds still is photographed as it is, not refused. Something small can keep moving on a
        locked phone for good (an iPhone19,4 on iOS 27.3: five locked tasks out of five ended here at 5.5 s and no
        passcode was ever tried). This picture only goes to the check that decides what the screen is. Typing is
        allowed later, by the commit, which watches the passcode field itself hold still."""
        deadline = self.monotonic() + wait
        anchor = latest = await self._unlock_frame(after, check)
        since = self.monotonic()
        while self.monotonic() < deadline or self.monotonic() - since < UNLOCK_STILL_SECONDS:
            if self.monotonic() >= deadline + UNLOCK_STILL_SECONDS:
                LOG.info('Phone unlock screen was still changing %.1f s after the opening; looking at it as it is',
                         wait + UNLOCK_STILL_SECONDS)
                break
            await asyncio.sleep(.05)
            latest = await self._unlock_frame(latest.source_timestamp, check)
            if not same_screen(anchor, latest):
                anchor, since = latest, self.monotonic()
        return latest

    async def _unlock_phase(self, method, passcode=None, reference=None, submission=None, evidence=None, *, learned_entry=None, before_typing=None):
        from airtap.hardware.ios_agent.hid_client import expected_attachment, input_scope
        self._clear_pointer_activity()
        started = self.monotonic()
        phase_seconds = UNLOCK_COMMIT_PHASE_SECONDS if passcode is not None else UNLOCK_PHASE_SECONDS
        deadline = started + phase_seconds
        phase, typing, attachment = 'preflight', False, None
        original_scope = None
        def check():
            if not started <= self.monotonic() < deadline:
                raise HardwareUnavailable('Unlock preparation exceeded its time limit')
            if self.guard.attachment_id() != attachment:
                raise HardwareUnavailable('Phone changed during unlock')
        def check_submit():
            # Once digits are typed, do not strand submission on the soft phase deadline;
            # keep enforcing physical attachment and the hard grant scope/cancel marker.
            if self.guard.attachment_id() != attachment:
                raise HardwareUnavailable('Phone changed during unlock')
            if original_scope and (self.clock() >= original_scope['expiresAt'] or os.path.exists(original_scope['cancelFile'])):
                raise HardwareUnavailable('Unlock permission ended')
        def stage(name):
            LOG.info('Phone unlock phase=%s elapsed_ms=%d', name, max(0, round((self.monotonic() - started) * 1000)))
        token, scope, submit_scope = None, None, None
        expiry = None
        try:
            stage(phase)
            if not self.input_enabled:
                raise HardwareUnavailable('Physical input is disabled')
            if not isinstance(method, str) or method not in UNLOCK_METHODS:
                raise HardwareUnavailable('Unsupported unlock method')
            if passcode is not None:
                from airtap.hardware.ios_agent.keymap import unsupported_chars
                if not isinstance(submission, str) or submission not in {'auto', 'return', 'tap'}:
                    raise HardwareUnavailable('Passcode submission method is unsupported')
                if unsupported_chars(passcode):
                    raise HardwareUnavailable('Passcode contains unsupported characters')
            attachment = self.guard.attachment_id()
            if not self._bluetooth_ready(await self.hid_call('status')):
                raise HardwareUnavailable("Configured phone's Bluetooth input is not ready")
            # Read the saved phone binding before waking. The absolute path
            # never invokes visual-servo homing or its orientation probe.
            needs_relative_tap = (
                passcode is not None
                and submission == 'tap'
                and (not self.absolute or (reference is not None and reference.height <= reference.width))
            )
            if method == 'swipe_up' or needs_relative_tap:
                await self.pointer.ensure_calibrated()
            check()
            token = expected_attachment.set(attachment)
            original_scope = input_scope.get()
            if original_scope:
                expiry = self.clock() + max(0, deadline - self.monotonic())
                scope = input_scope.set({**original_scope, 'expiresAt': min(original_scope['expiresAt'], expiry)})
            if passcode is None:
                screen = await self._wake_for_unlock(check, stage)
                stage('open')
                screen = await self._open_unlock(method, screen, check, deadline, learned_entry=learned_entry)
                stage('prepared')
                return screen
            approved = _ApprovedEntry(reference, evidence, submission)
            screen = await self._current_unlock_entry(method, approved, check, stage, deadline)
            check()
            if deadline - self.monotonic() < UNLOCK_TYPE_MARGIN_SECONDS[submission]:
                raise HardwareUnavailable('Unlock preparation left too little time to type and submit the passcode')
            if self.clock() - screen.source_timestamp > self.max_frame_age:
                raise HardwareUnavailable('The passcode entry observation aged out before input')
            if before_typing is not None:
                before_typing()
            phase = 'type'; stage(phase)
            if original_scope:
                submit_expiry = min(original_scope['expiresAt'], max(expiry, self.clock() + UNLOCK_SUBMIT_GRACE_SECONDS))
                submit_scope = input_scope.set({**original_scope, 'expiresAt': submit_expiry})
            typing = True  # a missing response can no longer prove no digit arrived
            await self.hid_call('type', text=passcode)
            if submission == 'return':
                check_submit()
                await self.hid_call('key', combo='enter')
            elif submission == 'tap':
                await self._tap_unlock_submit(approved, check_submit)
            stage('attempted')
            return True
        except UnlockEntryChanged as error:
            if typing:
                stage('uncertain')
                raise HardwareUnavailable('Passcode dispatch outcome is uncertain') from error
            stage('entry_changed')
            raise
        except Exception:
            stage('uncertain' if typing else 'not_attempted')
            if passcode is not None and not typing:
                return False
            raise
        finally:
            if submit_scope is not None:
                input_scope.reset(submit_scope)
            if scope is not None:
                input_scope.reset(scope)
            if token is not None:
                expected_attachment.reset(token)

    async def _current_unlock_entry(self, method, approved, check, stage, deadline):
        went_dark = False
        try:
            # A frame newer than this call distinguishes a lit phone from the
            # old image still in a sleeping phone's capture buffer.
            screen = await self._unlock_frame(self.clock(), check, UNLOCK_SETTLE_SECONDS)
        except _NoUnlockFrame:
            screen = await self._wake_for_unlock(check, stage)
        else:
            try:
                ready, screen = await self._entry_stays(screen, approved, check, UNLOCK_STILL_SECONDS)
            except _NoUnlockFrame:
                # Lit when the commit came, dark before the field held still: reopen it like a phone found dark.
                # The model's 6 s look at the passcode screen ended as iOS turned it off, and giving up here
                # cost the owner a second round of looks on every task.
                went_dark = True
            else:
                if ready:
                    return screen
                raise UnlockEntryChanged('The live screen changed since empty passcode entry was approved')

        # Reaching here means this commit actually saw a fresh image. Losing
        # the stream after this point is different from never reaching the phone.
        try:
            if went_dark:
                await self._check_capture_loss(check)
                screen = await self._wake_for_unlock(check, stage)
            hold = max(UNLOCK_WAKE_SETTLE_SECONDS, approved.reference.unlock_wait_seconds or 0)
            ready, screen = await self._entry_stays(screen, approved, check, hold)
            if ready:
                return screen
            stage('open')
            return await self._open_unlock(method, screen, check, deadline, approved)
        except _NoUnlockFrame as error:
            await self._check_capture_loss(check)
            raise UnlockEntryChanged('The phone stopped showing the approved passcode field before typing') from error

    async def _wake_picture(self, check, wait=UNLOCK_FRAME_WAIT_SECONDS):
        check()
        await self.hid_call('key', combo=UNLOCK_WAKE_COMBO)
        woke_at = self.clock()
        await asyncio.sleep(UNLOCK_SETTLE_SECONDS)
        return await self._unlock_frame(woke_at, check, wait)

    async def _wake_for_unlock(self, check, stage):
        stage('wake')
        try:
            return await self._wake_picture(check, UNLOCK_KEY_RETRY_SECONDS)
        except _NoUnlockFrame:
            stage('wake_again')
            return await self._wake_picture(check)

    def _bluetooth_ready(self, status) -> bool:
        """Whether the keyboard service has this phone ready for input (phone_status.bluetooth_ready).

        When it does not, the caller refuses with one sentence whatever the cause. The cause is written here,
        as its fixed word (phone_status.bluetooth_reason), once for as long as it is the same: a task asks
        again every second or so, and a warning is forced to the SD card (paths._KeptLog).
        """
        reason = bluetooth_reason(status, self.expected_peer)
        if reason is None:
            self._bluetooth_said.over(logging.INFO, 'Bluetooth input is ready again; it was not, for: %s')
            return True
        self._bluetooth_said.say(reason, logging.WARNING, 'Bluetooth input is not ready: %s', reason)
        return False

    @staticmethod
    def prepare_type_text(text: str) -> str:
        return normalize_typing_punctuation(text)

    def validate_execution(self, command, observation):
        if not self.input_enabled:
            raise HardwareUnavailable("Physical input is disabled")
        self.guard.attachment_id()
        if command["action"]["kind"] == "type":
            from airtap.hardware.ios_agent.keymap import unsupported_chars
            if unsupported_chars(command["action"]["text"]):
                raise InputNotSent("Text contains characters this charger's keyboard cannot type")

    def _pointer_warm(self, attachment) -> bool:
        if self._pointer_active_at is None or self._pointer_active_attachment != attachment:
            return False
        elapsed = self.monotonic() - self._pointer_active_at
        return 0 <= elapsed <= POINTER_ACTIVE_SECONDS

    def _clear_pointer_activity(self) -> None:
        self._pointer_active_at = None
        self._pointer_active_attachment = None

    async def _execute(self, command, observation):
        from airtap.hardware.ios_agent.pointer import CalibrationMissing, PointerUnverified
        guard_started = self.monotonic()
        try:  # nothing has been sent yet: any failure here is a refusal, not an uncertain input
            attachment = self.guard.attachment_id()
            if not self._bluetooth_ready(await self.hid_call('status')):
                raise HardwareUnavailable("Configured phone's Bluetooth input is not ready")
            current = self.capture()
            if (current.width, current.height) != (observation["width"], observation["height"]):
                raise HardwareUnavailable("Screen orientation changed")
            if self.guard.attachment_id() != attachment:
                raise HardwareUnavailable("Phone changed before input")
        except Exception as error:
            guard_ms = max(0, int(round((self.monotonic() - guard_started) * 1000)))
            self.last_timing = {"guardMs": guard_ms, "hidMs": 0}
            self._clear_pointer_activity()
            raise InputNotSent(str(error) or type(error).__name__) from error
        guard_ms = max(0, int(round((self.monotonic() - guard_started) * 1000)))
        from airtap.hardware.ios_agent.hid_client import expected_attachment
        token = expected_attachment.set(attachment)
        hid_started = self.monotonic()
        try:
            warm = (command["action"]["kind"] == "tap" and self.absolute
                    and current.height > current.width and self._pointer_warm(attachment))
            await self._dispatch(command["action"], current, attachment, warm_tap=warm)
            if command["action"]["kind"] in ("tap", "scroll", "drag") and parks_pointer():
                await self._park_pointer()
            hid_ms = max(0, int(round((self.monotonic() - hid_started) * 1000)))
            self.last_timing = {"guardMs": guard_ms, "hidMs": hid_ms}
        except (PointerUnverified, CalibrationMissing) as error:
            # Raised before any button goes down; the pointer may have moved, which presses nothing.
            hid_ms = max(0, int(round((self.monotonic() - hid_started) * 1000)))
            self.last_timing = {"guardMs": guard_ms, "hidMs": hid_ms}
            self._clear_pointer_activity()
            raise InputNotSent(str(error)) from error
        except Exception:
            self._clear_pointer_activity()
            raise
        finally:
            expected_attachment.reset(token)

    async def _execute_run_tap(self, command, observation, current):
        """Fast tap dispatch inside a tap run: reuses the fresh frame already captured by `_send_run` and,
        while the pointer is still active, skips the redundant Bluetooth status scan and double-send wake."""
        from airtap.hardware.ios_agent.pointer import CalibrationMissing, PointerUnverified
        guard_started = self.monotonic()
        try:  # nothing has been sent yet: any failure here is a refusal, not an uncertain input
            if command["action"]["kind"] != "tap":
                raise HardwareUnavailable("Tap run can only dispatch taps")
            attachment = self.guard.attachment_id()
            if current.attachment_id != attachment:
                raise HardwareUnavailable("Phone changed before input")
            if (current.width, current.height) != (observation["width"], observation["height"]):
                raise HardwareUnavailable("Screen orientation changed")
            absolute = self.absolute and current.height > current.width
            warm = absolute and self._pointer_warm(attachment)
            if not warm and not self._bluetooth_ready(await self.hid_call('status')):
                raise HardwareUnavailable("Configured phone's Bluetooth input is not ready")
            if self.guard.attachment_id() != attachment:
                raise HardwareUnavailable("Phone changed before input")
        except Exception as error:
            guard_ms = max(0, int(round((self.monotonic() - guard_started) * 1000)))
            self.last_timing = {"guardMs": guard_ms, "hidMs": 0}
            self._clear_pointer_activity()
            raise InputNotSent(str(error) or type(error).__name__) from error
        guard_ms = max(0, int(round((self.monotonic() - guard_started) * 1000)))
        from airtap.hardware.ios_agent.hid_client import expected_attachment
        token = expected_attachment.set(attachment)
        hid_started = self.monotonic()
        try:
            await self._dispatch(command["action"], current, attachment, warm_tap=warm, aim_is_preflight=True)
            hid_ms = max(0, int(round((self.monotonic() - hid_started) * 1000)))
            self.last_timing = {"guardMs": guard_ms, "hidMs": hid_ms}
        except InputNotSent:
            hid_ms = max(0, int(round((self.monotonic() - hid_started) * 1000)))
            self.last_timing = {"guardMs": guard_ms, "hidMs": hid_ms}
            self._clear_pointer_activity()
            raise
        except (PointerUnverified, CalibrationMissing) as error:
            # Raised before any button goes down; the pointer may have moved, which presses nothing.
            hid_ms = max(0, int(round((self.monotonic() - hid_started) * 1000)))
            self.last_timing = {"guardMs": guard_ms, "hidMs": hid_ms}
            self._clear_pointer_activity()
            raise InputNotSent(str(error)) from error
        except Exception:
            self._clear_pointer_activity()
            raise
        finally:
            expected_attachment.reset(token)

    async def _park_pointer(self):
        """Move the cursor to its home corner after a tap or scroll.

        Left where it pressed, the cursor fades a few seconds later, while the next decision is being made, and
        that fade looks like a screen change exactly where the next input will land (measured on Uber's fare list,
        where it refused half the scrolls). Parking is cosmetic: the input was already sent, so a failure here
        must not turn its receipt into an uncertain one."""
        self._clear_pointer_activity()
        try:
            await asyncio.sleep(PARK_AFTER_SECONDS)  # moved away at once, the cursor cancelled a tap Uber had not handled yet
            await self.pointer.home()
        except Exception:  # noqa: BLE001 - the next input re-checks Bluetooth and the attachment
            pass

    async def _aim(self, x, y, current, *, warm=False):
        """Put the pointer on (x, y); the screen's size maps onto 0..ABSOLUTE_MAX. A phone whose cursor had faded can
        drop one absolute report, and the click then lands where the cursor waited: send twice when cold, or once
        with a short settle while the cursor is already active.

        The first of the two is one unit away (0.04 px), because iOS ignores an absolute report that repeats the
        last absolute position, wherever relative moves have taken the pointer since. Measured on a test iPhone:
        aimed at a point, moved away, aimed there again, obeyed 0 times in 7 with the position sent twice and 8 in
        8 this way. Of two scrolls alike the second started where the first ended (10 of 10) and the third ran off
        the edge of the screen; that is also why a third sideways swipe running did nothing."""
        position = dict(x=round(x / current.width * ABSOLUTE_MAX), y=round(y / current.height * ABSOLUTE_MAX))
        if warm:
            await self.hid_call("mouse_abs", **position, wake=False)
            await asyncio.sleep(ABSOLUTE_ACTIVE_SETTLE_SECONDS)
            return
        beside = {axis: value - 1 if value else 1 for axis, value in position.items()}
        for report in (beside, position):
            await self.hid_call("mouse_abs", **report)
            await asyncio.sleep(ABSOLUTE_SETTLE_SECONDS)

    async def _open_notification_center(self, current):
        if current.height <= current.width:
            raise InputNotSent('Opening Notification Center requires an upright iPhone')
        x, end = current.width / 2, current.height * NOTIFICATION_CENTER_SWIPE_END
        _, top, _, _ = self.pointer.bounds()
        if not self.absolute:
            await self.pointer.drag(x, top, x, end, verify=True, fling=True)
            return
        # Aim at the native top row, just as the unlock swipe aims at the native bottom row.
        # iOS clamps the pointer center to its calibrated inset, so measure the drag from there.
        await self._fling(x, 0, 0, end - top, current)

    async def _fling(self, x, y, dx, dy, current):
        """Press at (x, y), move by (dx, dy) and let go while still moving, with absolute aim."""
        try:
            await self._aim(x, y, current)
        except Exception as error:
            # Raised before any button goes down; moving the pointer presses nothing.
            raise InputNotSent(str(error) or type(error).__name__) from error
        try:
            await self.hid_call('mouse_button', mask=1, down=True)
            await asyncio.sleep(.12)
            await self.pointer.move_by(dx, dy, fling=True)
        finally:
            await self.hid_call('mouse_button', mask=1, down=False)

    async def _dispatch(self, action, current, attachment, *, warm_tap=False, aim_is_preflight=False):
        kind = action["kind"]
        # Absolute positions are mapped for a phone held upright only; sideways uses the verified relative path.
        absolute = self.absolute and current.height > current.width
        if kind == "tap" and absolute:
            if aim_is_preflight:
                try:
                    await self._aim(action["x"], action["y"], current, warm=warm_tap)
                except Exception as error:
                    # Raised before any button goes down; moving the pointer presses nothing.
                    raise InputNotSent(str(error) or type(error).__name__) from error
            else:
                await self._aim(action["x"], action["y"], current, warm=warm_tap)
            await self.hid_call("mouse_click", mask=1, hold=0.08)
            self._pointer_active_at = self.monotonic()
            self._pointer_active_attachment = attachment
        elif kind == "tap":
            self._clear_pointer_activity()
            await self.pointer.tap(action["x"], action["y"], verify=True)
        elif kind == "scroll":
            self._clear_pointer_activity()
            # Protocol amount is screenshot pixels. Use a verified drag, bounded
            # to the current screen; a large request requires another observation.
            width, height = current.width, current.height
            dx, dy = SCROLL_FINGER[action["direction"]]
            start_x, start_y, end_x, end_y = scroll_path(action, width, height)
            # Every direction slows down and stops before release, after waiting out the Bluetooth link
            # (pointer.release_pause): a release queued behind the movement is a flick. Sideways used to fling. In
            # testing, with the aim fixed (_aim): this drag turned Home Screen pages 18 of 18 to the right and 10 of
            # 10 back. An earlier run blamed flings that start on an app icon; its failures were aims that repeated
            # the one before and were ignored. Not yet measured on App Library or inside apps. In a real task the
            # same 30% drag turned 7 pages in 17: a page turn now drags past halfway (adapters.SCROLL_MAX_SIDEWAYS).
            # Up and down also show iOS the stop (pointer.stop, three counts apart), or a list still glides on: about
            # four times in ten with none, and one long scroll in twelve with a single count.
            # Sideways does not: whether a page still turns after that extra count has not been measured.
            from airtap.hardware.ios_agent.pointer import release_pause
            if absolute:
                await self._aim(start_x, start_y, current)
                await self.hid_call("mouse_button", mask=1, down=True)
                try:
                    await asyncio.sleep(0.18)
                    reports = await self.pointer.move_by(end_x - start_x, end_y - start_y, fling=False)
                    if dy and reports:
                        reports = await self.pointer.stop(0, dy, reports)
                    await asyncio.sleep(release_pause(reports))
                finally:
                    await self.hid_call("mouse_button", mask=1, down=False)
            else:
                await self.pointer.drag(start_x, start_y, end_x, end_y, fling=False, verify=True, stop=bool(dy))
        elif kind == "drag" and action.get("flick"):
            self._clear_pointer_activity()
            start, end = action["points"]
            x, y, dx, dy = start["x"], start["y"], end["x"] - start["x"], end["y"] - start["y"]
            # Straight along the longer direction: the pointer moves one axis at a time, so a slanted flick would
            # turn a corner on the way and be let go moving along one axis only.
            dx, dy = (dx, 0) if abs(dx) > abs(dy) else (0, dy)
            if absolute:
                await self._fling(x, y, dx, dy, current)
            else:
                await self.pointer.drag(x, y, x + dx, y + dy, fling=True, verify=True)
        elif kind == "drag":
            self._clear_pointer_activity()
            points = [(point["x"], point["y"]) for point in action["points"]]
            from airtap.hardware.ios_agent.pointer import PRESS_BEFORE_DRAG, release_pause
            if absolute:
                batches = self.pointer.plan_path(points)  # refuses a drag too long to finish, before anything is sent
                start_x, start_y = points[0]
                try:
                    await self._aim(start_x, start_y, current)
                except Exception as error:
                    # Raised before any button goes down; moving the pointer presses nothing.
                    raise InputNotSent(str(error) or type(error).__name__) from error
                await self.hid_call("mouse_button", mask=1, down=True)
                try:
                    await asyncio.sleep(PRESS_BEFORE_DRAG)
                    reports = await self.pointer.move_path(batches)
                    await asyncio.sleep(release_pause(reports))
                finally:
                    await self.hid_call("mouse_button", mask=1, down=False)
            else:
                await self.pointer.drag_path(points, verify=True)
        elif kind == "type":
            self._clear_pointer_activity()
            # Sealed values also use this path, so dispatch requires text the keyboard can already type.
            from airtap.hardware.ios_agent.keymap import unsupported_chars
            if unsupported_chars(action["text"]):
                raise HardwareUnavailable("Text contains characters unsupported by the US keyboard driver")
            await self.hid_call("type", text=action["text"])
        elif kind == "key":
            self._clear_pointer_activity()
            if action["key"] == "HOME":
                await self.hid_call("consumer", usage=HOME_CONSUMER_USAGE)
            elif action["key"] == NOTIFICATION_CENTER_KEY:
                await self._open_notification_center(current)
            elif action["key"] == "SPOTLIGHT":
                await self.hid_call("key", combo=SPOTLIGHT_COMBO)
            elif action["key"] == "CLIPBOARD_PASTE":
                await self.hid_call("key", combo="cmd+v")
            elif action["key"] == "MESSAGE_DRAFT_CLEAR":
                await self.hid_call("key", combo="cmd+a")
                await asyncio.sleep(0.12)
                if self.guard.attachment_id() != attachment:
                    raise HardwareUnavailable("Phone changed before clearing the draft")
                await self.hid_call("key", combo="backspace")
            else:
                await self.hid_call("key", combo=action["key"].lower())
        elif kind == "wait":
            deadline = self._loop.time() + action["milliseconds"] / 1000
            while self._loop.time() < deadline:
                if self.guard.attachment_id() != attachment:
                    raise HardwareUnavailable("Phone disconnected while waiting")
                await asyncio.sleep(min(0.05, max(0, deadline - self._loop.time())))
        else:
            raise ValueError("Unsupported phone action")

    def keepalive(self, *, admission=None) -> bool:
        """Renew capture and send a non-printing Shift while an authorized task waits."""
        if admission is not None:
            admission()
        if not self.guard.attachment_id():
            return False
        self.request_capture(wait=0)

        async def _pulse():
            if not self._bluetooth_ready(await self.hid_call('status')):
                return False
            if admission is not None:
                admission()
            await self.hid_call('key', combo=UNLOCK_WAKE_COMBO)
            return True
        return self._loop.run_until_complete(_pulse())
