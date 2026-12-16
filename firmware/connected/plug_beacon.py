"""What the setup advertisement says about the charger's own cable.

The app uses it to pick, from several chargers nearby, the one this iPhone is
plugged into. The bytes are the "Plug-in beacon" of the iPhone app's setup
protocol; the app reads them in its ChargerPlugMatch.
Nothing here names the phone or its owner: only whether an iPhone is on the
cable, roughly how long ago it was plugged in, and whether it finished setup here.
"""

import time

from device.hardware.ios_agent.identity import SAME_PLUG_IN_SECONDS  # the charger's own reconfiguration


# 0xFFFF is the Bluetooth company identifier reserved for use without an assigned one.
COMPANY_ID = 0xFFFF
MARKER = 0x4D
VERSION = 1
AGE_UNKNOWN = 0xFF
# How long after an observed USB arrival the charger attests that the phone was freshly plugged in.
FRESH_PLUG_IN_SECONDS = 180
# The advertisement already carries flags (3 bytes) and the 128-bit service UUID (18 bytes).
LEGACY_ADVERTISEMENT_BYTES = 31
OTHER_ADVERTISED_BYTES = 3 + 18


def plug_beacon(phone_on_cable, age_seconds=None, set_up_here=False):
    """The five bytes after the company identifier.

    Marker, format version, 1 when an iPhone is on the cable, then whole seconds
    since it was plugged in: 0 to 254, or 255 when that is not known or is longer.
    Last, 1 when that iPhone finished setup on this charger: a charger busy with its
    own phone, which the app leaves out when it cannot tell chargers apart by time.
    """
    age = AGE_UNKNOWN
    if phone_on_cable and age_seconds is not None and 0 <= age_seconds < AGE_UNKNOWN:
        age = int(age_seconds)
    return bytes((MARKER, VERSION, 1 if phone_on_cable else 0, age, 1 if phone_on_cable and set_up_here else 0))


def advertised_bytes(payload):
    """The whole advertisement's length with this payload as manufacturer data."""
    return OTHER_ADVERTISED_BYTES + 2 + 2 + len(payload)


class CableWatch:
    """Turns repeated "is an iPhone on the cable" readings into the beacon.

    A phone that was already there at the first reading has no known plug-in
    moment: the charger may have started with it attached. Every later arrival
    starts a new moment, except a return within SAME_PLUG_IN_SECONDS, which is
    the charger's own reconfiguration of the same plug-in.
    """

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.present = None  # No reading yet.
        self.since = None  # When the phone was plugged in, where that was seen.
        self.left = None  # (when it left, the plug-in moment it had): kept for a return that is the same plug-in.

    def note(self, phone_on_cable, set_up_here=False):
        now = self.clock()
        if not phone_on_cable:
            if self.present:
                self.left = (now, self.since)
            self.since = None
        elif self.present is False:
            same = self.left is not None and now - self.left[0] <= SAME_PLUG_IN_SECONDS
            self.since = self.left[1] if same else now
        self.present = bool(phone_on_cable)
        return plug_beacon(self.present, None if self.since is None else now - self.since, set_up_here)

    def fresh_plug(self, max_age=FRESH_PLUG_IN_SECONDS):
        """Whether an iPhone is on the cable now and was seen to arrive within `max_age` seconds.

        A phone already attached when watching began has `self.since is None` and is never fresh;
        the charger's own brief USB reconfiguration keeps the prior moment without forging a fresh one.
        """
        if not self.present or self.since is None:
            return False
        age = self.clock() - self.since
        return 0 <= age < max_age
