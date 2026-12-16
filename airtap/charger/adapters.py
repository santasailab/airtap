"""The capture and input interfaces are independent of the HTTP protocol."""

import base64
import json
import struct
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol

# The furthest one scroll drags, as a share of the screen's height (up and down) or width (sideways). The drag runs
# through the middle of the screen, so up and down it starts 20% of the height from the top or the bottom: below most
# title and tab strips and above most bottom bars. Measured on a test iPhone (the Uber Eats order list and
# Settings > Apps, drags like the charger's own): asked for 50% of the height the list moved 0.98 times that (4 of 4),
# for 60% 0.93-0.94 times (26 of 28; one moved 0.81 times, one sent seconds after a restart did not move), and none
# of 46 scrolls of 25% to 70% glided on (too few to see it: in a later run 6 of 77 at 57% were flung, and the stop
# before release became three counts, pointer.STOP_COUNTS). At 70% the drag up starts 15% from the top: on Uber Eats that is its strip
# of tabs, and the list did not move, 2 of 2.
# Sideways reaches 65%, so a page turn can cross halfway. In a real calendar task (an iPhone 1206 px wide, Home
# Screen, drags of 29-30% of the width) 7 of 17 turned the page, though testing had turned 44 of 44 at 30% on a
# 1170 px test iPhone. Why is not known: a drag that short may sit at the point where a page turns,
# or turn only when iOS takes the release for a flick (pointer.py, 7 of 16 held releases). A page dragged past
# halfway settles on the next one either way. The task agent asks for 65% only to turn a page; a long drag across a
# list row would run its first swipe action. ponytail: 65% is not yet measured in testing; with the 0.93-0.98
# travel above it lands past 60%. Measure page turns at 65% before raising or lowering it.
SCROLL_MAX_UP_DOWN = 0.6
SCROLL_MAX_SIDEWAYS = 0.65


def scroll_distance(action: Dict[str, Any], width: float, height: float) -> float:
    """How far a scroll drags, in screenshot pixels: what was asked, up to the shares above."""
    if action["direction"] in ("up", "down"):
        return min(action["amount"], height * SCROLL_MAX_UP_DOWN)
    return min(action["amount"], width * SCROLL_MAX_SIDEWAYS)


# Which way the finger moves for each scroll direction: "down" shows what is further down, so the finger goes up.
SCROLL_FINGER = {"down": (0, -1), "up": (0, 1), "right": (-1, 0), "left": (1, 0)}


def scroll_path(action: Dict[str, Any], width: float, height: float):
    """Where a scroll's drag starts and ends, in screenshot pixels: through the middle of the screen, or from the
    action's `x` and `y` when it has them (`scroll-from`: dragging the AssistiveTouch menu button aside)."""
    dx, dy = SCROLL_FINGER[action["direction"]]
    distance = scroll_distance(action, width, height)
    if action.get("x") is None:
        x, y = width / 2 - dx * distance / 2, height / 2 - dy * distance / 2
    else:
        x, y = action["x"], action["y"]
    return x, y, x + dx * distance, y + dy * distance


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    image: Optional[bytes] = None
    mime_type: str = "image/png"
    text: Optional[str] = None
    # Local-only identity. It is not user context or sent to the model.
    attachment_id: Optional[str] = None
    # Local capture identity, used only to distinguish fresh recheck frames.
    # It is not included in the image content or sent as user/model context.
    source_timestamp: Optional[float] = None
    # Time from the opening gesture to this observed frame, for local unlock replay.
    unlock_wait_seconds: Optional[float] = None
    # Observed local swipe endpoints and elapsed times. Never included in Frame.content().
    unlock_gesture: Optional[Dict[str, Any]] = None

    def content(self) -> Dict[str, Any]:
        value: Dict[str, Any] = {"width": self.width, "height": self.height}
        if self.image is not None:
            value["image"] = {
                "mimeType": self.mime_type,
                "dataBase64": base64.b64encode(self.image).decode("ascii"),
            }
        if self.text is not None:
            value["text"] = self.text
        return value


