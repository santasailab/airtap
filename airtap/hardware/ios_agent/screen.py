"""Read the iPhone's screen: latest mirrored frame as PNG/JPEG plus pixel size."""
import asyncio
import glob
import io
import json
import os
import time
from dataclasses import dataclass

from PIL import Image

from . import paths
from .mirror_daemon import CAPTURE_REQUEST, FRAME_DIR, STATE_FILE, UNANSWERED_VERDICT
from .identity import StaleCapture


PLANNED_RESTART_WAIT = 12.0  # s to wait for a deliberate capture restart before reporting "not mirroring"
MAX_FRAME_AGE = 2.0
# ponytail: a guess (usbmuxd restart, two trust checks, qvh start); measure on hardware and lower it.
CAPTURE_START_WAIT = 30.0
CAPTURE_RETOUCH_INTERVAL = 1.0


def _touch_capture_request(path: str) -> None:
    with open(path, "a"):
        pass
    os.utime(path)


def request_capture(wait: float = CAPTURE_START_WAIT, check=None) -> None:
    """Ask for the USB capture (see mirror_daemon.CAPTURE_REQUEST) and wait at most `wait` seconds while it starts.

    Never raises for the capture itself: the capture check that follows reports one that did not start. `check`
    runs while waiting, so an ended permission stops the wait."""
    path = os.path.join(paths.RUN_DIR, CAPTURE_REQUEST + str(os.getuid()))
    try:
        _touch_capture_request(path)
    except OSError:
        return
    now = time.monotonic()
    deadline = now + wait
    last_touch = now
    while time.monotonic() < deadline:
        capture = mirror_state().get("capture")
        if capture not in ("paused", "starting"):
            break
        if check is not None:
            check()
        now = time.monotonic()
        # Re-touch while paused or periodically while starting so a clock step, startup probe,
        # or brief USB re-enumeration that bumped absent_at cannot deadlock the wait in "paused".
        if capture == "paused" or now - last_touch >= CAPTURE_RETOUCH_INTERVAL:
            try:
                _touch_capture_request(path)
            except OSError:
                return
            last_touch = now
        time.sleep(0.2)


def release_capture() -> None:
    """Take back this user's ask, so video stops now and not CAPTURE_LINGER seconds on. Another user's ask stands
    (the file is per uid): setup letting go never stops a task's video, and a task's close never stops setup's."""
    try:
        os.unlink(os.path.join(paths.RUN_DIR, CAPTURE_REQUEST + str(os.getuid())))
    except OSError:
        pass


class MirrorInactive(Exception):
    """The iPhone is not mirroring to the Pi (message says what to do)."""


class StaleFrame(MirrorInactive, StaleCapture):
    pass


@dataclass
class Frame:
    jpeg: bytes
    width: int
    height: int
    mtime: float

    def encode(self, fmt: str = "png") -> bytes:
        fmt = fmt.lower()
        if fmt in ("jpg", "jpeg"):
            return self.jpeg
        if fmt == "png":
            buf = io.BytesIO()
            Image.open(io.BytesIO(self.jpeg)).save(buf, "PNG")
            return buf.getvalue()
        raise ValueError("format must be 'png' or 'jpeg'")


def mirror_state() -> dict:
    """{'state': idle|connecting|mirroring|starting|down|unknown, 'client', 'since', ...}"""
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"state": "unknown", "detail": "mirror daemon is not running"}
    if time.time() - st.get("updated", 0) > 10:
        return {"state": "down", "detail": "mirror daemon stopped updating", **{k: st.get(k) for k in ("client",)}}
    return st


def capture_unanswered(st=None) -> bool:
    """The capture service exhausted its recovery attempts on the attached phone."""
    st = mirror_state() if st is None else st
    count = st.get("unanswered")
    return (st.get("backend") == "usb" and st.get("state") == "connecting"
            and type(count) is int and count >= UNANSWERED_VERDICT)


def _inactive_message(st: dict) -> str:
    s = st["state"]
    if st.get("backend") == "usb" and s in ("idle", "connecting"):
        return (f"USB screen capture is not active ({st.get('detail') or s}). Check the Lightning/USB cable is "
                "plugged into the Pi, the phone is unlocked and you tapped Trust.")
    if s == "idle":
        return ("Screen mirroring is not active. On the iPhone open Control Center > Screen Mirroring "
                "and choose 'Pi Agent'.")
    if s == "connecting":
        return "The iPhone is connecting to the Pi but video has not started yet; retry in a few seconds."
    if s in ("down", "unknown", "starting"):
        return f"The AirPlay receiver is not running ({st.get('detail', s)}). Check `iosctl status`."
    return f"Screen mirroring is not active (state: {s})."


def _newest_complete():
    files = sorted(glob.glob(os.path.join(FRAME_DIR, "f*.jpg")), reverse=True)
    for path in files[:4]:  # the newest may still be mid-write; fall back to the previous one
        try:
            data = open(path, "rb").read()
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if len(data) > 1000 and data.endswith(b"\xff\xd9"):
            w, h = Image.open(io.BytesIO(data)).size
            return Frame(data, w, h, mtime)
    return None


def latest_frame() -> Frame:
    """Newest complete frame. Raises MirrorInactive when the phone isn't mirroring."""
    st = mirror_state()
    deadline = time.time() + PLANNED_RESTART_WAIT
    while st["state"] != "mirroring" and st.get("planned_restart") and time.time() < deadline:
        time.sleep(0.25)  # the capture is being restarted on purpose; it is back within a few seconds
        st = mirror_state()
    if st["state"] != "mirroring":
        raise MirrorInactive(_inactive_message(st))
    fr = _newest_complete()
    if fr is None:
        raise MirrorInactive("Mirroring has started but no frame has arrived yet; retry in a moment.")
    if not -0.5 <= time.time() - fr.mtime <= MAX_FRAME_AGE:
        raise StaleFrame("The capture frame is stale; wait for live frames before continuing")
    return fr


async def fresh_frame(after: float, timeout: float = 2.0) -> tuple:
    """Wait for a frame newer than `after` (epoch seconds).

    Returns (frame, was_fresh). On a static screen the encoder may produce
    nothing new, so after `timeout` the latest frame is returned with
    was_fresh=False (the screen is unchanged).
    """
    deadline = time.time() + timeout
    while True:
        fr = latest_frame()
        if fr.mtime > after:
            return fr, True
        if time.time() >= deadline:
            return fr, False
        await asyncio.sleep(0.02)  # Notice new frames promptly without busy-waiting.


def screenshot(fmt: str = "png") -> tuple:
    """(image_bytes, (width, height)) of the current screen."""
    fr = latest_frame()
    return fr.encode(fmt), (fr.width, fr.height)
