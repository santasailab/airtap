"""A run of taps sent by the charger itself (`then`, the `tap-runs` capability), without hardware."""

import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from airtap.charger import screen_comparison
from airtap.charger.adapters import Frame, InputNotSent
from airtap.charger.ios_hardware import ABSOLUTE_ACTIVE_SETTLE_SECONDS, ABSOLUTE_SETTLE_SECONDS, IOSHardware
from airtap.charger.runtime import DeviceRuntime, InvalidRequest, RUN_FRAME_LAG
from airtap.charger.screen_comparison import same_target

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = ImageDraw = None

BLANK = {"direction": None, "amount": None, "text": None, "key": None, "milliseconds": None}


def tap(x, y):
    return dict(BLANK, kind="tap", x=x, y=y)


class GridPhone:
    """A board that fills one small cell per input. After `alert_after` inputs a dimmed alert covers it."""

    def __init__(self, images, alert_after=None, fail_on=None, error=None):
        self.images, self.alert_after, self.fail_on, self.error = images, alert_after, fail_on, error
        self.actions = []

    def capture(self):
        inputs = len(self.actions)
        kind = "alert" if self.alert_after is not None and inputs >= self.alert_after else min(inputs, 8)
        return Frame(320, 640, image=self.images[kind], attachment_id="same")

    def execute(self, command, observation):
        if self.fail_on is not None and len(self.actions) == self.fail_on:
            raise self.error
        self.actions.append(command)


