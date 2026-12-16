"""HID report descriptor and report builders.

One composite device with three top-level collections, distinguished by
report ID. iOS caches the descriptor at pairing time, so everything the
project will ever need (keyboard, mouse, consumer control) is declared now.

  ID 1  keyboard   : modifiers, reserved, 6 key slots      (8 bytes)
  ID 2  pointer    : buttons, x, y (uint16, 0..32767)      (5 bytes)
  ID 3  consumer   : one 16-bit usage                      (2 bytes)
  ID 6  mouse      : buttons, dx, dy, wheel, h-pan (int8)  (5 bytes)

With IOS_AGENT_ABSOLUTE_POINTER=0, ID 2 is the relative mouse and there is no absolute pointer.
"""
import os
import struct

REPORT_KEYBOARD = 1
REPORT_MOUSE = 2
REPORT_CONSUMER = 3
# Absolute pointer (on unless IOS_AGENT_ABSOLUTE_POINTER=0). The mouse with ID 2 reports absolute X/Y over the
# whole screen (0..32767) and the relative mouse moves to ID 6, the layout iPhoneMirror validated on iOS 18. iOS
# caches the descriptor at pairing time, so a phone paired before this change must forget and pair the charger again.
ABSOLUTE_POINTER = os.environ.get("IOS_AGENT_ABSOLUTE_POINTER", "1") == "1"
REPORT_ABSOLUTE = 2
ABSOLUTE_MAX = 32767
if ABSOLUTE_POINTER:
    REPORT_MOUSE = 6

_KEYBOARD = """
05 01 09 06 A1 01 85 01
  05 07 19 E0 29 E7 15 00 25 01 75 01 95 08 81 02
  95 01 75 08 81 01
  05 08 19 01 29 05 95 05 75 01 91 02
  95 01 75 03 91 01
  05 07 19 00 29 65 15 00 25 65 75 08 95 06 81 00
C0
"""
_MOUSE = """
05 01 09 02 A1 01 85 02
  09 01 A1 00
    05 09 19 01 29 03 15 00 25 01 95 03 75 01 81 02
    95 01 75 05 81 01
    05 01 09 30 09 31 09 38 15 81 25 7F 75 08 95 03 81 06
    05 0C 0A 38 02 95 01 81 06
  C0
C0
"""
_CONSUMER = """
05 0C 09 01 A1 01 85 03
  15 00 26 FF 03 75 10 95 01 19 00 2A FF 03 81 00
C0
"""

_ABSOLUTE = """
05 01 09 02 A1 01 85 02
  09 01 A1 00
    05 09 19 01 29 03 15 00 25 01 95 03 75 01 81 02
    95 01 75 05 81 01
    05 01 09 30 09 31 16 00 00 26 FF 7F 75 10 95 02 81 02
  C0
C0
"""

REPORT_DESCRIPTOR = bytes.fromhex("".join((
    _KEYBOARD + _ABSOLUTE + _CONSUMER + _MOUSE.replace("85 02", "85 06", 1) if ABSOLUTE_POINTER
    else _KEYBOARD + _MOUSE + _CONSUMER).split()))

def keyboard_report(mods: int, keys=()) -> bytes:
    keys = list(keys)[:6]
    keys += [0] * (6 - len(keys))
    return bytes([REPORT_KEYBOARD, mods & 0xFF, 0, *keys])


def mouse_report(buttons: int = 0, dx: int = 0, dy: int = 0,
                 wheel: int = 0, pan: int = 0) -> bytes:
    def c(v):
        return max(-127, min(127, int(v)))
    return bytes([REPORT_MOUSE, buttons & 0x07]) + struct.pack("bbbb", c(dx), c(dy), c(wheel), c(pan))


def absolute_report(buttons: int, x: int, y: int) -> bytes:
    """x, y on 0..ABSOLUTE_MAX across the screen as the phone holds it."""
    def c(v):
        return max(0, min(ABSOLUTE_MAX, int(v)))
    return bytes([REPORT_ABSOLUTE, buttons & 0x07]) + struct.pack("<HH", c(x), c(y))


def consumer_report(usage: int = 0) -> bytes:
    return bytes([REPORT_CONSUMER]) + struct.pack("<H", usage & 0xFFFF)
