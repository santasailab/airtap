"""Absolute pointer positioning for iOS, in screenshot pixels, with verification.

iOS applies speed-dependent acceleration to a Bluetooth mouse, but for a
*constant* step size sent at a constant rate the travel is linear in the
number of reports. So:

  1. HOME: push hard into the bottom-left corner; iOS clamps the pointer
     there, giving a known absolute position.
  2. Cover the distance to the target with runs of constant-size steps,
     coarse to fine (16, 4, 1 counts/report), using calibrated px/report
     gains. Axes are moved one at a time so the speed stays constant.
  3. VERIFY: approach the target with a short final move and find the pointer
     disc as the *difference* between the frame before and after that move.
     This works on any screen (no clean baseline needed). If it landed more
     than a couple of pixels off, correct once.

Scrolling and swiping are done as held drags (content follows the pointer
1:1) which is far more predictable than the mouse wheel, which iOS
accelerates heavily.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass, field

from . import hid_client, paths
from .screen import fresh_frame, latest_frame
from .vision import changed_fraction, disc_diameter, gray, moved_discs, pointer_pair

log = logging.getLogger("ios-agent.pointer")

CAL_FILE = os.path.join(paths.STATE_DIR, "pointer.json")
STEPS = (16, 4, 1)  # HID counts per report, coarse -> fine
INTERVAL = 0.008  # seconds between reports; gains are specific to this rate
# The link the gains were measured over. The keyboard and pointer moved from classic Bluetooth to
# Bluetooth LE; over LE the reports reach iOS in bursts, one per connection interval (15 ms in
# testing), so iOS sees another rate and accelerates the pointer differently. A calibration saved
# without this tag was measured over classic and is not used (`Calibration.load`).
TRANSPORT = "le"
# A drag that should leave a list where it was dragged holds still this long before the button goes up, once every
# report could have reached the phone. Over LE the charger only writes reports; the link carries them later. A
# test capture (iPhone, 15 ms interval, peripheral latency 4) sent notifications about every 60 ms, two at a time,
# one of them 273 ms after it was written. A drag writes one every INTERVAL, so most of it can still be queued when
# the hold starts, and the button-up then reaches iOS right behind the movement: a flick. In one test a scroll
# asking for 21% of the screen moved Settings by about 79%.
HOLD_BEFORE_RELEASE = 0.35
# ponytail: two reports per 60 ms, measured once in testing with sparse reports; tune once a phone's link is measured.
LINK_REPORT_SECONDS = float(os.environ.get("IOS_AGENT_LINK_REPORT_S", "0.03"))


# iOS judges a release by the last movement it saw, and hears nothing while the pointer is held still, so a held
# drag can still be let go as a flick. In testing (test iPhone, Settings > Apps, 20 scrolls each,
# clear measurements only): held silently 7 of 16 glided on to 1.8-3.6 times what was asked; zero-motion reports
# through the hold 7 of 18; held 1.5 s 6 of 15. One 1-count report this long after the link has delivered the drag,
# then the hold: 0 of 20. That count moved the pointer 17 px, 0.65% of the screen's height.
STOP_COUNT_AFTER = 0.1
# One count is not always enough for a long drag. In testing (test iPhone, Settings and Settings > Apps,
# scrolls of 57% of the screen, which is 8 movement reports): with one count 6 of 77 went most of a screen further
# than asked, the first of them in a person's own task. It was not the link: btmon on the charger showed a flung
# scroll and a clean one handed over and completed at the same milliseconds, and the same scroll from the same
# place was clean three times and flung the fourth. Three counts 0.12 s apart: 0 of 72 flung and 6 drifted on
# about 7% of the screen. Three counts this far apart: 0 of 72 flung and 1 drifted about 3%. The gap is what the
# link needs: a report written while it is idle went out up to 250 ms later, so counts 0.12 s apart mostly reached
# the phone two at a time. Why iOS flings one scroll in twelve is not known.
# ponytail: three and 0.27 s for every stopped drag, short ones too (one count was only ever tried on 20 of them);
# 0.55 s a scroll. Fewer or closer for short drags once that is measured on 60 or more scrolls.
STOP_COUNTS = 3
STOP_COUNT_GAP = 0.27


def link_wait(reports: int) -> float:
    """How long the link takes to deliver `reports` reports written one every INTERVAL."""
    return max(0, reports) * max(0.0, LINK_REPORT_SECONDS - INTERVAL)


def release_pause(reports: int) -> float:
    """How long a drag of `reports` reports holds still before release: the link's backlog, then the hold."""
    return HOLD_BEFORE_RELEASE + link_wait(reports)


# Maximum per-axis pixel span for one diagonal staircase step in `move_path`, written for a 498 px short-side
# frame (scaled by `_unit()`). Straight horizontal and vertical segments are never subdivided.
DRAG_STEP_PX = 16.0
HOME_REPORTS = 24  # 24 x 127 counts is far more than any screen needs
APPROACH_PX = 40  # length of the final verified approach
TOLERANCE_PX = 4.0  # (in a 498 px wide frame) a tap this close to its target is not corrected
FRAME_LAG = 0.15  # phone -> Pi: a change shows up in a frame about this long after it happened
FRAME_WAIT = 0.7  # give up waiting for such a frame after this long
KEEP_POS_S = float(os.environ.get("IOS_AGENT_KEEP_POINTER_S", "60"))  # trust a verified pointer position (skip homing) this long; a wrong guess is caught by verification and re-homed
WIDE_WINDOW = 180  # second, wider search for the disc if it is not near the expected spot
GAIN_EMA = 0.1  # how fast the coarse gain follows measured travel (0 = never learn); single landings are noisy
GAIN_SAVE_INTERVAL = 30.0  # seconds between writes of a learned calibration
PROBE_INTERVAL = 20.0  # s: after an orientation check, do not repeat it for failed verifications this long
# A calibration is trusted once verified moves have found the pointer where it put it TRUST_HITS times, and
# TRUST_RATIO times for each move that did not find it. Only a trusted one is kept when a job begins with the
# screen turned the other way (phone_setup.calibration_proven is the same rule): one measured on an iPad at night
# passed its own checks and then placed the pointer for one tap in 36. The counts are halved past SCORE_WINDOW, so
# they say how the calibration does lately.
TRUST_HITS, TRUST_RATIO, SCORE_WINDOW = 5, 3, 200
SCORE_SAVE_INTERVAL = 300.0  # seconds between writes of the counts when they do not change whether it is trusted
NO_POINTER_NOTE = ("no pointer is visible on the screen at all: AssistiveTouch is probably switched off on the iPhone "
                   "(Settings > Accessibility > Touch > AssistiveTouch). Taps and swipes cannot work until a human "
                   "turns it on; the keyboard still works.")