@unittest.skipIf(Image is None, "Pillow is required for tap-run tests")
class TapRunTests(unittest.TestCase):
    def setUp(self):
        def encode(image):
            data = io.BytesIO()
            image.save(data, format="PNG")
            return data.getvalue()
        self.images = {}
        for filled in range(9):
            board = Image.new("RGB", (320, 640), (230, 230, 230))
            for cell in range(filled):
                ImageDraw.Draw(board).rectangle((20 + cell * 32, 300, 40 + cell * 32, 320), fill=(40, 40, 40))
            self.images[filled] = encode(board)
        alert = Image.new("RGB", (320, 640), (90, 90, 90))
        ImageDraw.Draw(alert).rectangle((40, 250, 280, 390), fill=(250, 250, 250))
        self.images["alert"] = encode(alert)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        sleep = patch("airtap.charger.runtime.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def send(self, phone, then, command_id="run"):
        runtime = DeviceRuntime(phone, phone, Path(self.directory.name))
        self.addCleanup(runtime.close)
        observed = runtime.observe()
        command = {"commandId": command_id, "sessionId": "session", "expectedObservationId": observed["id"],
                   "action": tap(30, 310), "then": then}
        return runtime, command, runtime.execute(command)

    def test_local_tool_accepts_100_follow_ups_once_and_keeps_the_wire_limit(self):
        from airtap.charger.private_mcp import LocalPhone, Session, tools
        schemas = {tool["name"]: tool["inputSchema"] for tool in tools()}
        self.assertEqual(schemas["airtap_observe"]["required"], [])
        self.assertEqual(schemas["airtap_execute"]["properties"]["then"]["maxItems"], 100)
        self.assertEqual(set(schemas["airtap_execute"]["required"]), {"action", "expectedObservationId"})
        phone = GridPhone(self.images)
        runtime = DeviceRuntime(phone, phone, Path(self.directory.name))
        self.addCleanup(runtime.close)
        session = Session(LocalPhone(runtime, phone), updating=lambda: False)
        self.assertTrue(session._call("airtap_observe", {}, may_act=False)["isError"])
        seen = session._call("airtap_observe", {})["structuredContent"]
        move = {"commandId": "same", "expectedObservationId": seen["observationId"], "look": False,
                "action": {"kind": "tap", "x": 5, "y": 10}, "then": [{"x": 5, "y": 10}] * 100}
        for extra in [{"x": True, "y": 1}, {"x": 1, "y": 1, "kind": "tap"}]:
            bad = dict(move, then=move["then"][:-1] + [extra])
            self.assertTrue(session._call("airtap_execute", bad)["isError"])
        self.assertTrue(session._call("airtap_execute", dict(move, then=move["then"] * 2))["isError"])
        self.assertFalse(phone.actions)
        with self.assertRaises(InvalidRequest):
            runtime.execute({"sessionId": "s", "commandId": "wire", "expectedObservationId": seen["id"],
                             "action": tap(5, 10), "then": [tap(5, 10)] * 31})
        for _ in range(2):
            result = session._call("airtap_execute", move)
            self.assertEqual(result["structuredContent"]["sent"], 100, result)
        self.assertEqual(len(phone.actions), 101)

    def test_sends_every_tap_while_the_screen_stays_the_same(self):
        phone = GridPhone(self.images)
        then = [tap(62 + cell * 32, 310) for cell in range(7)]
        _, _, receipt = self.send(phone, then)
        self.assertEqual(receipt["status"], "executed")
        self.assertEqual(receipt["sent"], 7)
        self.assertNotIn("stopped", receipt)
        self.assertEqual([command["action"] for command in phone.actions], [tap(30, 310), *then])
        # Each tap goes to the phone on its own, as a tap chosen alone would.
        self.assertTrue(all("then" not in command for command in phone.actions))

    def test_stops_before_the_first_tap_whose_screen_changed(self):
        phone = GridPhone(self.images, alert_after=3)
        _, _, receipt = self.send(phone, [tap(62 + cell * 32, 310) for cell in range(5)])
        self.assertEqual((receipt["status"], receipt["sent"], receipt["stopped"]), ("executed", 2, "The screen changed."))
        self.assertEqual(len(phone.actions), 3)

    def test_a_tap_the_charger_did_not_send_ends_the_run(self):
        phone = GridPhone(self.images, fail_on=2, error=InputNotSent("Bluetooth input is not ready"))
        _, _, receipt = self.send(phone, [tap(62, 310), tap(94, 310), tap(126, 310)])
        self.assertEqual((receipt["status"], receipt["sent"]), ("executed", 1))
        self.assertIn("Bluetooth input is not ready", receipt["stopped"])

    def test_stops_when_input_is_no_longer_permitted(self):
        phone = GridPhone(self.images)
        runtime = DeviceRuntime(phone, phone, Path(self.directory.name))
        self.addCleanup(runtime.close)
        observed = runtime.observe()
        calls = []

        def admission():  # the person picks the phone up after the action and the first tap of the run
            calls.append(len(phone.actions))
            if len(phone.actions) >= 2:
                raise RuntimeError("phone_in_use")
        command = {"commandId": "held", "sessionId": "session", "expectedObservationId": observed["id"],
                   "action": tap(30, 310), "then": [tap(62, 310), tap(94, 310), tap(126, 310)]}
        receipt = runtime.execute(command, admission=admission)
        self.assertEqual((receipt["status"], receipt["sent"]), ("executed", 1))
        self.assertIn("phone_in_use", receipt["stopped"])
        self.assertEqual(len(phone.actions), 2)

    def test_a_tap_that_may_have_landed_makes_the_outcome_uncertain(self):
        phone = GridPhone(self.images, fail_on=2, error=TimeoutError())
        runtime, command, receipt = self.send(phone, [tap(62, 310), tap(94, 310), tap(126, 310)])
        self.assertEqual((receipt["status"], receipt["sent"]), ("unknown", 1))
        # The stored receipt answers a resend: nothing is sent twice.
        self.assertEqual(runtime.execute(command), receipt)
        self.assertEqual(len(phone.actions), 2)

    def test_refuses_a_run_that_is_not_a_tap_run_before_any_input(self):
        phone = GridPhone(self.images)
        runtime = DeviceRuntime(phone, phone, Path(self.directory.name))
        self.addCleanup(runtime.close)
        observed = runtime.observe()
        base = {"commandId": "bad", "sessionId": "session", "expectedObservationId": observed["id"]}
        refused = {
            "after a scroll": dict(base, action=dict(BLANK, kind="scroll", x=None, y=None, direction="down", amount=100), then=[tap(1, 1)]),
            "off the screen": dict(base, action=tap(1, 1), then=[tap(1, 700)]),
        }
        for name, command in refused.items():
            with self.subTest(name):
                self.assertEqual(runtime.execute(dict(command, commandId=name))["status"], "rejected")
        for name, then in {"empty": [], "too long": [tap(1, 1)] * 31, "typing": [dict(BLANK, kind="type", x=None, y=None, text="hi")]}.items():
            with self.subTest(name), self.assertRaises(InvalidRequest):
                runtime.execute(dict(base, commandId=name, action=tap(1, 1), then=then))
        self.assertEqual(phone.actions, [])

    def test_sudoku_selection_tint_survives_tap_run_while_dialog_aborts(self):
        def encode(image):
            data = io.BytesIO()
            image.save(data, format="JPEG", quality=90)
            return data.getvalue()

        base = Image.new("RGB", (320, 640), (244, 244, 248))
        tinted_frames = []
        for step in range(6):
            frame = base.copy()
            draw = ImageDraw.Draw(frame)
            # Sudoku-style ~23-level selection highlight across a band/row/column/box (~35% of screen).
            draw.rectangle((0, 120, 320, 300), fill=(221, 224, 233))
            draw.rectangle((40 + step * 24, 120, 100 + step * 24, 520), fill=(221, 224, 233))
            # Newly entered digits in tapped cells.
            for filled in range(step):
                draw.rectangle((24 + filled * 36, 200, 40 + filled * 36, 218), fill=(35, 45, 70))
            tinted_frames.append(encode(frame))

        # Sanity check: the strict 12-level same_target guard would have falsely aborted on this ~23-level tint.
        start_frame = Frame(320, 640, image=encode(base), mime_type="image/jpeg", attachment_id="same")
        first_tinted = Frame(320, 640, image=tinted_frames[1], mime_type="image/jpeg", attachment_id="same")
        self.assertFalse(same_target(start_frame, first_tinted))

        class TintedPhone:
            def __init__(self, alert_after=None):
                self.actions = []
                self.alert_after = alert_after
                self.alert = encode(Image.new("RGB", (320, 640), (90, 90, 90)))

            def capture(self):
                count = len(self.actions)
                if self.alert_after is not None and count >= self.alert_after:
                    return Frame(320, 640, image=self.alert, mime_type="image/jpeg", attachment_id="same")
                image = encode(base) if count == 0 else tinted_frames[min(count, len(tinted_frames) - 1)]
                return Frame(320, 640, image=image, mime_type="image/jpeg", attachment_id="same")

            def execute(self, command, observation):
                self.actions.append(command)

        phone = TintedPhone()
        then = [tap(60 + i * 36, 210) for i in range(5)]
        runtime, _, receipt = self.send(phone, then, command_id="sudoku-tint")
        runtime.close()
        self.assertEqual(receipt["status"], "executed")
        self.assertEqual(receipt["sent"], 5)
        self.assertNotIn("stopped", receipt)
        self.assertEqual(len(phone.actions), 6)

        # A real dialog/navigation transition still aborts immediately before the next tap.
        dialog_phone = TintedPhone(alert_after=3)
        _, _, dialog_receipt = self.send(dialog_phone, then, command_id="sudoku-dialog")
        self.assertEqual((dialog_receipt["status"], dialog_receipt["sent"], dialog_receipt["stopped"]),
                         ("executed", 2, "The screen changed."))
        self.assertEqual(len(dialog_phone.actions), 3)

    def test_tap_run_reads_one_fresh_frame_without_settling_on_ticking_clock(self):
        def encode(image):
            data = io.BytesIO()
            image.save(data, format="PNG")
            return data.getvalue()

        clock = [1000.0]
        monotonic = [0.0]
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
            monotonic[0] += seconds

        class TickingPhone:
            def __init__(self):
                self.actions = []
                self.captures = 0

            def capture(self):
                self.captures += 1
                image = Image.new("RGB", (320, 640), (235, 235, 235))
                draw = ImageDraw.Draw(image)
                # Moving clock/ticker in the top bar: every frame differs from the previous one, so
                # whole-screen _settled_observation would never settle and would burn 2.0 s per tap.
                shade = 20 if self.captures % 2 == 0 else 220
                draw.rectangle((120, 10, 200, 34), fill=(shade, shade, shade))
                return Frame(320, 640, image=encode(image), attachment_id="same", source_timestamp=clock[0])

            def execute(self, command, observation):
                self.actions.append(command)

        phone = TickingPhone()
        with patch("airtap.charger.runtime.time.sleep", side_effect=fake_sleep), \
                patch("airtap.charger.runtime.time.monotonic", side_effect=lambda: monotonic[0]):
            runtime = DeviceRuntime(phone, phone, Path(self.directory.name), clock=lambda: clock[0])
            self.addCleanup(runtime.close)
            observed = runtime.observe()
            sleeps.clear()
            captures_before = phone.captures
            then = [tap(60 + i * 32, 310) for i in range(5)]
            command = {"commandId": "ticking", "sessionId": "session", "expectedObservationId": observed["id"],
                       "action": tap(30, 310), "then": then}
            receipt = runtime.execute(command, screen_check=False)

        self.assertEqual((receipt["status"], receipt["sent"]), ("executed", 5))
        self.assertNotIn("stopped", receipt)
        # Execute captures once before tap 1, then _send_run captures once per follow-up tap (no settle polling).
        self.assertEqual(phone.captures - captures_before, 1 + 5)
        self.assertEqual(sleeps, [RUN_FRAME_LAG] * 5)
        self.assertFalse(runtime._latest_moving)

    def test_tap_run_waits_for_frame_newer_than_previous_tap_and_stops_on_stale_capture(self):
        clock = [1000.0]
        monotonic = [0.0]

        def fake_sleep(seconds):
            clock[0] += seconds
            monotonic[0] += seconds

        class LaggingPhone:
            def __init__(self, *, stuck=False):
                self.actions = []
                self.stuck = stuck
                self.calls = 0

            def capture(self):
                self.calls += 1
                if self.calls <= 2:
                    # First two captures let observe() settle on identical frames at 999.8, 999.9.
                    return Frame(320, 640, image=self.images_ref[0], attachment_id="same",
                                 source_timestamp=999.7 + self.calls * 0.1)
                if len(self.actions) == 0:
                    return Frame(320, 640, image=self.images_ref[0], attachment_id="same", source_timestamp=1000.0)
                if self.stuck:
                    # Capture never advances past tap_sent_at.
                    return Frame(320, 640, image=self.images_ref[0], attachment_id="same", source_timestamp=1000.0)
                # First capture after tap 1 is still pre-tap (1000.0); next poll sees post-tap alert!
                if self.calls == 4:
                    return Frame(320, 640, image=self.images_ref[0], attachment_id="same", source_timestamp=1000.0)
                return Frame(320, 640, image=self.images_ref["alert"], attachment_id="same", source_timestamp=clock[0])

            def execute(self, command, observation):
                self.actions.append(command)

        phone = LaggingPhone()
        phone.images_ref = self.images
        with patch("airtap.charger.runtime.time.sleep", side_effect=fake_sleep), \
                patch("airtap.charger.runtime.time.monotonic", side_effect=lambda: monotonic[0]):
            runtime = DeviceRuntime(phone, phone, Path(self.directory.name) / "lagging", clock=lambda: clock[0])
            self.addCleanup(runtime.close)
            observed = runtime.observe()
            receipt = runtime.execute({
                "commandId": "lagging", "sessionId": "session", "expectedObservationId": observed["id"],
                "action": tap(30, 310), "then": [tap(62, 310), tap(94, 310)],
            })
        # Must wait past the pre-tap frame and catch the post-tap alert instead of tapping blind.
        self.assertEqual((receipt["status"], receipt["sent"], receipt["stopped"]), ("executed", 0, "The screen changed."))
        self.assertEqual(len(phone.actions), 1)

        stuck_phone = LaggingPhone(stuck=True)
        stuck_phone.images_ref = self.images
        clock[0], monotonic[0] = 1000.0, 0.0
        with patch("airtap.charger.runtime.time.sleep", side_effect=fake_sleep), \
                patch("airtap.charger.runtime.time.monotonic", side_effect=lambda: monotonic[0]):
            runtime = DeviceRuntime(stuck_phone, stuck_phone, Path(self.directory.name) / "stuck", clock=lambda: clock[0])
            self.addCleanup(runtime.close)
            observed = runtime.observe()
            receipt = runtime.execute({
                "commandId": "stuck", "sessionId": "session", "expectedObservationId": observed["id"],
                "action": tap(30, 310), "then": [tap(62, 310)],
            })
        self.assertEqual((receipt["status"], receipt["sent"]), ("executed", 0))
        self.assertIn("No fresh frame arrived", receipt["stopped"])

    def test_tap_run_stops_immediately_on_admission_revocation_during_frame_wait(self):
        phone = GridPhone(self.images)
        runtime = DeviceRuntime(phone, phone, Path(self.directory.name))
        self.addCleanup(runtime.close)
        observed = runtime.observe()
        checks = 0

        def admission():
            nonlocal checks
            checks += 1
            # Pass observe/execute pre-checks and pre-sleep check, then revoke during _fresh_run_frame.
            if len(phone.actions) == 1 and checks >= 5:
                raise RuntimeError("phone_in_use")

        receipt = runtime.execute({
            "commandId": "revoked-in-wait", "sessionId": "session", "expectedObservationId": observed["id"],
            "action": tap(30, 310), "then": [tap(62, 310), tap(94, 310)],
        }, admission=admission)
        self.assertEqual((receipt["status"], receipt["sent"]), ("executed", 0))
        self.assertEqual(receipt["stopped"], "Input is no longer permitted: phone_in_use")
        self.assertEqual(len(phone.actions), 1)

    def test_tap_run_caches_start_frame_reference_without_redecoding_per_tap(self):
        phone = GridPhone(self.images)
        with patch("airtap.charger.screen_comparison._decode_luma",
                   wraps=screen_comparison._decode_luma) as decode_luma:
            _, _, receipt = self.send(phone, [tap(62 + i * 32, 310) for i in range(5)], command_id="cached-ref")
        self.assertEqual((receipt["status"], receipt["sent"]), ("executed", 5))
        # Decoded once for `start` and once per distinct post-tap frame (1 + 5 = 6), never re-decoding `start`.
        self.assertEqual(decode_luma.call_count, 6)

    def test_tap_run_uses_fast_execute_run_tap_adapter_when_available(self):
        def encode(image):
            data = io.BytesIO()
            image.save(data, format="JPEG", quality=90)
            return data.getvalue()

        clock = [1000.0]
        monotonic = [0.0]
        hw_sleeps = []

        async def fake_async_sleep(seconds):
            hw_sleeps.append(seconds)
            clock[0] += seconds
            monotonic[0] += seconds

        def fake_sleep(seconds):
            clock[0] += seconds
            monotonic[0] += seconds

        base_jpeg = encode(Image.new("RGB", (320, 640), (235, 235, 235)))
        source = SimpleNamespace(width=320, height=640, mtime=999.9, jpeg=base_jpeg)
        frame_reads = 0

        def read_frame():
            nonlocal frame_reads
            frame_reads += 1
            source.mtime = clock[0] - 0.01
            return source

        hid = AsyncMock(return_value=dict(connected=True, peer="AA:BB:CC:DD:EE:FF", paused=False))
        pointer = SimpleNamespace(tap=AsyncMock(), drag=AsyncMock(), home=AsyncMock())
        guard = SimpleNamespace(attachment_id=lambda: "attachment-1")
        adapter = IOSHardware(
            guard, "AA:BB:CC:DD:EE:FF", input_enabled=True,
            frame_reader=read_frame, state_reader=lambda: dict(state="mirroring", backend="usb"),
            hid_call=hid, pointer=pointer, clock=lambda: clock[0], monotonic=lambda: monotonic[0],
            request_capture=lambda: None,
        )
        adapter.absolute = True
        self.addCleanup(adapter.close)

        with patch("airtap.charger.runtime.time.sleep", side_effect=fake_sleep), \
                patch("airtap.charger.runtime.time.monotonic", side_effect=lambda: monotonic[0]), \
                patch("airtap.charger.ios_hardware.asyncio.sleep", side_effect=fake_async_sleep):
            runtime = DeviceRuntime(adapter, adapter, Path(self.directory.name), clock=lambda: clock[0])
            self.addCleanup(runtime.close)
            observed = runtime.observe()
            frame_reads = 0
            hid.reset_mock()
            hw_sleeps.clear()
            receipt = runtime.execute({
                "commandId": "hw-run", "sessionId": "session", "expectedObservationId": observed["id"],
                "action": tap(30, 310), "then": [tap(60, 310), tap(90, 310), tap(120, 310)],
            }, screen_check=False)

        self.assertEqual((receipt["status"], receipt["sent"]), ("executed", 3))
        calls = [(call.args[0], call.kwargs) for call in hid.await_args_list]
        status_calls = [call for call in calls if call[0] == "status"]
        abs_calls = [call for call in calls if call[0] == "mouse_abs"]
        click_calls = [call for call in calls if call[0] == "mouse_click"]
        # Bluetooth status checked once for tap 1, never repeated on warm taps 2..4.
        self.assertEqual(len(status_calls), 1)
        # Tap 1 sends 2 cold mouse_abs (without wake kwarg); taps 2..4 send 1 warm mouse_abs(wake=False) each.
        self.assertEqual(len(abs_calls), 2 + 3)
        self.assertNotIn("wake", abs_calls[0][1])
        self.assertNotIn("wake", abs_calls[1][1])
        self.assertTrue(all(kwargs.get("wake") is False for _, kwargs in abs_calls[2:]))
        self.assertEqual(len(click_calls), 4)
        self.assertEqual(hw_sleeps, [ABSOLUTE_SETTLE_SECONDS, ABSOLUTE_SETTLE_SECONDS] + [ABSOLUTE_ACTIVE_SETTLE_SECONDS] * 3)
        # 1 pre-execute capture + 1 capture inside IOSHardware._execute for tap 1 + 3 fresh-frame reads in _send_run (0 redundant captures inside execute_run_tap).
        self.assertEqual(frame_reads, 5)


if __name__ == "__main__":
    unittest.main()
