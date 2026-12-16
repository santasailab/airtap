"""Freshness and authorization during bounded screen rechecks, without hardware."""

import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from airtap.charger.adapters import Frame
from airtap.charger.runtime import DeviceRuntime

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = ImageDraw = None


class ScriptedPhone:
    def __init__(self, frames):
        self.frames = frames
        self.captures = 0
        self.actions = []

    def capture(self):
        frame = self.frames[min(self.captures, len(self.frames) - 1)]
        self.captures += 1
        return frame

    def execute(self, command, observation):
        self.actions.append((command, observation))


@unittest.skipIf(Image is None, "Pillow is required for image recheck tests")
class RuntimeScreenRecheckTests(unittest.TestCase):
    def setUp(self):
        original = Image.new("RGB", (320, 640), (30, 30, 30))
        changed = original.copy()
        ImageDraw.Draw(changed).rectangle((40, 180, 280, 240), fill=(180, 180, 180))
        self.images = {"original": self.encode(original), "changed": self.encode(changed)}
        # A 16x16 patch: 8 levels is within the noise budget of the original, 16 is not; 8 -> 16 again is.
        for offset in (12, 24):
            image = original.copy()
            ImageDraw.Draw(image).rectangle((152, 197, 167, 212), fill=(30 + offset * 2 // 3,) * 3)
            self.images[str(offset)] = self.encode(image)

    def encode(self, image):
        data = io.BytesIO()
        image.save(data, format="PNG")
        return data.getvalue()

    def frame(self, kind="original", stamp=1000.0, attachment="same"):
        return Frame(320, 640, image=self.images[kind],
                     attachment_id=attachment, source_timestamp=stamp)

    def exercise(self, frames, *, admission=None, error=None):
        # Settling publishes frames[0] after an earlier compatible capture.
        # The remaining sequence still describes execution-time rechecks.
        first = replace(frames[0], source_timestamp=frames[0].source_timestamp - 0.01)
        phone = ScriptedPhone([first, *frames])
        clock = [1000.0]
        monotonic = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            monotonic[0] += seconds

        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory), clock=lambda: clock[0])
            try:
                with patch("airtap.charger.runtime.time.sleep", side_effect=sleep), \
                        patch("airtap.charger.runtime.time.monotonic", side_effect=lambda: monotonic[0]):
                    original = runtime.observe()
                    request = {"commandId": "recheck", "sessionId": "session",
                               "expectedObservationId": original["id"],
                               "action": {"kind": "tap", "x": 160, "y": 205,
                                          "direction": None, "amount": None,
                                          "text": None, "key": None, "milliseconds": None}}
                    if error is not None:
                        with self.assertRaises(error):
                            runtime.execute(request, admission=admission)
                        receipt = None
                    else:
                        receipt = runtime.execute(request, admission=admission)
                return receipt, phone.actions, original, phone.captures
            finally:
                runtime.close()

    def test_recheck_never_accepts_frames_older_than_the_original_observation(self):
        receipt, actions, _, _ = self.exercise([
            self.frame(stamp=1000.3), self.frame("changed", stamp=1000.1),
            self.frame(stamp=1000.2), self.frame(stamp=1000.25),
        ])
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(actions, [])

    def test_recheck_rejects_nonfinite_or_non_numeric_initial_timestamps(self):
        for invalid in (float("nan"), float("inf"), float("-inf"), None, "1000.1", True):
            with self.subTest(stamp=invalid):
                receipt, actions, _, _ = self.exercise([
                    self.frame(), self.frame("changed", stamp=invalid),
                    self.frame(stamp=1000.2), self.frame(stamp=1000.3),
                ])
                self.assertEqual(receipt["status"], "rejected")
                self.assertEqual(actions, [])

    def test_attachment_change_during_recheck_cannot_authorize_input(self):
        receipt, actions, _, _ = self.exercise([
            self.frame(), self.frame("changed", stamp=1000.1),
            self.frame(stamp=1000.2), self.frame(stamp=1000.3, attachment="other-phone"),
        ])
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(actions, [])

    def test_permission_revocation_after_last_capture_stops_before_input(self):
        calls = [0]

        def admission():
            calls[0] += 1
            if calls[0] == 5:
                raise PermissionError("permission ended after final candidate was captured")

        _, actions, _, captures = self.exercise([
            self.frame(), self.frame("changed", stamp=1000.1),
            self.frame(stamp=1000.2), self.frame(stamp=1000.3),
        ], admission=admission, error=PermissionError)
        self.assertEqual(captures, 5)
        self.assertEqual(actions, [])

    def test_recheck_noise_cannot_rebase_the_original_anchor(self):
        receipt, actions, _, _ = self.exercise([
            self.frame(), self.frame("changed", stamp=1000.1),
            self.frame("12", stamp=1000.2), self.frame("24", stamp=1000.3),
            self.frame("24", stamp=1000.4),
        ])
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(actions, [])

    def test_source_timestamp_and_attachment_are_not_sent_as_observation_content(self):
        receipt, actions, original, _ = self.exercise([
            self.frame(stamp=1000.0), self.frame(stamp=1000.1),
        ])
        self.assertEqual(receipt["status"], "executed")
        serialized = json.dumps(original)
        self.assertNotIn("source_timestamp", serialized)
        self.assertNotIn("attachment_id", serialized)
        self.assertEqual(set(original), {"width", "height", "image", "id", "capturedAt", "timing"})
        self.assertEqual(set(original["timing"]), {"captureMs", "settleMs", "framesCompared", "totalMs"})
        self.assertEqual(actions[0][1], original)


if __name__ == "__main__":
    unittest.main()