DEFAULT_GAINS = {"16": 16.47, "4": 2.245, "1": 0.245}  # re-measured at 498x1080; they depend on the iPhone pointer tracking-speed setting


class CalibrationMissing(Exception):
    pass


class CalibrationFailed(Exception):
    pass


class PointerUnverified(Exception):
    """No button input was sent because its target could not be verified."""


DISC_FRAME_PX = 22  # pointer disc diameter in a 498 px wide frame (same as vision.DISC_PX)


def attached_phone() -> str | None:
    """USB serial (the UDID without its dash) of the iPhone plugged into the Pi, or None.

    This is what tells one phone from another: every phone gets its own calibration file.
    """
    try:
        for d in sorted(os.listdir("/sys/bus/usb/devices")):
            base = f"/sys/bus/usb/devices/{d}/"
            try:
                with open(base + "idVendor") as f:
                    if f.read().strip() != "05ac":
                        continue
                with open(base + "idProduct") as f:
                    if not f.read().strip().startswith("12"):
                        continue  # an Apple keyboard, hub... not an iPhone
                with open(base + "serial") as f:
                    serial = "".join(c for c in f.read().strip() if c.isalnum())
                if serial:
                    return serial
            except OSError:
                continue
    except OSError:
        pass
    return None


def cal_path(serial: str | None) -> str:
    """Calibration file for one phone (the legacy pointer.json when the phone cannot be identified)."""
    return os.path.join(paths.STATE_DIR, f"pointer-{serial}.json") if serial else CAL_FILE


@dataclass
class Calibration:
    width: int  # frame size the numbers below are in
    height: int
    origin_x: float  # pointer centre when homed to the bottom-left corner
    origin_y: float
    max_x: float  # furthest right the pointer centre goes
    min_y: float  # furthest up the pointer centre goes
    gains: dict  # str(step) -> pixels travelled per report
    interval: float = INTERVAL
    created: float = 0.0
    x_factor: float = 1.0  # learned per-axis multipliers on the gains (the axes drift independently)
    y_factor: float = 1.0
    disc: float = 0.0  # pointer disc diameter in px of this calibration's frame (0 = the usual default)
    device: str = ""  # USB serial of the phone this was measured on
    measured: bool = False  # Only an explicitly measured calibration may enable input.
    transport: str = TRANSPORT  # written with every save
    hits: int = 0  # verified moves that found the pointer where this calibration put it
    misses: int = 0  # verified moves that did not find it (not counted when no pointer is on screen at all)

    def trusted(self) -> bool:
        """Has placed the pointer often enough to be kept when the screen turns (TRUST_HITS, TRUST_RATIO)."""
        return self.measured and self.hits >= TRUST_HITS and self.hits >= TRUST_RATIO * self.misses

    def save(self, path: str = CAL_FILE) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with paths.open_private(tmp, "w") as f:
            json.dump(asdict(self), f, indent=2)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str = CAL_FILE) -> "Calibration":
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            raise CalibrationMissing("pointer calibration is missing; calibrate the attached phone before input") from None
        if data.get("transport") != TRANSPORT:
            # As a phone that was never measured: setup measures it again (phone_setup, `_measurement`).
            # Logged where it is loaded, which is once for each phone a process meets.
            log.warning("the calibration in %s was measured over classic Bluetooth and is set aside: "
                        "the phone is to be measured again over Bluetooth LE", path)
            raise CalibrationMissing("pointer calibration was measured over another link; calibrate the attached phone before input")
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in data.items() if k in known})

    @classmethod
    def default(cls, width: int = 498, height: int = 1080) -> "Calibration":
        return cls(width=498, height=1080, origin_x=21.0, origin_y=1058.0, max_x=477.0, min_y=22.0,
                   gains=dict(DEFAULT_GAINS), created=0.0, measured=False)

    @classmethod
    def generic(cls, width: int, height: int, device: str = "") -> "Calibration":
        """Best guess for a phone that has not been measured: the defaults, with the edge margins applied to
        this frame's own size (so any aspect ratio or orientation is at least roughly right)."""
        k = min(width, height) / 498
        return cls(width=width, height=height, origin_x=21.0 * k, origin_y=height - 22.0 * k,
                   max_x=width - 21.0 * k, min_y=22.0 * k, gains={s: g * k for s, g in DEFAULT_GAINS.items()},
                   created=0.0, device=device, measured=False)


@dataclass
class PointerResult:
    target: tuple  # where we asked for (after clamping to the reachable area)
    measured: tuple | None  # where the pointer was actually seen, if verified
    error: tuple | None  # measured - target
    confirmed: bool
    clamped: bool = False
    notes: list = field(default_factory=list)
    hold_seconds: float | None = None
    drag_seconds: float | None = None

    def as_dict(self) -> dict:
        r = lambda t: None if t is None else [round(t[0], 1), round(t[1], 1)]  # noqa: E731
        return {"target": r(self.target), "measured": r(self.measured), "error": r(self.error),
                "confirmed": self.confirmed, "clamped": self.clamped, "notes": self.notes}


