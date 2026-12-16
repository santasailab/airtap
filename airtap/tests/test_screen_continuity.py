"""Screen admission through the real runtime; images are synthetic, not phone data."""

import io
import random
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


def png(image):
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def screen():
    image = Image.new("RGB", (320, 640), (30, 30, 30))
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 180, 300, 230), fill=(65, 65, 65))
    draw.text((35, 195), "Bluetooth", fill=(230, 230, 230))
    return image


def slight_noise(image):
    image = image.copy()
    randomizer = random.Random(42)
    for _ in range(150):
        x, y = randomizer.randrange(image.width), randomizer.randrange(image.height)
        before = image.getpixel((x, y))
        image.putpixel((x, y), tuple(min(255, value + 1) for value in before))
    return image


class ImagePhone:
    def __init__(self, image):
        self.image = image
        self.actions = []
        self.attachment = "test-attachment"

    def capture(self):
        return Frame(320, 640, image=png(self.image), attachment_id=self.attachment)

    def execute(self, command, observation):
        self.actions.append(command)


@unittest.skipIf(Image is None, "Pillow is required for image admission tests")
class ScreenContinuityTests(unittest.TestCase):
    def request(self, observation, command_id="noise-command"):
        return {"commandId": command_id, "sessionId": "test-session",
                "expectedObservationId": observation["id"],
                "action": {"kind": "tap", "x": 160, "y": 205,
                           "direction": None, "amount": None, "text": None,
                           "key": None, "milliseconds": None}}

    def test_capture_noise_does_not_reject_a_current_action(self):
        phone = ImagePhone(screen())
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                observation = runtime.observe()
                phone.image = slight_noise(phone.image)
                request = self.request(observation)
                result = runtime.execute(request)
                self.assertEqual(result["status"], "executed")
                self.assertEqual(runtime.execute(request), result)
                self.assertEqual(len(phone.actions), 1)
            finally:
                runtime.close()

    def test_watcher_frames_cannot_accumulate_drift_from_the_original_observation(self):
        phone = ImagePhone(screen())
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                observation = runtime.observe()
                # Each step is within the noise budget of the step before; the total is not.
                for step in range(1, 26):
                    ImageDraw.Draw(phone.image).rectangle((152, 197, 167, 212), fill=(65 + 2 * step,) * 3)
                    runtime.observe(for_action=False)
                self.assertEqual(runtime.execute(self.request(observation))["status"], "rejected")
                self.assertEqual(phone.actions, [])
            finally:
                runtime.close()

    def test_changed_control_is_rejected_before_input_and_requires_new_observation(self):
        phone = ImagePhone(screen())
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                observation = runtime.observe()
                ImageDraw.Draw(phone.image).rectangle((140, 190, 180, 220), fill=(200, 20, 20))
                self.assertEqual(runtime.execute(self.request(observation))["status"], "rejected")
                self.assertEqual(phone.actions, [])
                self.assertIsNone(runtime._latest_frame)
                fresh = runtime.observe()
                self.assertEqual(runtime.execute(self.request(fresh, "fresh-command"))["status"], "executed")
            finally:
                runtime.close()

    def test_noise_tolerance_cannot_override_attachment_or_expiry(self):
        for changed_attachment in (False, True):
            with self.subTest(attachment=changed_attachment), tempfile.TemporaryDirectory() as directory:
                phone = ImagePhone(screen())
                now = [1000.0]
                runtime = DeviceRuntime(phone, phone, Path(directory), clock=lambda: now[0])
                try:
                    observation = runtime.observe()
                    phone.image = slight_noise(phone.image)
                    if changed_attachment:
                        phone.attachment = "different-attachment"
                    else:
                        now[0] += 121
                    self.assertEqual(runtime.execute(self.request(observation))["status"], "rejected")
                    self.assertEqual(phone.actions, [])
                finally:
                    runtime.close()

    def test_exact_image_admission_still_works_without_optional_image_dependencies(self):
        image = png(screen())
        class Phone:
            actions = []

            def capture(self):
                return Frame(320, 640, image=image)

            def execute(self, command, observation):
                self.actions.append(command)

        phone = Phone()
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                observation = runtime.observe()
                with patch.dict('sys.modules', {'numpy': None, 'PIL': None}):
                    result = runtime.execute(self.request(observation))
                self.assertEqual(result['status'], 'executed')
                self.assertEqual(len(phone.actions), 1)
            finally:
                runtime.close()

    def test_nonexact_image_admission_fails_closed_without_decoder(self):
        phone = ImagePhone(screen())
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                observation = runtime.observe()
                phone.image = slight_noise(phone.image)
                current = phone.capture()
                with patch.object(phone, 'capture', return_value=current), \
                        patch.dict('sys.modules', {'numpy': None, 'PIL': None}):
                    result = runtime.execute(self.request(observation))
                self.assertEqual(result['status'], 'rejected')
                self.assertEqual(phone.actions, [])
            finally:
                runtime.close()

    def recheck_run(self, frames, *, admission=None, seconds_per_sleep=0.04):
        # Settle the original observation first; frames[1:] still exercise the
        # execution-time sequence independently of observation selection.
        frames = [replace(frames[0], source_timestamp=frames[0].source_timestamp - 0.01)] + frames
        class Phone:
            def __init__(self):
                self.frames = iter(frames)
                self.last = frames[-1]
                self.actions = []

            def capture(self):
                self.last = next(self.frames, self.last)
                return self.last

            def execute(self, command, observation):
                self.actions.append((command, observation))

        phone = Phone()
        now = [1000.0]
        def sleep(_):
            now[0] += seconds_per_sleep
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory), clock=lambda: now[0])
            try:
                observation = runtime.observe()
                with patch('airtap.charger.runtime.time.monotonic', side_effect=lambda: now[0]), \
                        patch('airtap.charger.runtime.time.sleep', side_effect=sleep):
                    receipt = runtime.execute(self.request(observation), admission=admission)
                return receipt, phone.actions, observation
            finally:
                runtime.close()

    def recheck_frames(self):
        original = screen()
        changed = original.copy()
        ImageDraw.Draw(changed).rectangle((20, 180, 300, 230), fill=(160, 160, 160))
        return [Frame(320, 640, image=png(image), attachment_id='same', source_timestamp=stamp)
                for image, stamp in [(original, 1000.0), (changed, 1000.1),
                                     (original, 1000.2), (original, 1000.3)]]

    def test_transient_frame_requires_two_new_matching_frames(self):
        receipt, actions, original = self.recheck_run(self.recheck_frames())
        self.assertEqual(receipt['status'], 'executed')
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0][1], original)

    def test_same_matching_frame_cannot_count_twice(self):
        frames = self.recheck_frames()
        frames[-1] = frames[-2]
        receipt, actions, _ = self.recheck_run(frames)
        self.assertEqual(receipt['status'], 'rejected')
        self.assertEqual(actions, [])

    def test_frames_older_than_the_original_are_not_fresh(self):
        original, changed, good1, good2 = self.recheck_frames()
        frames = [original] + [Frame(320, 640, image=frame.image, attachment_id='same',
                                    source_timestamp=stamp)
                               for frame, stamp in [(changed, 999.0), (good1, 999.1), (good2, 999.2)]]
        receipt, actions, _ = self.recheck_run(frames)
        self.assertEqual(receipt['status'], 'rejected')
        self.assertEqual(actions, [])

    def test_changed_content_with_reused_capture_timestamp_is_rejected(self):
        original, changed, good1, good2 = self.recheck_frames()
        inconsistent = Frame(320, 640, image=changed.image, attachment_id='same',
                             source_timestamp=good1.source_timestamp)
        receipt, actions, _ = self.recheck_run([original, changed, good1, inconsistent, good2])
        self.assertEqual(receipt['status'], 'rejected')
        self.assertEqual(actions, [])

    def test_persistent_or_interrupted_screen_change_never_dispatches(self):
        original, changed, good1, good2 = self.recheck_frames()
        for frames in ([original, changed, changed, changed],
                       [original, changed, good1,
                        Frame(320, 640, image=changed.image, attachment_id='same', source_timestamp=1000.3),
                        Frame(320, 640, image=good2.image, attachment_id='same', source_timestamp=1000.4)]):
            with self.subTest(frames=frames):
                receipt, actions, _ = self.recheck_run(frames)
                self.assertEqual(receipt['status'], 'rejected')
                self.assertEqual(actions, [])

    def test_recheck_cannot_outlive_observation_or_permission(self):
        receipt, actions, _ = self.recheck_run(self.recheck_frames(), seconds_per_sleep=121)
        self.assertEqual(receipt['status'], 'rejected')
        self.assertEqual(actions, [])
        calls = [0]
        def admission():
            calls[0] += 1
            if calls[0] >= 3:
                raise PermissionError('test permission expired')
        with self.assertRaises(PermissionError):
            self.recheck_run(self.recheck_frames(), admission=admission)


if __name__ == "__main__":
    unittest.main()