class InputNotSent(RuntimeError):
    """The adapter stopped before sending any input that could change the phone."""


class UnlockEntryChanged(RuntimeError):
    """A fresh screen no longer shows the approved empty entry. No passcode was dispatched."""


class CaptureAdapter(Protocol):
    def capture(self) -> Frame:
        ...


class InputAdapter(Protocol):
    def execute(self, command: Dict[str, Any], observation: Dict[str, Any]) -> None:
        ...


class SimulatedPhone:
    """A visibly labeled grocery fixture. It never touches an actual phone."""

    def __init__(self) -> None:
        self.screen = "orders"
        self.cart_count = 0
        self.actions: List[Dict[str, Any]] = []

    def capture(self) -> Frame:
        descriptions = {
            "orders": "Recent orders: oat milk purchased on three weekly orders. Visible button 'View usual oat milk' occupies x=40..350, y=180..260; tap its center (195,220).",
            "product": "Usual oat milk product. Current cart is empty. Visible button 'Add one carton' occupies x=40..350, y=460..540; tap its center (195,500).",
            "cart": "Shopping cart: {} carton(s) of the usual oat milk. No order has been placed.".format(self.cart_count),
        }
        return Frame(390, 844, text="SIMULATED PHONE — {}\n{}".format(self.screen, descriptions[self.screen]))

    def execute(self, command: Dict[str, Any], observation: Dict[str, Any]) -> None:
        action = command["action"]
        if action["kind"] == "key" and action["key"] == "NOTIFICATION_CENTER":
            raise InputNotSent("Opening Notification Center requires an iPhone charger")
        self.actions.append(dict(action))
        if action["kind"] == "tap":
            if self.screen == "orders":
                self.screen = "product"
            elif self.screen == "product":
                self.cart_count += 1
                self.screen = "cart"
        elif action["kind"] == "key" and action["key"] == "HOME":
            self.screen = "orders"
        elif action["kind"] == "wait":
            time.sleep(action["milliseconds"] / 1000)


class FFmpegCapture:
    """Capture one full-resolution PNG frame from a configured Linux V4L2 device."""

    def __init__(self, device_path: str = "/dev/video0", executable: str = "ffmpeg", timeout: float = 15) -> None:
        self.device_path = device_path
        self.executable = executable
        self.timeout = timeout

    def capture(self) -> Frame:
        result = subprocess.run(
            [self.executable, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "v4l2",
             "-i", self.device_path, "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
            check=True, capture_output=True, timeout=self.timeout,
        )
        image = result.stdout
        if len(image) < 24 or image[:8] != b"\x89PNG\r\n\x1a\n" or image[12:16] != b"IHDR":
            raise RuntimeError("Capture did not produce a valid PNG header")
        width, height = struct.unpack(">II", image[16:24])
        if not 0 < width <= 16384 or not 0 < height <= 16384 or len(image) > 32 * 1024 * 1024:
            raise RuntimeError("Capture dimensions or image size exceed the supported limits")
        return Frame(width, height, image=image)


class CommandInput:
    """Bridge an operator-configured input program without executing model code."""

    def __init__(self, argv: List[str], timeout: float = 30) -> None:
        if not argv or any(not isinstance(part, str) or not part for part in argv):
            raise ValueError("Input command must be a nonempty JSON array of argument strings")
        self.argv = list(argv)
        self.timeout = timeout

    def execute(self, command: Dict[str, Any], observation: Dict[str, Any]) -> None:
        payload = {
            "protocolVersion": "1",
            "commandId": command["commandId"],
            "sessionId": command["sessionId"],
            "action": command["action"],
            "screen": {"width": observation["width"], "height": observation["height"]},
        }
        subprocess.run(
            self.argv, input=json.dumps(payload).encode("utf-8"), capture_output=True,
            check=True, timeout=self.timeout,
        )