class Pointer:
    def __init__(self, cal: Calibration | None = None):
        self._cal = cal
        self._fixed_cal = cal is not None  # given explicitly (tests): never swapped for the attached phone's
        self._phone: str | None = None  # USB serial the loaded calibration belongs to
        self._phone_checked = 0.0
        self._cal_file = CAL_FILE
        self._cal_mtime = 0.0
        self._measuring_disc: float | None = None  # disc size found by the calibration that is running
        self._servo_first = False  # this phone's planned moves keep missing: position step by step
        self._fast_failed = 0
        self.pos: tuple | None = None  # best estimate of the pointer, frame px
        self.pos_time = 0.0  # when `pos` was last *verified* (0 = never / unverified)
        self.keep_position = os.environ.get("IOS_AGENT_KEEP_POINTER", "1") != "0"
        self._last_save = 0.0
        self._learned = 0  # verified moves that adjusted the gain (for status/tests)
        self._unverified = 0  # consecutive moves whose pointer could not be found (2 -> re-measure the gains)
        self.rot = 0  # how far the phone's pointer axes are turned from the picture (0/90/180/270)
        self._probed_at = 0.0  # when the orientation was last checked
        self._frame_was: tuple | None = None  # size of the picture the last verified move was planned on

    @property
    def cal(self) -> Calibration:
        """The calibration of the phone that is plugged in now (reloaded when another phone is attached)."""
        if self._fixed_cal:
            return self._cal
        now = time.time()
        if self._cal is None or now - self._phone_checked > 2.0:
            self._phone_checked = now
            phone = attached_phone()
            if self._cal is None or phone != self._phone or self._file_mtime() != self._cal_mtime:
                self._load_for(phone)  # another phone, or `iosctl calibrate` rewrote this phone's file
        return self._cal

    def _file_mtime(self) -> float:
        try:
            return os.path.getmtime(self._cal_file)
        except OSError:
            return 0.0

    def _load_for(self, phone: str | None) -> None:
        if self._cal is not None and phone != self._phone:
            log.warning("a different phone is attached (%s -> %s): loading its calibration", self._phone, phone)
        self._phone, self._cal_file = phone, cal_path(phone)
        self.pos, self.pos_time, self.rot, self._probed_at = None, 0.0, 0, 0.0
        self._servo_first, self._fast_failed, self._frame_was = False, 0, None
        try:
            self._cal = Calibration.load(self._cal_file)
            log.info("pointer calibration for phone %s loaded (%dx%d)", phone, self._cal.width, self._cal.height)
        except CalibrationMissing:
            try:
                fr = latest_frame()
                self._cal = Calibration.generic(fr.width, fr.height, phone or "")
            except Exception:  # noqa: BLE001 - not mirroring yet: plain defaults until it is
                self._cal = Calibration.default()
            log.warning("no calibration for phone %s yet: pointer input is disabled until it is measured", phone)
        self._cal_mtime = self._file_mtime()

    async def ensure_calibrated(self) -> str | None:
        """Require explicit calibration; never move a new phone automatically during an action."""
        cal = self.cal
        if not cal.measured:
            raise CalibrationMissing("The attached phone has no measured calibration; run explicit calibration before input")
        if not self._fixed_cal and (self._phone is None or cal.device != self._phone):
            raise CalibrationMissing("The calibration does not belong to the attached USB phone")
        return None

    def _scale(self) -> float:
        """Frame size can change (e.g. a different mirroring resolution or portrait/landscape rotation)."""
        fr, c = latest_frame(), self.cal
        return min(fr.width, fr.height) / min(c.width, c.height)

    def _disc(self) -> float:
        """Diameter of this phone's pointer disc in px of the current frame (pointer size is a phone setting)."""
        c, fr = self.cal, latest_frame()
        short = min(fr.width, fr.height)
        return c.disc * short / min(c.width, c.height) if c.disc else DISC_FRAME_PX * short / 498

    @staticmethod
    def _unit() -> float:
        """Scale for the pixel constants in this file (APPROACH_PX, TOLERANCE_PX, search windows...), which are
        written for a 498 px short-side frame. NOT relative to the calibration: that may be stored at any size."""
        fr = latest_frame()
        return min(fr.width, fr.height) / 498

    # ---------------------------------------------------------- orientation
    # iOS moves the pointer in the frame of the DEVICE orientation. If the phone is lying on its side (or was
    # picked up and turned) while the app on screen stays portrait, "mouse right" moves the pointer up or down
    # the picture. `rot` is that rotation; everything else in this class thinks in screen directions.
    def _to_hid(self, sx: int, sy: int) -> tuple:
        """Screen-direction counts (right, down) -> the counts to send for the current rotation."""
        return {0: (sx, sy), 90: (sy, -sx), 180: (-sx, -sy), 270: (-sy, sx)}[self.rot]

    async def _stream(self, sx: int, sy: int, n: int) -> None:
        dx, dy = self._to_hid(sx, sy)
        await hid_client.call("mouse_stream", dx=dx, dy=dy, n=n, interval=INTERVAL)

    async def detect_orientation(self) -> bool:
        """Find which way the phone's pointer axes are turned. Returns True if `rot` changed.

        Push the raw mouse hard "left+down": the pointer ends in a different corner of the picture for each
        rotation. Then step diagonally away from that corner and see where on the screen the disc moved.
        Takes ~1.5 s, never clicks. Leaves the pointer near a corner with an unverified position.
        """
        self._probed_at = time.time()
        await hid_client.call("mouse_stream", dx=-127, dy=127, n=HOME_REPORTS, interval=INTERVAL)
        await asyncio.sleep(0.5)
        g0 = gray(await self._frame_after(time.time()))
        await hid_client.call("mouse_stream", dx=16, dy=-16, n=3, interval=INTERVAL)  # short: pointer speeds differ 3x
        await asyncio.sleep(0.5)
        g1 = gray(await self._frame_after(time.time()))
        self._set_pos(self.pos or (0, 0), verified=False)
        h, w = g0.shape
        # The disc that was sitting in a corner tells which corner the raw push ends in.
        best = None
        for x, y, _ in moved_discs(g0, g1, disc=self._disc()):
            ex, ey = min(x, w - x), min(y, h - y)
            if max(ex, ey) < 0.12 * min(h, w) and (best is None or ex + ey < best[0]):
                best = (ex + ey, x > w / 2, y > h / 2)
        if best is None:
            return False  # no disc seen in a corner (no pointer, or the screen is animating): keep what we have
        rot = {(False, True): 0, (False, False): 90, (True, False): 180, (True, True): 270}[best[1:]]
        if rot == self.rot:
            return False
        log.warning("pointer axes are rotated %d degrees (was %d): the phone's orientation changed", rot, self.rot)
        self.rot = rot
        return True

    # ---------------------------------------------------------------- moves
    async def home(self) -> None:
        await self._stream(-127, 127, HOME_REPORTS)
        left, _, _, bottom = self.bounds()
        self._set_pos((left, bottom), verified=True)

    def _set_pos(self, p: tuple, verified: bool) -> None:
        self.pos = p
        self.pos_time = time.time() if verified else 0.0

    def trusted_position(self) -> bool:
        """Is `pos` a recently verified position we can move relative to?"""
        return (self.keep_position and self.pos is not None
                and 0 < time.time() - self.pos_time < KEEP_POS_S)

    async def _frame_after(self, t: float):
        """The first frame that can show what the pointer did at time t."""
        fr, was_fresh = await fresh_frame(t + FRAME_LAG, timeout=FRAME_WAIT)
        if not was_fresh:
            raise PointerUnverified("No fresh frame arrived after pointer input; no button input was sent")
        return fr

    def learn(self, planned: tuple, actual: tuple, scale: float = 1.0) -> dict | None:
        """Nudge the per-axis factors towards what a verified move actually travelled.

        Returns {axis: factor applied} or None when the move was too short to
        be informative or the ratio is absurd (a mis-detected disc).
        """
        applied = {}
        for axis, p, a in (("x", planned[0], actual[0]), ("y", planned[1], actual[1])):
            if abs(p) < 120 * scale or GAIN_EMA <= 0:
                continue
            r = a / p
            if not 0.7 < r < 1.4 or abs(r - 1) < 0.004:
                continue
            f = 1 + GAIN_EMA * (r - 1)
            name = f"{axis}_factor"
            setattr(self.cal, name, round(getattr(self.cal, name) * f, 4))
            applied[axis] = f
        if not applied:
            return None
        self._learned += 1
        log.info("pointer gains learned: %s -> x_factor %.3f y_factor %.3f",
                 applied, self.cal.x_factor, self.cal.y_factor)
        if time.time() - self._last_save > GAIN_SAVE_INTERVAL:
            try:
                self.cal.save(self._cal_file)
                self._cal_mtime = self._file_mtime()
                self._last_save = time.time()
            except OSError as e:
                log.warning("could not save calibration: %s", e)
        return applied

    def plan(self, dist: float, scale: float, axis: str = "y") -> list:
        """[(step, n_reports)] covering `dist` px (>= 0), coarse to fine."""
        out = []
        factor = self.cal.x_factor if axis == "x" else self.cal.y_factor
        for i, s in enumerate(STEPS):
            g = self.cal.gains[str(s)] * scale * factor
            n = round(dist / g) if i == len(STEPS) - 1 else int(dist // g)
            if n > 0:
                out.append((s, n))
                dist -= n * g
        return out

    async def move_by(self, dx: float, dy: float, fling: bool = False, *, duration: float | None = None) -> int:
        """Move in calibrated screen pixels and return how many reports went out. A fling ends with the fastest reports.

        A learned drag uses the same calibrated report intervals. Space its
        batches over the previous duration and release immediately after the
        last reports. A slow link cannot be made faster than the calibration.
        """
        started = time.monotonic()
        scale = self._scale()
        batches = []
        for axis, delta in (("x", dx), ("y", dy)):
            if abs(delta) < .2:
                continue
            plan = self.plan(abs(delta), scale, axis)
            for step, count in reversed(plan) if fling else plan:
                signed = step if delta > 0 else -step
                batches.append((signed if axis == "x" else 0, signed if axis == "y" else 0, count))
        reports = sum(count for _, _, count in batches)
        if duration is not None and len(batches) == 1 and reports > 1:
            # Leave a moving final batch at release on a one-speed gesture too.
            sx, sy, count = batches[0]
            first = count // 2
            batches = [(sx, sy, first), (sx, sy, count - first)]
        remaining = reports
        for sx, sy, count in batches:
            if duration is not None and remaining < reports:
                # Preserve report rate inside each batch. Put transport slack
                # between batches, never after the fling's final movement.
                nominal = remaining * INTERVAL
                budget = duration - (time.monotonic() - started)
                slack = max(0, budget - nominal)
                if slack:
                    await asyncio.sleep(slack * count / remaining)
            await self._stream(sx, sy, count)
            remaining -= count
        if self.pos:
            self.pos = (self.pos[0] + dx, self.pos[1] + dy)
        return reports

    async def stop(self, sx: int, sy: int, reports: int) -> int:
        """Show iOS that a held drag of `reports` reports has stopped: STOP_COUNTS 1-count reports along (sx, sy),
        the drag's direction, the first written once the link has delivered the drag (STOP_COUNT_AFTER) and each
        next one STOP_COUNT_GAP later, so the phone gets them one at a time. Returns the reports still on their
        way, for `release_pause`."""
        await asyncio.sleep(link_wait(reports) + STOP_COUNT_AFTER)
        for count in range(STOP_COUNTS):
            if count:
                await asyncio.sleep(STOP_COUNT_GAP)
            await self._stream(sx, sy, 1)
        return 1

    def bounds(self) -> tuple:
        """(left, top, right, bottom) the pointer centre can reach, in px of the CURRENT frame.

        iOS keeps the centre a fixed margin inside each screen edge. The margins come from the calibration
        and are applied to the real frame size, so a phone with a different aspect ratio or orientation still works.
        """
        c, fr = self.cal, latest_frame()
        sc = min(fr.width, fr.height) / min(c.width, c.height)
        return (c.origin_x * sc, c.min_y * sc,
                fr.width - (c.width - c.max_x) * sc, fr.height - (c.height - c.origin_y) * sc)

    def reachable(self, x: float, y: float, scale: float = 1.0) -> tuple:
        left, top, right, bottom = self.bounds()
        return (min(max(x, left), right), min(max(y, top), bottom))

    async def move_to(self, x: float, y: float, verify: bool = True, _retry: bool = True) -> PointerResult:
        """Put the pointer on (x, y) and confirm it is there.

        Two methods. The fast one plans the whole move from the calibrated speed and checks near the target;
        it needs a pointer whose travel is predictable. Where it is not (a high tracking speed makes travel
        vary by 20-30% from one move to the next), the step-by-step method takes over: move, find the pointer
        anywhere on the screen, correct, repeat. A phone that needs it twice in a row uses it from the start.
        """
        first_use = await self.ensure_calibrated()
        self._note_frame()
        if not verify or not _retry:
            return await self._move_fast(x, y, verify, _retry)
        if self._servo_first:
            res = await self._servo(x, y)
        else:
            res = await self._move_fast(x, y, True, True)
            if not res.confirmed and NO_POINTER_NOTE not in res.notes:
                again = await self._servo(x, y)
                again.notes = res.notes + ["positioned step by step instead"] + again.notes
                res = again
                self._fast_failed += 1
                if res.confirmed and self._fast_failed >= 2:
                    log.warning("the planned moves keep missing on this phone: using step-by-step positioning")
                    self._servo_first = True
            else:
                self._fast_failed = 0
        if first_use:
            res.notes.insert(0, first_use)
        self._score(res)
        return res

    def _note_frame(self) -> None:
        """The picture changed size since the last verified move: the screen was turned (or mirrors at another
        resolution). The remembered position is in the old picture's pixels, so the next move homes first, and the
        check of the pointer's axes may run at once."""
        fr = latest_frame()
        size = (fr.width, fr.height)
        if self._frame_was is not None and size != self._frame_was:
            log.info("the screen is now %dx%d (was %dx%d): the pointer is homed again before its next move",
                     *size, *self._frame_was)
            self._set_pos(self.pos, verified=False)
            self._probed_at = 0.0
        self._frame_was = size

    def _score(self, res: PointerResult) -> None:
        """Count a verified move for or against the calibration, and say when the pointer was not found.

        The counts are saved with the calibration: at once when they change whether it is trusted, otherwise
        every SCORE_SAVE_INTERVAL at most."""
        found = res.confirmed and res.measured is not None
        cal, fr = self.cal, latest_frame()
        if not found:
            log.info("pointer not found where the move ended: screen %dx%d, calibration measured on %dx%d, axes "
                     "turned %d, verified moves %d, not found %d: %s", fr.width, fr.height, cal.width, cal.height,
                     self.rot, cal.hits, cal.misses, "; ".join(res.notes).replace("'", ""))
        if NO_POINTER_NOTE in res.notes:
            return  # no pointer on the screen at all: no calibration answers for that
        was = cal.trusted()
        if found:
            cal.hits += 1
        else:
            cal.misses += 1
        if cal.hits + cal.misses > SCORE_WINDOW:
            cal.hits, cal.misses = cal.hits // 2, cal.misses // 2
        if cal.trusted() != was:
            log.warning("pointer calibration %s: verified moves %d, not found %d",
                        "is trusted and is kept when the screen turns" if not was else "is no longer trusted",
                        cal.hits, cal.misses)
        if cal.trusted() != was or time.time() - self._last_save > SCORE_SAVE_INTERVAL:
            try:
                cal.save(self._cal_file)
                self._cal_mtime = self._file_mtime()
                self._last_save = time.time()
            except OSError as e:
                log.warning("could not save calibration: %s", e)

    def _find_pointer(self, ref, ref_pos: tuple, cur, expected: tuple, radius: float) -> tuple | None:
        """The pointer's position in frame `cur`, given a frame `ref` in which it was at ref_pos.

        Their difference shows the disc twice. Take the disc-like change that is not at ref_pos and is nearest
        to where the move should have ended (within `radius`).
        """
        disc = self._disc()
        best = None
        for x, y, _ in moved_discs(ref, cur, min_score=6.0, n=5, disc=disc):
            if (x - ref_pos[0]) ** 2 + (y - ref_pos[1]) ** 2 < (1.5 * disc) ** 2:
                continue
            d = ((x - expected[0]) ** 2 + (y - expected[1]) ** 2) ** 0.5
            if d <= radius and (best is None or d < best[0]):
                best = (d, float(x), float(y))
        return None if best is None else best[1:]

    async def _servo(self, x: float, y: float) -> PointerResult:
        """Step-by-step positioning: works with any pointer speed, at the cost of a few extra frames."""
        sc = self._unit()
        disc = self._disc()
        tx, ty = self.reachable(x, y, sc)
        clamped = abs(tx - x) > 0.5 or abs(ty - y) > 0.5
        res = PointerResult(target=(tx, ty), measured=None, error=None, confirmed=False, clamped=clamped)
        await self.home()
        await asyncio.sleep(0.3)
        ref = gray(await self._frame_after(time.time()))
        ref_pos = pos = self.pos
        if (tx - pos[0]) ** 2 + (ty - pos[1]) ** 2 < (4 * disc) ** 2:
            # The target is next to the parking corner: park somewhere else, or the two discs would overlap.
            await self.move_by(0, -min(0.3 * ref.shape[0], 12 * disc))
            await asyncio.sleep(0.3)
            staged = gray(await self._frame_after(time.time()))
            seen = self._find_pointer(ref, ref_pos, staged, (pos[0], pos[1] - 8 * disc), 14 * disc)
            if seen is None:
                res.notes.append("could not see the pointer to verify; position is open-loop")
                self._set_pos((tx, ty), verified=False)
                return res
            ref, ref_pos, pos = staged, seen, seen
            # (the old disc at the corner is in neither `staged` nor later frames, so it does not show up)
        moves = 0
        for i in range(6):
            dx, dy = tx - pos[0], ty - pos[1]
            if max(abs(dx), abs(dy)) <= TOLERANCE_PX * sc and i > 0:
                break
            moves += 1
            await self.move_by(dx, dy)
            await asyncio.sleep(0.12)
            cur = gray(await self._frame_after(time.time()))
            reach = 0.6 * (dx * dx + dy * dy) ** 0.5 + 3 * disc
            seen = self._find_pointer(ref, ref_pos, cur, (tx, ty), reach)
            if seen is None:
                res.notes.append("could not see the pointer to verify; position is open-loop")
                self._set_pos((tx, ty), verified=False)
                return res
            if i == 0:
                self.learn((dx, dy), (seen[0] - pos[0], seen[1] - pos[1]), sc)
            pos = seen
        err = (pos[0] - tx, pos[1] - ty)
        if moves > 1:
            res.notes.append(f"{moves} steps" if max(abs(err[0]), abs(err[1])) <= TOLERANCE_PX * sc
                             else f"{moves} steps, still off")
        res.measured, res.error = pos, err
        res.confirmed = max(abs(err[0]), abs(err[1])) <= 3 * TOLERANCE_PX * sc
        self._set_pos(pos, verified=res.confirmed)
        return res

    async def _move_fast(self, x: float, y: float, verify: bool = True, _retry: bool = True) -> PointerResult:
        """Plan the whole move from the calibrated speed; verify near the target and correct once.

        Starts from the last verified position when it is recent (no homing),
        otherwise homes to the corner first. If verification cannot find the
        disc where a relative move should have put it, the move is redone from
        the corner once.
        """
        sc = self._unit()  # for the pixel constants below (the gains are scaled inside move_by)
        tx, ty = self.reachable(x, y, sc)
        clamped = abs(tx - x) > 0.5 or abs(ty - y) > 0.5
        res = PointerResult(target=(tx, ty), measured=None, error=None, confirmed=False, clamped=clamped)
        if clamped:
            res.notes.append(f"requested ({x:.0f},{y:.0f}) is outside the pointer's reachable area; "
                             f"moved to ({tx:.0f},{ty:.0f})")
        relative = self.trusted_position()
        if not relative:
            await self.home()
        ox, oy = self.pos
        if not verify:
            await self.move_by(tx - ox, ty - oy)
            self._set_pos((tx, ty), verified=False)  # open-loop: next move homes first
            return res

        # Approach horizontally over a short final move so the disc shows up as
        # the difference between two frames.
        disc = self._disc()
        d = max(APPROACH_PX * sc, 1.7 * disc)  # the before/after discs must not overlap
        near = round(max(70 * sc, 1.5 * disc))
        sign = 1 if tx - d >= ox else -1
        ax = tx - sign * d
        await self.move_by(ax - ox, ty - oy)
        f0 = await self._frame_after(time.time())
        await self.move_by(sign * d, 0)
        f1 = await self._frame_after(time.time())
        g0, g1 = gray(f0), gray(f1)
        a, b = pointer_pair(g0, g1, (ax, ty), (tx, ty), window=near, disc=disc)
        if b is None:
            a, b = pointer_pair(g0, g1, (ax, ty), (tx, ty), window=round(max(WIDE_WINDOW * sc, 3 * disc)), disc=disc)
            if b is not None:
                res.notes.append("pointer was far from where it was expected")
        if b is None and changed_fraction(g0, g1, thr=12) > 0.0:
            pan = changed_fraction(g0, g1, thr=25)
            if pan >= 0.55:
                log.warning("Unpressed pointer move shifted %d%% of the screen; iOS Accessibility Zoom viewport panning may be active",
                            round(pan * 100))
            # Something besides the pointer may be moving (an animated sky, a video), which hides the pointer in a
            # single before/after pair. Repeat the same short move and keep only what changed the same way twice.
            await self.move_by(-sign * d, 0)
            g2 = gray(await self._frame_after(time.time()))
            await self.move_by(sign * d, 0)
            g3 = gray(await self._frame_after(time.time()))
            a, b = pointer_pair(g0, g1, (ax, ty), (tx, ty), window=round(max(WIDE_WINDOW * sc, 3 * disc)), disc=disc,
                                again=(g2, g3))
            if b is not None:
                err = (b[0] - tx, b[1] - ty)
                if max(abs(err[0]), abs(err[1])) > 3 * TOLERANCE_PX * sc:
                    # A correction would need the same repeated check; leave it unverified (no button input).
                    res.notes.append("found the pointer over a moving background, but too far from the target")
                    self._set_pos((tx, ty), verified=False)
                    return res
                res.notes.append("found the pointer over a moving background")
                self._unverified = 0
                res.measured, res.error, res.confirmed = b, err, True
                self._set_pos(b, verified=True)
                return res
        if b is None and _retry and time.time() - self._probed_at > PROBE_INTERVAL:
            # Not where it should be. The usual reason is that the phone was turned, which turns the pointer's
            # axes: check that (it also re-homes the pointer), then do the whole move again.
            turned = await self.detect_orientation()
            again = await self._move_fast(x, y, verify=True, _retry=False)
            again.notes = res.notes + (["the phone's orientation had changed; pointer axes re-detected"]
                                       if turned else ["re-homed"]) + again.notes
            return again
        if b is None and changed_fraction(g0, g1, thr=12) == 0.0 and self._scale() > 0:
            # Nothing at all changed between the two frames of a 40 px move: there is no pointer on screen.
            res.notes.append(NO_POINTER_NOTE)
            self._set_pos((tx, ty), verified=False)
            return res
        if b is None:
            if relative and _retry:
                # The pointer was probably not where we thought: start over from the corner.
                res.notes.append("re-homed")
                self._set_pos(self.pos, verified=False)
                again = await self._move_fast(x, y, verify=True, _retry=False)
                again.notes = res.notes + again.notes
                return again
            self._unverified += 1
            res.notes.append("could not see the pointer to verify; position is open-loop")
            self._set_pos((tx, ty), verified=False)
            return res
        self._unverified = 0
        self.learn((tx - ox, ty - oy), (b[0] - ox, b[1] - oy), sc)
        err = (b[0] - tx, b[1] - ty)
        if TOLERANCE_PX * sc < max(abs(err[0]), abs(err[1])) < max(WIDE_WINDOW * sc, 3 * disc):
            await self.move_by(-err[0], -err[1])
            f2 = await self._frame_after(time.time())
            # Compare with the approach frame (disc ~40 px away), not f1: a small
            # correction leaves the two discs overlapping and unseparable in f1 vs f2.
            _, b2 = pointer_pair(g0, gray(f2), a or (ax, ty), (tx, ty), window=near, disc=disc)
            if b2 is not None:
                b = b2
                err = (b[0] - tx, b[1] - ty)
                res.notes.append("corrected once")
                if max(abs(err[0]), abs(err[1])) > 2 * TOLERANCE_PX * sc:
                    # Short corrective moves are the least predictable ones (worst on a fast pointer): one more.
                    await self.move_by(-err[0], -err[1])
                    f3 = await self._frame_after(time.time())
                    _, b3 = pointer_pair(g0, gray(f3), a or (ax, ty), (tx, ty), window=near, disc=disc)
                    if b3 is not None:
                        b = b3
                        err = (b[0] - tx, b[1] - ty)
                        res.notes[-1] = "corrected twice"
            elif _retry and time.time() - self._probed_at > PROBE_INTERVAL:
                # A correction that does not show up where it should can mean the pointer's axes are turned the
                # other way round (phone upside down): then the correction went the wrong way. Check and redo.
                turned = await self.detect_orientation()
                again = await self._move_fast(x, y, verify=True, _retry=False)
                again.notes = res.notes + (["the phone's orientation had changed; pointer axes re-detected"]
                                           if turned else ["re-homed"]) + again.notes
                return again
            else:
                # The correction was sent but could not be seen: the pointer is probably on target,
                # but report it as unverified and do not trust the position for relative moves.
                res.notes.append("corrected once (not re-verified; probably on target)")
                res.measured, res.error, res.confirmed = None, None, False
                self._set_pos((tx, ty), verified=False)
                return res
        res.measured, res.error = b, err
        res.confirmed = max(abs(err[0]), abs(err[1])) <= 3 * TOLERANCE_PX * sc
        self._set_pos(b, verified=res.confirmed)
        return res

    # ---------------------------------------------------------- calibration
    async def _measure(self, axis: str, sign: int, step: int, n: int) -> float | None:
        """Send n reports of `step` counts along one axis; return px travelled (None if not seen), and go back."""
        await asyncio.sleep(0.45)
        g0 = gray(await self._frame_after(time.time()))
        sx, sy = (sign * step, 0) if axis == "x" else (0, sign * step)
        await self._stream(sx, sy, n)
        await asyncio.sleep(0.45)
        g1 = gray(await self._frame_after(time.time()))
        await self._stream(-sx, -sy, n)
        disc = self._measuring_disc or self._disc()
        d = moved_discs(g0, g1, disc=disc)
        if len(d) < 2:
            return None
        along, across = (0, 1) if axis == "x" else (1, 0)
        travel = abs(d[0][along] - d[1][along])
        # A long run wanders a little off its line (test iPhone: 26 px over 782 px along the bottom edge).
        if abs(d[0][across] - d[1][across]) > max(disc * 0.5, 0.05 * travel) or travel < disc * 1.2:
            return None  # not one disc moving along this axis (or too short to separate the two discs)
        return travel

    async def _corner_probe(self) -> tuple | None:
        """Push the pointer into the bottom-left corner, then take 4 diagonal steps away from it.

        Returns ((corner_x, corner_y), (far_x, far_y)): where the pointer's centre stops in the corner, and
        where 4 reports of 16 counts on both axes took it (a first, rough idea of this phone's pointer speed).
        Only the bottom-left corner is ever pushed into: the top corners open Notification/Control Center.
        """
        await self._stream(-127, 127, HOME_REPORTS)
        await asyncio.sleep(0.45)
        g0 = gray(await self._frame_after(time.time()))
        await self._stream(16, -16, 4)
        await asyncio.sleep(0.45)
        g1 = gray(await self._frame_after(time.time()))
        d = moved_discs(g0, g1, disc=self._measuring_disc)
        if len(d) < 2:
            return None
        h = g0.shape[0]
        # The far disc stands alone on the screen: measure how big this phone's pointer is.
        f = d[0] if (d[0][0] ** 2 + (d[0][1] - h) ** 2) > (d[1][0] ** 2 + (d[1][1] - h) ** 2) else d[1]
        self._measuring_disc = disc_diameter(g0, g1, f[0], f[1], 0.12 * min(g0.shape))
        near = min(d, key=lambda q: q[0] ** 2 + (q[1] - h) ** 2)
        far = d[0] if d[1] is near else d[1]
        if far[0] <= near[0] or far[1] >= near[1]:
            return None  # not "one disc that moved up and to the right"
        return (float(near[0]), float(near[1])), (float(far[0]), float(far[1]))

    async def _gain(self, axis: str, step: int, guess: float, room: float) -> float | None:
        """px per report for one step size, from a few runs that each cross a good part of the screen.

        Short bursts are not representative (the first reports of a run travel further on a fast pointer), so
        every run is at least 4 reports and sized from the best estimate so far; the median is returned.
        Starts and ends at the same place.
        """
        sign, est, vals = (1 if axis == "x" else -1), guess, []
        for frac in (0.3, 0.5, 0.4):
            n = max(4, min(300, round(frac * room / max(est, 1e-6))))
            t = await self._measure(axis, sign, step, n)
            if t and t < 0.9 * room:  # further, and it ran into the far edge: that measured the screen
                vals.append(t / n)
                est = t / n
            elif not vals:
                est = est * 1.8  # not seen, or stopped by the far edge: assume a faster pointer
        if not vals:
            return None
        vals.sort()
        return vals[len(vals) // 2]

    async def calibrate(self) -> dict:
        """Measure this phone's pointer: speed per step size, both axes, and the reachable area. Saves it.

        Works for any pointer tracking speed (phones differ by 3x and more). Needs AssistiveTouch on and a
        screen that is not animating. Moves the pointer for ~20 s, never clicks, never pushes into a top corner.
        """
        fr = latest_frame()
        w, h = fr.width, fr.height
        phone = attached_phone()
        _ = self.cal  # make sure the state belongs to the phone that is attached
        cal = Calibration.generic(w, h, phone or "")
        cal.gains, cal.created, cal.measured = {}, time.time(), True
        await self.detect_orientation()
        self._measuring_disc = None
        short = min(w, h)
        probe = await self._corner_probe() or await self._corner_probe()
        if probe and self._measuring_disc and abs(self._measuring_disc / (DISC_FRAME_PX * short / 498) - 1) > 0.25:
            probe = await self._corner_probe() or probe  # again, now looking for a disc of the right size
        if probe is None:
            raise CalibrationFailed("the pointer was not seen moving. Is AssistiveTouch on (Settings > "
                                    "Accessibility > Touch), the phone unlocked, on a still screen, and is this "
                                    "the phone that is connected over Bluetooth?")
        (cx, cy), (fx, fy) = probe
        if self._measuring_disc:
            cal.disc = round(float(self._measuring_disc), 1)
        if cx < 0.12 * short and cy > h - 0.12 * short:
            # The margins are the same on opposite edges, so the bottom-left stop gives the whole reachable area.
            cal.origin_x, cal.origin_y, cal.max_x, cal.min_y = cx, cy, w - cx, h - cy
        rough_x, rough_y = (fx - cx) / 4, (cy - fy) / 4
        room_x, room_y = cal.max_x - cal.origin_x, cal.origin_y - cal.min_y
        # Measure from near the bottom-left corner, a little above the dock / home indicator.
        await self._stream(-127, 127, HOME_REPORTS)
        lift = max(1, min(4, round(0.06 * h / rough_y)))
        await self._stream(0, -16, lift)
        room_y -= lift * rough_y
        gx = await self._gain("x", 16, rough_x, room_x)
        gy = await self._gain("y", 16, rough_y, room_y)
        # A fast pointer crosses the short side in fewer than the 4 reports a run needs (test iPhone, LE): that
        # side has no measurement, so it takes the other side's speed (iOS moves the pointer alike both ways).
        gx, gy = gx or gy or rough_x, gy or gx or rough_y
        gains = {"16": gx}
        # Each finer step is guessed from the one before it, and keeps that guess when it cannot be seen (on a Home
        # screen a 1-count run ends over a dock icon, whose hover highlight hides the pointer). The guess also sizes
        # the runs, so where they end: 16/6.0 put a test phone's first 4-count run on a dock icon, 16/7.3 did not.
        # ponytail: 4.65 from one iPhone over LE (53.2 / 11.4 px per report); re-measure on more phones.
        for step, coarser, ratio in ((4, "16", 7.3), (1, "4", 4.65)):
            guess = gains[coarser] / ratio
            g = await self._gain("x", step, guess, room_x)
            gains[str(step)] = g if g else guess
        cal.gains = {k: round(float(v), 4) for k, v in gains.items()}
        cal.y_factor = round(float(gy / gx), 4)
        if not (0.5 < cal.y_factor < 2.0 and 1.5 < gains["16"] / gains["4"] < 40 and 1.5 < gains["4"] / gains["1"] < 40):
            raise CalibrationFailed(f"implausible measurements {cal.gains} y_factor {cal.y_factor}; "
                                    "keep the screen still and retry")
        self._phone, self._cal_file = phone, cal_path(phone)
        cal.save(self._cal_file)
        self._cal_mtime = self._file_mtime()
        self._cal, self._unverified, self._measuring_disc = cal, 0, None
        self._set_pos(self.pos or (0, 0), verified=False)
        log.info("pointer calibrated for phone %s %dx%d: gains %s y_factor %.3f reachable x %.0f-%.0f y %.0f-%.0f",
                 phone, w, h, cal.gains, cal.y_factor, cal.origin_x, cal.max_x, cal.min_y, cal.origin_y)
        return asdict(cal)

    # -------------------------------------------------------------- actions
    @staticmethod
    def _require_pressable(res: PointerResult) -> None:
        if not res.confirmed or res.measured is None or res.clamped:
            why = "; ".join(res.notes)
            raise PointerUnverified("Pointer target was not verified exactly as requested; no button input was sent"
                                    + (f" ({why})" if why else ""))

    async def tap(self, x: float, y: float, hold: float = 0.06, verify: bool = True) -> PointerResult:
        if not verify:
            raise PointerUnverified("Button input requires pointer verification")
        res = await self.move_to(x, y, verify=verify)
        self._require_pressable(res)
        await asyncio.sleep(0.05)
        await hid_client.call("mouse_click", mask=1, hold=hold)
        return res

    def status(self) -> dict:
        return {"position": None if self.pos is None else [round(self.pos[0]), round(self.pos[1])],
                "position_trusted": self.trusted_position(), "gain16": self.cal.gains["16"],
                "x_factor": self.cal.x_factor, "y_factor": self.cal.y_factor,
                "gain_updates": self._learned, "keep_position": self.keep_position,
                "axes_rotation": self.rot, "step_by_step": self._servo_first, "pointer_disc_px": round(self._disc()), "phone": self._phone, "calibrated_for_this_phone": self.cal.measured,
                "calibration_frame": [self.cal.width, self.cal.height],
                "reachable": [round(self.cal.origin_x), round(self.cal.min_y), round(self.cal.max_x),
                              round(self.cal.origin_y)]}

    async def double_tap(self, x: float, y: float, verify: bool = True) -> PointerResult:
        if not verify:
            raise PointerUnverified("Button input requires pointer verification")
        res = await self.move_to(x, y, verify=verify)
        self._require_pressable(res)
        for _ in range(2):
            await hid_client.call("mouse_click", mask=1, hold=0.04)
            await asyncio.sleep(0.06)
        return res

    async def long_press(self, x: float, y: float, seconds: float = 1.0, verify: bool = True) -> PointerResult:
        if not verify:
            raise PointerUnverified("Button input requires pointer verification")
        res = await self.move_to(x, y, verify=verify)
        self._require_pressable(res)
        await asyncio.sleep(0.05)
        await hid_client.call("mouse_button", mask=1, down=True)
        try:
            await asyncio.sleep(seconds)
        finally:
            await hid_client.call("mouse_button", mask=1, down=False)
        return res

    async def drag(self, x1: float, y1: float, x2: float, y2: float,
                   fling: bool = False, verify: bool = True, *, hold_seconds: float = .18,
                   duration: float | None = None, stop: bool = False) -> PointerResult:
        """Press at (x1,y1), move to (x2,y2) holding the button, release.

        With fling=False the pointer stops and pauses before release, and with
        `stop` it also shows iOS the stop (`Pointer.stop`), so the content stays
        where it was dragged. With fling=True it releases while moving (a real swipe).
        """
        if not verify:
            raise PointerUnverified("Button input requires pointer verification")
        res = await self.move_to(x1, y1, verify=verify)
        self._require_pressable(res)
        sc = self._scale()
        await asyncio.sleep(0.05)
        await hid_client.call("mouse_button", mask=1, down=True)
        try:
            pressed = time.monotonic()
            await asyncio.sleep(hold_seconds)
            ex, ey = self.reachable(x2, y2, sc)
            moving = time.monotonic()
            pacing = {'duration': duration} if duration is not None else {}
            dx, dy = ex - self.pos[0], ey - self.pos[1]
            reports = await self.move_by(dx, dy, fling=fling, **pacing)
            res.hold_seconds = moving - pressed
            res.drag_seconds = time.monotonic() - moving
            if not fling:
                if stop and reports:  # along the drag's longer axis
                    along = (1 if dx > 0 else -1, 0) if abs(dx) > abs(dy) else (0, 1 if dy > 0 else -1)
                    reports = await self.stop(*along, reports)
                await asyncio.sleep(release_pause(reports))
        finally:
            await hid_client.call("mouse_button", mask=1, down=False)
        self._set_pos(self.pos, verified=False)  # a drag's end point is never verified
        return res

    async def move_path(self, points: list[tuple[float, float]] | tuple[tuple[float, float], ...],
                        *, step_px: float | None = None) -> int:
        """Move through an ordered sequence of screen points using calibrated axis-at-a-time steps.

        Long diagonal segments are subdivided into a fine staircase so a diagonal or curve follows the
        requested path rather than taking one large L-shaped bend. Axis-aligned segments stay unsplit.
        Returns the total number of HID reports written.
        """
        if len(points) < 2:
            return 0
        max_step = (DRAG_STEP_PX * self._unit()) if step_px is None else step_px
        reports = 0
        cur_x, cur_y = float(points[0][0]), float(points[0][1])
        for raw_x, raw_y in points[1:]:
            end_x, end_y = float(raw_x), float(raw_y)
            seg_dx, seg_dy = end_x - cur_x, end_y - cur_y
            if abs(seg_dx) < 0.2 and abs(seg_dy) < 0.2:
                continue
            if abs(seg_dx) >= 0.2 and abs(seg_dy) >= 0.2 and max_step > 0:
                pieces = max(1, math.ceil(max(abs(seg_dx), abs(seg_dy)) / max_step))
            else:
                pieces = 1
            start_x, start_y = cur_x, cur_y
            for index in range(1, pieces + 1):
                target_x = start_x + seg_dx * (index / pieces)
                target_y = start_y + seg_dy * (index / pieces)
                reports += await self.move_by(target_x - cur_x, target_y - cur_y, fling=False)
                cur_x, cur_y = target_x, target_y
        return reports

    async def drag_path(self, points: list[tuple[float, float]] | tuple[tuple[float, float], ...],
                        verify: bool = True, *, hold_seconds: float = .18,
                        step_px: float | None = None) -> PointerResult:
        """Press at points[0], move through each subsequent point holding the button, pause and release."""
        if not verify:
            raise PointerUnverified("Button input requires pointer verification")
        if len(points) < 2:
            raise ValueError("drag_path requires at least two points")
        x0, y0 = points[0]
        res = await self.move_to(x0, y0, verify=verify)
        self._require_pressable(res)
        sc = self._scale()
        await asyncio.sleep(0.05)
        await hid_client.call("mouse_button", mask=1, down=True)
        try:
            pressed = time.monotonic()
            await asyncio.sleep(hold_seconds)
            moving = time.monotonic()
            path = [(self.pos[0], self.pos[1]), *(self.reachable(x, y, sc) for x, y in points[1:])]
            reports = await self.move_path(path, step_px=step_px)
            res.hold_seconds = moving - pressed
            res.drag_seconds = time.monotonic() - moving
            await asyncio.sleep(release_pause(reports))
        finally:
            await hid_client.call("mouse_button", mask=1, down=False)
        self._set_pos(self.pos, verified=False)  # a drag's end point is never verified
        return res
