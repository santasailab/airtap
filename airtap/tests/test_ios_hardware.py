import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from airtap.hardware.ios_agent.hid_client import expected_attachment
from airtap.hardware.ios_agent.identity import HardwareUnavailable
from airtap.hardware.ios_agent.pointer import Calibration, DISC_FRAME_PX, Pointer, PointerResult, PointerUnverified
from airtap.hardware.ios_agent.vision import moved_discs, pointer_pair
from airtap.charger.adapters import Frame, InputNotSent, SimulatedPhone
from airtap.charger.ios_hardware import (
    ABSOLUTE_ACTIVE_SETTLE_SECONDS, ABSOLUTE_SETTLE_SECONDS, HOME_CONSUMER_USAGE, IOSHardware,
    POINTER_ACTIVE_SECONDS, SPOTLIGHT_COMBO, warn_if_zoom_pan,
)
from airtap.charger.runtime import DeviceRuntime


def action(kind="tap", **values):
    result = dict(kind=kind, x=None, y=None, direction=None, amount=None,
                  text=None, key=None, milliseconds=None)
    result.update(values or (dict(x=10, y=20) if kind == "tap" else {}))
    return result


def jpeg_frame(fill, size=(120, 260)):
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, fill).save(buf, format="JPEG")
    return Frame(*size, image=buf.getvalue(), mime_type="image/jpeg", attachment_id="attachment-1")


class HardwareAdapterTests(unittest.TestCase):
    def setUp(self):
        self.guard = SimpleNamespace(attachment_id=lambda: "attachment-1")
        self.pointer = SimpleNamespace(tap=AsyncMock(), drag=AsyncMock(), drag_path=AsyncMock(), plan_path=Mock(return_value=[(0, -16, 12)]), move_path=AsyncMock(return_value=0), home=AsyncMock())
        self.hid = AsyncMock(return_value=dict(connected=True, peer="AA:BB:CC:DD:EE:FF", paused=False))
        self.source = SimpleNamespace(width=1170, height=2532, mtime=1000.0,
                                      jpeg=b"native-jpeg", encode=Mock(return_value=b"native-png"))
        self.adapter = IOSHardware(self.guard, "AA:BB:CC:DD:EE:FF", input_enabled=True,
            frame_reader=lambda: self.source, state_reader=lambda: dict(state="mirroring", backend="usb"),
            hid_call=self.hid, pointer=self.pointer, clock=lambda: 1000.5)
        self.adapter.absolute = False  # the relative pointer path; the absolute tests switch it on
        self.observed = dict(width=1170, height=2532)
        self.sleeps = []
        async def sleep(seconds):
            self.sleeps.append(seconds)
        patcher = patch("airtap.charger.ios_hardware.asyncio.sleep", sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.adapter.close()

    def test_capture_returns_original_jpeg_without_reencoding(self):
        frame = self.adapter.capture()
        self.assertEqual((frame.width, frame.height), (1170, 2532))
        self.assertIs(frame.image, self.source.jpeg)
        self.assertEqual(frame.mime_type, "image/jpeg")
        self.assertEqual(frame.content()["image"]["mimeType"], "image/jpeg")
        self.source.encode.assert_not_called()
        self.assertEqual(frame.attachment_id, "attachment-1")
        self.assertNotIn("attachment_id", frame.content())

    def screenshot_reference(self):
        frame = jpeg_frame((30, 30, 30))
        self.source.width, self.source.height, self.source.jpeg = frame.width, frame.height, frame.image
        return self.adapter.capture()

    def test_screenshot_sends_one_fixed_shortcut_on_the_same_screen_and_attachment(self):
        reference = self.screenshot_reference()
        self.source.jpeg = jpeg_frame((32, 32, 32)).image  # small codec changes on an otherwise still screen
        events = []

        async def hid(command, **options):
            events.append((command, options, expected_attachment.get()))
            return self.hid.return_value

        self.adapter.hid_call = hid
        self.adapter.trigger_screenshot(reference, lambda: events.append("admitted"))
        self.assertEqual(events, [("status", {}, None), "admitted", ("key", {"combo": "cmd+shift+3"}, "attachment-1")])
        self.assertIsNone(expected_attachment.get())

    @patch.dict(os.environ, {"AIRTAP_SCREEN_GUARD": "off"})
    def test_screenshot_always_requires_the_same_readable_live_usb_picture(self):
        reference = self.screenshot_reference()
        for current in (jpeg_frame((200, 200, 200)), jpeg_frame((30, 30, 30), (260, 120)),
                        Frame(120, 260, image=b"corrupt")):
            self.source.width, self.source.height = current.width, current.height
            self.source.jpeg = current.image
            with self.assertRaises(HardwareUnavailable):
                self.adapter.trigger_screenshot(reference, Mock())
        self.assertTrue(all(call.args == ("status",) for call in self.hid.await_args_list))

    def test_screenshot_refuses_disabled_paused_or_other_phone_input(self):
        reference = self.screenshot_reference()
        for enabled, paused, peer in ((False, False, self.adapter.expected_peer),
                                      (True, True, self.adapter.expected_peer), (True, False, "00:11:22:33:44:55")):
            self.adapter.input_enabled = enabled
            self.hid.return_value.update(paused=paused, peer=peer)
            with self.assertRaises(HardwareUnavailable):
                self.adapter.trigger_screenshot(reference, Mock())
        self.assertTrue(all(call.args == ("status",) for call in self.hid.await_args_list))

    def test_screenshot_stops_if_permission_attachment_or_frame_expires_while_waiting(self):
        reference = self.screenshot_reference()

        def replug():
            self.guard.attachment_id = lambda: "attachment-2"

        with self.assertRaises(PermissionError):
            self.adapter.trigger_screenshot(reference, Mock(side_effect=PermissionError))
        with patch.object(self.adapter, "clock", side_effect=[1000.5, 1010]), self.assertRaises(HardwareUnavailable):
            self.adapter.trigger_screenshot(reference, Mock())
        with self.assertRaises(HardwareUnavailable):
            self.adapter.trigger_screenshot(reference, replug)
        with self.assertRaises(HardwareUnavailable):
            self.adapter.trigger_screenshot(reference, Mock())
        self.assertTrue(all(call.args == ("status",) for call in self.hid.await_args_list))

    def test_uncertain_screenshot_is_not_retried_and_releases_attachment(self):
        reference = self.screenshot_reference()
        self.hid.side_effect = [self.hid.return_value, TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.adapter.trigger_screenshot(reference, Mock())
        self.assertEqual([call.args[0] for call in self.hid.await_args_list], ["status", "key"])
        self.assertIsNone(expected_attachment.get())

    def test_authorized_keepalive_renews_mirroring_without_waiting_for_a_frame(self):
        request_capture = Mock()
        self.adapter.request_capture = request_capture
        self.assertTrue(self.adapter.keepalive(admission=Mock()))
        request_capture.assert_called_once_with(wait=0)
        self.assertEqual([call.args[0] for call in self.hid.await_args_list], ["status", "key"])

    def test_keepalive_sends_nothing_to_another_phone(self):
        # The private connector's wake: a check called without the daemon's status once crashed every
        # action look on a charger.
        self.adapter.request_capture = Mock()
        self.hid.return_value["peer"] = "00:11:22:33:44:55"
        self.assertFalse(self.adapter.keepalive())
        self.assertEqual([call.args[0] for call in self.hid.await_args_list], ["status"])

    def test_stale_frame_and_unverified_wireless_capture_are_rejected(self):
        self.source.mtime = 990
        with self.assertRaises(RuntimeError):
            self.adapter.capture()
        self.source.mtime = 1000
        self.adapter.state_reader = lambda: dict(state="mirroring", backend="airplay")
        with self.assertRaises(RuntimeError):
            self.adapter.capture()

    def test_tap_uses_verified_native_coordinates(self):
        self.adapter.execute(dict(action=action(x=700, y=1600)), self.observed)
        self.pointer.tap.assert_awaited_once_with(700, 1600, verify=True)

    def test_absolute_pointer_taps_without_searching_for_the_cursor(self):
        self.adapter.absolute = True
        self.adapter.execute(dict(action=action(x=585, y=1266)), self.observed)
        calls = [call.args[0] for call in self.hid.await_args_list]
        # Two reports, a phone whose cursor had faded can drop one: first one unit away, then the point itself,
        # because iOS ignores a report that repeats the last absolute position.
        self.assertEqual(calls[1:4], ["mouse_abs", "mouse_abs", "mouse_click"])
        point = dict(x=round(585 / 1170 * 32767), y=round(1266 / 2532 * 32767))
        self.assertEqual([sent.kwargs for sent in self.hid.await_args_list[1:3]],
                         [dict(x=point["x"] - 1, y=point["y"] - 1), point])
        self.pointer.tap.assert_not_awaited()

    def test_absolute_pointer_falls_back_when_the_phone_is_sideways(self):
        self.adapter.absolute = True
        self.source.width, self.source.height = 2532, 1170
        self.adapter.execute(dict(action=action(x=700, y=600)), dict(width=2532, height=1170))
        self.pointer.tap.assert_awaited_once_with(700, 600, verify=True)

    def test_with_the_screen_check_off_the_cursor_stays_where_it_pressed(self):
        # Parking only served the screen-changed check, which is off by default.
        self.adapter.execute(dict(action=action(x=700, y=1600)), self.observed)
        self.adapter.execute(dict(action=action("scroll", direction="down", amount=600)), self.observed)
        self.assertEqual(self.pointer.home.await_count, 0)
        self.assertEqual(self.sleeps, [])

    @patch.dict(os.environ, {"AIRTAP_SCREEN_GUARD": "all"})
    def test_cursor_is_parked_after_a_tap_or_scroll_but_not_after_keys(self):
        # A cursor left on a control fades a few seconds later, which changes the screen the next decision saw.
        self.adapter.execute(dict(action=action(x=700, y=1600)), self.observed)
        self.adapter.execute(dict(action=action("scroll", direction="down", amount=600)), self.observed)
        self.assertEqual(self.pointer.home.await_count, 2)
        self.adapter.execute(dict(action=action("key", key="ESC")), self.observed)
        self.assertEqual(self.pointer.home.await_count, 2)
        self.assertEqual(self.sleeps, [1.0, 1.0])  # the app handles the tap before the cursor leaves

    @patch.dict(os.environ, {"AIRTAP_SCREEN_GUARD": "tasks"})
    def test_a_failed_park_does_not_hide_that_the_tap_was_sent(self):
        self.pointer.home.side_effect = RuntimeError("Bluetooth dropped")
        self.adapter.execute(dict(action=action(x=700, y=1600)), self.observed)
        self.pointer.tap.assert_awaited_once()

    def test_message_draft_shortcuts_send_paste_and_clear_without_submitting(self):
        self.adapter.execute(dict(action=action("key", key="CLIPBOARD_PASTE")), self.observed)
        self.adapter.execute(dict(action=action("key", key="MESSAGE_DRAFT_CLEAR")), self.observed)
        self.assertEqual([call.kwargs["combo"] for call in self.hid.await_args_list if call.args == ("key",)],
                         ["cmd+v", "cmd+a", "backspace"])

    def test_unverified_pointer_reports_that_no_input_was_sent(self):
        self.pointer.tap.side_effect = PointerUnverified("no button input was sent: AssistiveTouch is probably off")
        with self.assertRaisesRegex(InputNotSent, "AssistiveTouch"):
            self.adapter.execute(dict(action=action()), self.observed)
        self.pointer.drag.side_effect = PointerUnverified("no button input was sent")
        with self.assertRaises(InputNotSent):
            self.adapter.execute(dict(action=action("scroll", direction="down", amount=600)), self.observed)

    def test_bluetooth_not_ready_reports_that_no_input_was_sent(self):
        self.hid.return_value["connected"] = False
        with self.assertRaises(InputNotSent):
            self.adapter.execute(dict(action=action()), self.observed)
        self.pointer.tap.assert_not_awaited()

    def test_the_log_says_why_bluetooth_was_not_ready_once_per_cause_and_when_it_is_again(self):
        # The refusal is one sentence whatever the cause; the log used to have no more than that.
        ready = dict(self.hid.return_value)
        with self.assertLogs("airtap.charger.ios_hardware", "INFO") as logs:
            for status in ({"connected": False, "keys_refused": True}, {"connected": False, "keys_refused": True},
                           {"connected": False, "keys_refused": False, "pairing_open": True}):
                self.hid.return_value = {**ready, **status}
                with self.assertRaisesRegex(InputNotSent, "Configured phone's Bluetooth input is not ready$"):
                    self.adapter.execute(dict(action=action()), self.observed)
            self.hid.return_value = ready
            self.adapter.execute(dict(action=action()), self.observed)
        said = [line.split(":", 2)[2] for line in logs.output if "Bluetooth input" in line]
        self.assertEqual(said, ["Bluetooth input is not ready: keys_refused", "Bluetooth input is not ready: pairing_open",
                                "Bluetooth input is ready again; it was not, for: pairing_open"])

    def test_wrong_peer_or_disabled_input_never_taps(self):
        self.hid.return_value["peer"] = "00:11:22:33:44:55"
        with self.assertRaises(RuntimeError):
            self.adapter.execute(dict(action=action()), self.observed)
        self.adapter.input_enabled = False
        with self.assertRaises(RuntimeError):
            self.adapter.execute(dict(action=action()), self.observed)
        self.pointer.tap.assert_not_awaited()

    def test_home_uses_consumer_menu_spotlight_uses_cmd_space_and_unicode_is_not_silently_changed(self):
        self.adapter.execute(dict(action=action("key", key="HOME")), self.observed)
        self.hid.assert_any_await("consumer", usage=HOME_CONSUMER_USAGE)
        self.assertFalse(any(call.args == ("key",) and call.kwargs.get("combo") == "cmd+h"
                             for call in self.hid.await_args_list))
        self.hid.reset_mock()
        self.adapter.execute(dict(action=action("key", key="SPOTLIGHT")), self.observed)
        self.hid.assert_any_await("key", combo=SPOTLIGHT_COMBO)
        self.hid.reset_mock()
        with self.assertRaises(RuntimeError):
            self.adapter.execute(dict(action=action("type", text="hello 🐱")), self.observed)
        self.assertFalse(any(call.args == ("type",) for call in self.hid.await_args_list))

    def test_runtime_types_straight_equivalents_of_curly_apostrophes_and_em_dashes(self):
        capture = Mock()
        capture.capture.return_value = Frame(1170, 2532, text="Message composer", attachment_id="attachment-1")
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(capture, self.adapter, Path(directory))
            try:
                observation = runtime.observe()
                command = dict(commandId="message", sessionId="session", expectedObservationId=observation["id"],
                               action=action("type", text="I’m ready—thanks."))
                receipt = runtime.execute(command)
                self.assertEqual(receipt["status"], "executed")
                self.assertEqual(runtime.execute(command), receipt)
            finally:
                runtime.close()
        self.assertEqual([call.kwargs["text"] for call in self.hid.await_args_list if call.args == ("type",)],
                         ["I'm ready-thanks."])

    def test_runtime_types_the_keys_that_typographic_punctuation_stands_for(self):
        # Curly double quotes, an en dash, an ellipsis and a space that does not break are what writing software and
        # models put in a message. None of them was typed before: the whole message was refused.
        capture = Mock()
        capture.capture.return_value = Frame(1170, 2532, text="Message composer", attachment_id="attachment-1")
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(capture, self.adapter, Path(directory))
            try:
                observation = runtime.observe()
                command = dict(commandId="message", sessionId="session", expectedObservationId=observation["id"],
                               action=action("type", text="She said \u201cyes\u201d \u2013 at 5\u00a0pm\u2026 \u2018ok\u2019\u200b \u00absure\u00bb 2\u00d73 \u2022 done"))
                self.assertEqual(runtime.execute(command)["status"], "executed")
            finally:
                runtime.close()
        self.assertEqual([call.kwargs["text"] for call in self.hid.await_args_list if call.args == ("type",)],
                         ['She said "yes" - at 5 pm... \'ok\' "sure" 2x3 * done'])

    def test_runtime_keeps_other_unicode_out_of_keyboard_input(self):
        capture = Mock()
        capture.capture.return_value = Frame(1170, 2532, text="Message composer", attachment_id="attachment-1")
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(capture, self.adapter, Path(directory))
            try:
                observation = runtime.observe()
                for kind, contents in (("type", "I’m at the café"), ("type", "こんにちは"), ("type", "Ready 👍"),
                                       ("type_secret", "exact—secret"), ("type_private", "exact—value")):
                    with self.subTest(kind=kind, contents=contents):
                        command = dict(commandId=kind, sessionId="session", expectedObservationId=observation["id"],
                                       action=action(kind, text=contents if kind == "type" else "sealed"))
                        open_sealed = Mock(return_value=contents)
                        receipt = runtime.execute(command, secret=open_sealed)
                        self.assertEqual(receipt["status"], "rejected")
                        self.assertEqual(receipt["message"],
                                         "No input was sent: Text contains characters this charger's keyboard cannot type")
                        self.assertFalse(any(call.args == ("type",) for call in self.hid.await_args_list))
                        if kind != "type":
                            open_sealed.assert_called_once_with()
                        observation = runtime.observe()
            finally:
                runtime.close()

    def test_notification_center_swipes_down_from_the_native_top_center(self):
        self.adapter.absolute = True
        self.pointer.bounds = lambda: (55, 55, 1115, 2477)
        self.pointer.move_by = AsyncMock()
        self.adapter.execute(dict(action=action("key", key="NOTIFICATION_CENTER")), self.observed)
        calls = self.hid.await_args_list
        self.assertEqual([call.args[0] for call in calls], ["status", "mouse_abs", "mouse_abs", "mouse_button", "mouse_button"])
        self.assertEqual([call.kwargs for call in calls[1:]], [
            dict(x=16383, y=1), dict(x=16384, y=0), dict(mask=1, down=True), dict(mask=1, down=False),
        ])
        self.pointer.move_by.assert_awaited_once_with(0, 2532 * .65 - 55, fling=True)
        self.pointer.drag.assert_not_awaited()

    def test_notification_center_releases_the_button_after_a_failed_move(self):
        self.adapter.absolute = True
        self.pointer.bounds = lambda: (55, 55, 1115, 2477)
        self.pointer.move_by = AsyncMock(side_effect=RuntimeError("Bluetooth dropped"))
        with self.assertRaisesRegex(RuntimeError, "Bluetooth dropped"):
            self.adapter.execute(dict(action=action("key", key="NOTIFICATION_CENTER")), self.observed)
        self.assertEqual(self.hid.await_args.kwargs, dict(mask=1, down=False))

    def test_notification_center_uses_the_verified_top_boundary_in_relative_mode(self):
        self.pointer.bounds = lambda: (55, 55, 1115, 2477)
        self.adapter.execute(dict(action=action("key", key="NOTIFICATION_CENTER")), self.observed)
        self.pointer.drag.assert_awaited_once_with(585, 55, 585, 2532 * .65, verify=True, fling=True)
        self.source.width, self.source.height = 2532, 1170
        with self.assertRaisesRegex(InputNotSent, "upright iPhone"):
            self.adapter.execute(dict(action=action("key", key="NOTIFICATION_CENTER")), dict(width=2532, height=1170))
        self.assertEqual(self.pointer.drag.await_count, 1)

    def test_scroll_is_a_verified_bounded_drag(self):
        self.adapter.execute(dict(action=action("scroll", direction="down", amount=2000)), self.observed)
        call = self.pointer.drag.await_args
        x1, y1, x2, y2 = call.args
        self.assertEqual(x1, x2)
        self.assertGreater(y1, y2)
        self.assertAlmostEqual(y1 - y2, 2532 * 0.6)  # 2000 px asked: held to the limit up and down
        self.assertTrue(call.kwargs["verify"])
        self.assertFalse(call.kwargs["fling"])  # a list stays where it was dragged

    def test_up_and_down_scroll_up_to_60_percent_and_the_screen_check_covers_the_same_drag(self):
        # In testing (test iPhone, the Uber Eats order list and Settings > Apps): asked for 60% of the
        # height a list moved 56% of it, 26 times in 28, and none of 46 scrolls of 25% to 70% glided on. The drag
        # runs through the middle, so at 60% it starts 20% from the top or bottom. At 70% it starts 15% from the
        # top: on Uber Eats that is its strip of tabs, and the list did not move, 2 of 2.
        self.adapter.absolute = True
        self.pointer.move_by = AsyncMock(return_value=0)
        for direction, amount, travel in (("down", 2000, 2532 * 0.6), ("up", 2000, 2532 * 0.6), ("down", 1200, 1200),
                                          ("right", 2000, 1170 * 0.65), ("left", 300, 300)):
            scroll = action("scroll", direction=direction, amount=amount)
            self.adapter.execute(dict(action=scroll), self.observed)
            dx, dy = self.pointer.move_by.await_args.args
            self.assertAlmostEqual(abs(dx) + abs(dy), travel, msg=direction)
            # What the screen check compares before a scroll is the path of that same drag, 5% of the width around it.
            x0, y0, x1, y1 = DeviceRuntime._input_region(scroll, 1170, 2532)
            along = y1 - y0 if direction in ("up", "down") else x1 - x0
            self.assertAlmostEqual(along, travel + 2 * 0.05 * 1170, delta=2, msg=direction)

    def test_a_scroll_with_a_point_drags_from_that_point_and_the_screen_check_covers_that_drag(self):
        # `scroll-from`: the phone agent drags the AssistiveTouch menu button off a control,
        # here down along the right edge: the finger starts on the button and moves 400 px down ("up" scroll).
        self.assertTrue(IOSHardware.scroll_from_available)
        scroll = action("scroll", direction="up", amount=400, x=1110, y=300)
        self.adapter.execute(dict(action=scroll), self.observed)  # relative pointer
        self.assertEqual(self.pointer.drag.await_args.args, (1110, 300, 1110, 700))
        self.adapter.absolute = True
        self.pointer.move_by = AsyncMock(return_value=0)
        aims = []

        async def aim(x, y, current, **_):
            aims.append((x, y))

        self.adapter._aim = aim
        self.adapter.execute(dict(action=scroll), self.observed)
        self.assertEqual(aims[-1], (1110, 300))
        self.assertEqual(self.pointer.move_by.await_args.args[:2], (0, 400))
        half = 0.05 * 1170
        self.assertEqual(DeviceRuntime._input_region(scroll, 1170, 2532),
                         (int(1110 - half), int(300 - half), int(1110 + half) + 1, int(700 + half) + 1))

    def test_drag_path_holds_button_along_points_and_screen_check_covers_bounding_box(self):
        self.assertTrue(IOSHardware.drag_path_available)
        pts = [dict(x=300, y=500), dict(x=420, y=420), dict(x=540, y=500), dict(x=420, y=620)]
        drag = action("drag", points=pts)
        # Relative mode delegates to pointer.drag_path with verify=True.
        self.adapter.execute(dict(action=drag), self.observed)
        self.pointer.drag_path.assert_awaited_once()
        self.assertEqual(self.pointer.drag_path.await_args.args[0], [(300, 500), (420, 420), (540, 500), (420, 620)])
        self.assertTrue(self.pointer.drag_path.await_args.kwargs["verify"])

        # Absolute mode aims at the first point, holds the button through move_path, pauses, and releases.
        self.adapter.absolute = True
        self.pointer.move_path = AsyncMock(return_value=12)
        aims = []

        async def aim(x, y, current, **_):
            aims.append((x, y))

        self.adapter._aim = aim
        self.sleeps.clear()
        self.hid.reset_mock()
        self.adapter.execute(dict(action=drag), self.observed)
        self.assertEqual(aims, [(300, 500)])
        self.assertEqual(self.pointer.plan_path.call_args.args[0], [(300, 500), (420, 420), (540, 500), (420, 620)])
        self.pointer.move_path.assert_awaited_once_with([(0, -16, 12)])
        button_calls = [call.kwargs for call in self.hid.await_args_list if call.args == ("mouse_button",)]
        self.assertEqual(button_calls, [dict(mask=1, down=True), dict(mask=1, down=False)])
        self.assertGreater(self.sleeps[-1], 0.35)

        # Mid-drag move_path failure still releases the button.
        self.hid.reset_mock()
        self.pointer.move_path = AsyncMock(side_effect=RuntimeError("Bluetooth dropped"))
        with self.assertRaisesRegex(RuntimeError, "Bluetooth dropped"):
            self.adapter.execute(dict(action=drag), self.observed)
        self.assertEqual(self.hid.await_args.kwargs, dict(mask=1, down=False))

        # A drag too long to finish is refused with its reason, before anything moves.
        self.hid.reset_mock()
        aims.clear()
        self.pointer.plan_path = Mock(side_effect=PointerUnverified("Use fewer points or a shorter path"))
        with self.assertRaisesRegex(InputNotSent, "fewer points"):
            self.adapter.execute(dict(action=drag), self.observed)
        self.assertEqual((aims, [call.args for call in self.hid.await_args_list]), ([], [("status",)]))
        self.pointer.plan_path = Mock(return_value=[])

        # Aim failure before pressing the button raises InputNotSent with no button press.
        self.hid.reset_mock()

        async def fail_aim(x, y, current, **_):
            raise RuntimeError("aim failed")

        self.adapter._aim = fail_aim
        with self.assertRaisesRegex(InputNotSent, "aim failed"):
            self.adapter.execute(dict(action=drag), self.observed)
        self.assertFalse(any(call.args == ("mouse_button",) for call in self.hid.await_args_list))

        # The screen-unchanged check covers the bounding box of the whole path padded by 5% of width.
        half = 0.05 * 1170
        self.assertEqual(DeviceRuntime._input_region(drag, 1170, 2532),
                         (int(300 - half), int(420 - half), int(540 + half) + 1, int(620 + half) + 1))

    def test_a_flick_goes_straight_and_is_let_go_while_moving(self):
        self.assertTrue(IOSHardware.flick_available)
        up = action("drag", points=[dict(x=520, y=1900), dict(x=500, y=200)], flick=True)
        self.adapter.execute(dict(action=up), self.observed)
        self.pointer.drag.assert_awaited_once_with(520, 1900, 520, 200, fling=True, verify=True)

        self.adapter.absolute = True
        events = []
        self.adapter._aim = AsyncMock(side_effect=lambda x, y, *_: events.append(("aim", x, y)))
        self.pointer.move_by = AsyncMock(side_effect=lambda dx, dy, **how: events.append(("move", dx, dy, how)))
        self.hid.side_effect = lambda command, **values: (
            events.append((command, values["down"])) if command == "mouse_button" else self.hid.return_value)
        side = action("drag", points=[dict(x=1000, y=900), dict(x=100, y=930)], flick=True)
        for flick, moved in ((up, (0, -1700)), (side, (-900, 0))):
            events.clear()
            self.sleeps.clear()
            self.adapter.execute(dict(action=flick), self.observed)
            start = flick["points"][0]
            self.assertEqual(events, [("aim", start["x"], start["y"]), ("mouse_button", True),
                                      ("move", *moved, dict(fling=True)), ("mouse_button", False)])
            self.assertEqual(self.sleeps, [.12])  # nothing after the movement: a pause there would stop it

    def test_every_scroll_drags_stops_and_releases_within_its_limit(self):
        # In a calendar task, a stopped drag of 30% of the width turned the Home Screen page
        # 7 times in 17. Sideways now goes up to 65%, so a page turn can cross halfway; a short ask stays short.
        for amount in (300, 900, 2000):
            self.pointer.drag.reset_mock()
            self.adapter.execute(dict(action=action("scroll", direction="right", amount=amount)), self.observed)
            x1, y1, x2, y2 = self.pointer.drag.await_args.args
            self.assertEqual(y1, y2)
            self.assertAlmostEqual(x1 - x2, min(amount, 1170 * 0.65))
            self.assertFalse(self.pointer.drag.await_args.kwargs["fling"])
        self.assertGreater(x1 - x2, 1170 / 2)  # past halfway, centred: starts 82.5% across, ends 17.5%
        self.assertAlmostEqual(x1, 1170 * 0.825)
        self.adapter.absolute = True
        self.pointer.move_by = AsyncMock(return_value=0)
        for direction in ("down", "up", "left", "right"):
            self.sleeps.clear()
            self.adapter.execute(dict(action=action("scroll", direction=direction, amount=2000)), self.observed)
            self.assertIn(0.35, self.sleeps, direction)  # pointer.release_pause: held still until the link catches up
            self.assertFalse(self.pointer.move_by.await_args.kwargs["fling"], direction)
            dx, dy = self.pointer.move_by.await_args.args
            self.assertLessEqual(abs(dx), 1170 * 0.65 + 0.001, direction)
            self.assertLessEqual(abs(dy), 2532 * 0.6 + 0.001, direction)

    def test_zoom_pan_warning_logs_only_on_full_frame_unpressed_shift(self):
        before = jpeg_frame((30, 30, 30))
        same = jpeg_frame((32, 32, 32))
        panned = jpeg_frame((220, 220, 220))
        with patch("airtap.charger.ios_hardware.LOG.warning") as warn:
            self.assertFalse(warn_if_zoom_pan(before, same))
            warn.assert_not_called()
        with self.assertLogs("airtap.charger.ios_hardware", level="WARNING") as logged:
            self.assertTrue(warn_if_zoom_pan(before, panned))
        self.assertIn("Accessibility Zoom viewport panning", logged.output[0])

    def test_a_drag_holds_still_until_its_reports_can_have_reached_the_phone(self):
        # Over Bluetooth LE a report reaches the phone well after it is written (in testing, about 30 ms a
        # report). Let go 0.35 s after writing 26, the button-up came right behind the movement: a flick.
        self.adapter.absolute = True
        self.pointer.move_by = AsyncMock(return_value=26)
        self.adapter.execute(dict(action=action("scroll", direction="right", amount=300)), self.observed)
        released = [call for call in self.hid.await_args_list if call.args[0] == "mouse_button" and not call.kwargs["down"]]
        self.assertEqual(len(released), 1)
        self.assertAlmostEqual(self.sleeps[-1], 0.35 + 26 * (0.03 - 0.008))

    def test_an_up_or_down_scroll_shows_the_phone_it_stopped_before_release_and_a_sideways_one_does_not(self):
        # iOS judges a release by the last movement it saw, and hears nothing while the pointer is held still.
        # In testing (test iPhone, Settings > Apps, 20 scrolls each way of holding, clear measurements
        # only): held silently, as until now, 7 of 16 glided on to 1.8-3.6 times what was asked; with zero-motion
        # reports through the hold 7 of 18; held 1.5 s 6 of 15; with one 1-count report after the drag 0 of 20.
        self.adapter.absolute = True
        self.pointer.move_by = AsyncMock(return_value=7)
        self.pointer.stop = AsyncMock(return_value=1)
        for direction, along in (("down", (0, -1)), ("up", (0, 1))):
            self.pointer.stop.reset_mock()
            self.hid.reset_mock()
            self.sleeps.clear()
            self.adapter.execute(dict(action=action("scroll", direction=direction, amount=600)), self.observed)
            self.pointer.stop.assert_awaited_once_with(*along, 7)
            self.assertAlmostEqual(self.sleeps[-1], 0.35 + 0.03 - 0.008, msg=direction)  # only the count is still on its way
            self.assertEqual(self.hid.await_args_list[-1].kwargs, dict(mask=1, down=False), direction)
        # Sideways is as it was: a page turn with the extra count has not been measured.
        for direction in ("left", "right"):
            self.pointer.stop.reset_mock()
            self.sleeps.clear()
            self.adapter.execute(dict(action=action("scroll", direction=direction, amount=300)), self.observed)
            self.pointer.stop.assert_not_awaited()
            self.assertAlmostEqual(self.sleeps[-1], 0.35 + 7 * (0.03 - 0.008), msg=direction)
        self.adapter.absolute = False  # the relative path asks the drag itself for the same
        for direction, stop in (("down", True), ("up", True), ("left", False), ("right", False)):
            self.adapter.execute(dict(action=action("scroll", direction=direction, amount=300)), self.observed)
            self.assertEqual(self.pointer.drag.await_args.kwargs["stop"], stop, direction)

    def test_an_aim_never_repeats_the_absolute_position_the_phone_saw_last(self):
        # Found in testing: iOS ignores an absolute report that repeats the last absolute position, wherever
        # relative moves have taken the pointer since. Aimed at one point, moved away, aimed there again: obeyed 0
        # times in 7 with the position sent twice, 8 in 8 with the first report one unit away. So of two scrolls
        # alike the second started where the first ended (10 of 10), and the third ran off the edge of the screen.
        self.adapter.absolute = True
        self.pointer.move_by = AsyncMock(return_value=7)
        self.pointer.stop = AsyncMock(return_value=1)
        scroll = dict(action=action("scroll", direction="down", amount=600))
        self.adapter.execute(scroll, self.observed)
        self.adapter.execute(scroll, self.observed)
        sent = [call.kwargs for call in self.hid.await_args_list if call.args[0] == "mouse_abs"]
        start = dict(x=round(585 / 1170 * 32767), y=round((1266 + 300) / 2532 * 32767))
        self.assertEqual(sent[1::2], [start, start])  # each aim ends on the point itself
        for before, after in zip(sent, sent[1:]):
            self.assertNotEqual(before, after)  # and no report repeats the one before it
        self.hid.reset_mock()
        self.adapter.execute(dict(action=action(x=0, y=0)), self.observed)  # the corner has no unit below it
        self.assertEqual([call.kwargs for call in self.hid.await_args_list if call.args[0] == "mouse_abs"],
                         [dict(x=1, y=1), dict(x=0, y=0)])

    def test_execute_run_tap_uses_warm_single_aim_and_falls_back_after_idle_or_non_tap(self):
        monotonic = [10.0]
        frame_reads = 0

        def read_frame():
            nonlocal frame_reads
            frame_reads += 1
            return self.source

        self.adapter.monotonic = lambda: monotonic[0]
        self.adapter.frame_reader = read_frame
        self.adapter.absolute = True
        current = Frame(1170, 2532, image=b"native-jpeg", mime_type="image/jpeg", attachment_id="attachment-1")

        # Tap 1 (cold): verifies Bluetooth status, reads frame, double-sends mouse_abs with 0.15 s settle.
        self.adapter.execute(dict(action=action(x=585, y=1266)), self.observed)
        self.assertEqual([c.args[0] for c in self.hid.await_args_list], ["status", "mouse_abs", "mouse_abs", "mouse_click"])
        self.assertEqual(self.sleeps, [ABSOLUTE_SETTLE_SECONDS, ABSOLUTE_SETTLE_SECONDS])
        self.assertEqual(frame_reads, 1)

        # Tap 2 within POINTER_ACTIVE_SECONDS: skips status + capture, single-sends mouse_abs(wake=False) with 0.04 s settle.
        monotonic[0] += 0.2
        self.hid.reset_mock()
        self.sleeps.clear()
        self.adapter.execute_run_tap(dict(action=action(x=600, y=1300)), self.observed, current)
        self.assertEqual([c.args[0] for c in self.hid.await_args_list], ["mouse_abs", "mouse_click"])
        self.assertEqual(self.hid.await_args_list[0].kwargs.get("wake"), False)
        self.assertEqual(self.sleeps, [ABSOLUTE_ACTIVE_SETTLE_SECONDS])
        self.assertEqual(frame_reads, 1)

        # After POINTER_ACTIVE_SECONDS idle fade: re-verifies Bluetooth status and double-sends cold mouse_abs.
        monotonic[0] += POINTER_ACTIVE_SECONDS + 0.1
        self.hid.reset_mock()
        self.sleeps.clear()
        self.adapter.execute_run_tap(dict(action=action(x=610, y=1310)), self.observed, current)
        self.assertEqual([c.args[0] for c in self.hid.await_args_list], ["status", "mouse_abs", "mouse_abs", "mouse_click"])
        self.assertNotIn("wake", self.hid.await_args_list[1].kwargs)
        self.assertEqual(self.sleeps, [ABSOLUTE_SETTLE_SECONDS, ABSOLUTE_SETTLE_SECONDS])
        self.assertEqual(frame_reads, 1)

        # A key action clears warm pointer state so the next run tap does a cold aim too.
        monotonic[0] += 0.1
        self.adapter.execute(dict(action=action("key", key="ESC")), self.observed)
        self.hid.reset_mock()
        self.sleeps.clear()
        self.adapter.execute_run_tap(dict(action=action(x=620, y=1320)), self.observed, current)
        self.assertEqual([c.args[0] for c in self.hid.await_args_list], ["status", "mouse_abs", "mouse_abs", "mouse_click"])

    def test_execute_run_tap_aim_failure_raises_input_not_sent_while_click_failure_propagates(self):
        monotonic = [10.0]
        self.adapter.monotonic = lambda: monotonic[0]
        self.adapter.absolute = True
        current = Frame(1170, 2532, image=b"native-jpeg", mime_type="image/jpeg", attachment_id="attachment-1")
        # Warm the pointer with an initial tap.
        self.adapter.execute(dict(action=action(x=585, y=1266)), self.observed)

        # Failure during mouse_abs (no button pressed) raises InputNotSent and clears warm state.
        async def fail_aim(cmd, **kwargs):
            if cmd == "mouse_abs":
                raise RuntimeError("Bluetooth link dropped")
            return dict(connected=True, peer="AA:BB:CC:DD:EE:FF", paused=False)

        self.adapter.hid_call = AsyncMock(side_effect=fail_aim)
        with self.assertRaisesRegex(InputNotSent, "Bluetooth link dropped"):
            self.adapter.execute_run_tap(dict(action=action(x=600, y=1300)), self.observed, current)
        self.assertFalse(self.adapter._pointer_warm("attachment-1"))

        # Re-warm and fail on mouse_click: button may have pressed, so the error propagates (not InputNotSent).
        self.adapter.hid_call = self.hid
        self.adapter.execute(dict(action=action(x=585, y=1266)), self.observed)

        async def fail_click(cmd, **kwargs):
            if cmd == "mouse_click":
                raise TimeoutError("HID daemon timed out")
            return dict(connected=True, peer="AA:BB:CC:DD:EE:FF", paused=False)

        self.adapter.hid_call = AsyncMock(side_effect=fail_click)
        with self.assertRaises(TimeoutError):
            self.adapter.execute_run_tap(dict(action=action(x=600, y=1300)), self.observed, current)
        self.assertFalse(self.adapter._pointer_warm("attachment-1"))


class AttachmentSessionTests(unittest.TestCase):
    def test_session_cannot_be_reused_after_unplug_even_after_restart(self):
        class Phone(SimulatedPhone):
            attachment = "boot:phone:1:2"

            def capture(self):
                return Frame(390, 844, text="test phone", attachment_id=self.attachment)

        phone = Phone()
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                observed = runtime.observe()
                command = dict(commandId="one", sessionId="session", expectedObservationId=observed["id"],
                               action=action("key", key="ENTER"))
                self.assertEqual(runtime.execute(command)["status"], "executed")
            finally:
                runtime.close()
            phone.attachment = "boot:phone:1:3"
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                command.update(commandId="two", expectedObservationId=runtime.observe()["id"])
                self.assertEqual(runtime.execute(command)["status"], "rejected")
                self.assertEqual(len(phone.actions), 1)
                command.update(commandId="three", sessionId="new-session", expectedObservationId=runtime.observe()["id"])
                self.assertEqual(runtime.execute(command)["status"], "executed")
            finally:
                runtime.close()

    def test_attachment_change_after_observation_never_dispatches(self):
        class Phone(SimulatedPhone):
            attachment = "first"

            def capture(self):
                return Frame(390, 844, text="same screen", attachment_id=self.attachment)

        phone = Phone()
        with tempfile.TemporaryDirectory() as directory:
            runtime = DeviceRuntime(phone, phone, Path(directory))
            try:
                observed = runtime.observe()
                phone.attachment = "second"
                receipt = runtime.execute(dict(commandId="one", sessionId="session",
                    expectedObservationId=observed["id"], action=action()))
                self.assertEqual(receipt["status"], "rejected")
                self.assertEqual(phone.actions, [])
            finally:
                runtime.close()


class PointerLandscapeScalingTests(unittest.IsolatedAsyncioTestCase):
    def portrait_calibration(self, *, disc=52.0):
        return Calibration(
            width=1170,
            height=2532,
            origin_x=50.0,
            origin_y=2480.0,
            max_x=1120.0,
            min_y=52.0,
            gains={"16": 38.7, "4": 5.27, "1": 0.576},
            disc=disc,
            device="SERIAL",
            measured=True,
        )

    def test_landscape_rotation_preserves_scale_disc_unit_and_edge_margins(self):
        cal = self.portrait_calibration(disc=52.0)
        ptr = Pointer(cal)
        portrait = SimpleNamespace(width=1170, height=2532)
        landscape = SimpleNamespace(width=2532, height=1170)

        with patch("airtap.hardware.ios_agent.pointer.latest_frame", return_value=portrait):
            self.assertAlmostEqual(ptr._scale(), 1.0)
            self.assertAlmostEqual(ptr._disc(), 52.0)
            self.assertAlmostEqual(ptr._unit(), 1170 / 498)
            self.assertEqual(ptr.bounds(), (50.0, 52.0, 1120.0, 2480.0))

        with patch("airtap.hardware.ios_agent.pointer.latest_frame", return_value=landscape):
            self.assertAlmostEqual(ptr._scale(), 1.0)
            self.assertAlmostEqual(ptr._disc(), 52.0)
            self.assertAlmostEqual(ptr._unit(), 1170 / 498)
            self.assertEqual(ptr.bounds(), (50.0, 52.0, 2482.0, 1118.0))
            # Edge taps inside the real ~50 px margins must not be falsely clamped as ~110 px.
            self.assertEqual(ptr.reachable(70.0, 80.0), (70.0, 80.0))
            self.assertEqual(ptr.reachable(2460.0, 1090.0), (2460.0, 1090.0))

        # Fallback disc sizing (cal.disc == 0) and default 498x1080 calibration also use short-side ratio.
        fallback_ptr = Pointer(self.portrait_calibration(disc=0.0))
        default_ptr = Pointer(Calibration.default())
        expected_k = 1170 / 498
        with patch("airtap.hardware.ios_agent.pointer.latest_frame", return_value=landscape):
            self.assertAlmostEqual(fallback_ptr._disc(), DISC_FRAME_PX * expected_k)
            self.assertAlmostEqual(default_ptr._scale(), expected_k)
            self.assertAlmostEqual(default_ptr._disc(), DISC_FRAME_PX * expected_k)
            left, top, right, bottom = default_ptr.bounds()
            self.assertAlmostEqual(left, 21.0 * expected_k)
            self.assertAlmostEqual(top, 22.0 * expected_k)
            self.assertAlmostEqual(right, 2532.0 - 21.0 * expected_k)
            self.assertAlmostEqual(bottom, 1170.0 - 22.0 * expected_k)

        # Calibration.generic() matches physical pixel density in both orientations.
        gen_portrait = Calibration.generic(1170, 2532)
        gen_landscape = Calibration.generic(2532, 1170)
        self.assertEqual(gen_landscape.gains, gen_portrait.gains)
        self.assertAlmostEqual(gen_landscape.origin_x, gen_portrait.origin_x)
        self.assertAlmostEqual(gen_landscape.min_y, gen_portrait.min_y)
        self.assertAlmostEqual(2532 - gen_landscape.max_x, 1170 - gen_portrait.max_x)
        self.assertAlmostEqual(1170 - gen_landscape.origin_y, 2532 - gen_portrait.origin_y)

    async def test_a_stopped_drag_ends_with_three_counts_apart_once_the_link_has_delivered_it(self):
        # In testing (test iPhone, Settings > Apps): the link's wait for the drag, 0.1 s, one 1-count
        # report, then 0.35 s and that report's own wait before the button comes up: 0 glides in 20 scrolls of a
        # quarter of the screen. A later run, scrolls of 57%: with that one count 6 of 77 went most of a screen
        # further; with three counts 0.12 s apart none of 72 did and 6 drifted about 7% of the screen; with three
        # 0.27 s apart none of 72 did and 1 drifted about 3%. Each count moved the pointer 17 px.
        ptr = Pointer(self.portrait_calibration())
        ptr.move_to = AsyncMock(return_value=PointerResult((585, 1500), (585, 1500), (0, 0), True))

        async def drag(**how):
            events = []

            async def move(sx, sy, count):
                events.append(("move", sx, sy, count))

            async def sleep(seconds):
                events.append(("sleep", round(seconds, 3)))

            async def hid(command, **values):
                events.append((command, values["down"]))

            ptr._stream, ptr.pos = move, (585.0, 1500.0)
            with patch("airtap.hardware.ios_agent.pointer.latest_frame", return_value=SimpleNamespace(width=1170, height=2532)), \
                    patch("airtap.hardware.ios_agent.pointer.asyncio.sleep", sleep), \
                    patch("airtap.hardware.ios_agent.pointer.hid_client.call", hid):
                await ptr.drag(585, 1500, 585, 1200, **how)
            return events

        # 300 px up is 7 reports of 16 counts, 5 of 4 and 5 of 1: 17 reports, each 22 ms behind on the link.
        self.assertEqual((await drag(stop=True))[-9:], [
            ("move", 0, -1, 5), ("sleep", round(17 * 0.022 + 0.1, 3)), ("move", 0, -1, 1),
            ("sleep", 0.27), ("move", 0, -1, 1), ("sleep", 0.27), ("move", 0, -1, 1),
            ("sleep", round(0.35 + 0.022, 3)), ("mouse_button", False)])
        self.assertEqual((await drag())[-3:], [
            ("move", 0, -1, 5), ("sleep", round(0.35 + 17 * 0.022, 3)), ("mouse_button", False)])
        # A fling lets go while moving: nothing may come between its fastest reports and the button.
        self.assertEqual((await drag(fling=True, stop=True))[-2:], [("move", 0, -16, 7), ("mouse_button", False)])

    async def test_landscape_move_by_sends_same_report_plan_as_portrait(self):
        ptr = Pointer(self.portrait_calibration())
        portrait = SimpleNamespace(width=1170, height=2532)
        landscape = SimpleNamespace(width=2532, height=1170)
        sent = {}

        for name, frame in (("portrait", portrait), ("landscape", landscape)):
            batches = []

            async def record(sx, sy, count):
                batches.append((sx, sy, count))

            ptr._stream = record
            with patch("airtap.hardware.ios_agent.pointer.latest_frame", return_value=frame):
                await ptr.move_by(240.0, -135.0)
            sent[name] = batches

        self.assertTrue(sent["portrait"])
        self.assertEqual(sent["landscape"], sent["portrait"])

    def test_vision_disc_detection_in_landscape_uses_short_side_kernel(self):
        import numpy as np

        h, w = 1170, 2532
        yy, xx = np.mgrid[:h, :w]

        def landscape_frame(cx, cy):
            pixels = np.full((h, w), 100, dtype=np.int16)
            # Radius 26 px (diameter 52 px = 22 * 1170 / 498), faint +14 contrast.
            # A 52x52 box filter scores ~11.0; an inflated width-based 112x112 filter scores ~2.4 (< 5.0).
            pixels[(xx - cx) ** 2 + (yy - cy) ** 2 <= 26 ** 2] = 114
            return pixels

        start, end = (1200.0, 500.0), (1310.0, 500.0)
        f0, f1 = landscape_frame(*start), landscape_frame(*end)

        a, b = pointer_pair(f0, f1, start, end, window=160)
        for measured, expected in ((a, start), (b, end)):
            self.assertIsNotNone(measured)
            self.assertAlmostEqual(measured[0], expected[0], delta=2.0)
            self.assertAlmostEqual(measured[1], expected[1], delta=2.0)

        discs = moved_discs(f0, f1)
        self.assertEqual(len(discs), 2)
        centers = sorted((d[0], d[1]) for d in discs)
        self.assertAlmostEqual(centers[0][0], start[0], delta=2.5)
        self.assertAlmostEqual(centers[0][1], start[1], delta=2.5)
        self.assertAlmostEqual(centers[1][0], end[0], delta=2.5)
        self.assertAlmostEqual(centers[1][1], end[1], delta=2.5)

    async def test_detect_orientation_corner_threshold_uses_short_side_in_landscape(self):
        import numpy as np

        ptr = Pointer(self.portrait_calibration())
        landscape = SimpleNamespace(width=2532, height=1170)
        blank = np.full((1170, 2532), 100, dtype=np.int16)

        with patch("airtap.hardware.ios_agent.pointer.latest_frame", return_value=landscape), \
                patch("airtap.hardware.ios_agent.pointer.hid_client.call", new_callable=AsyncMock), \
                patch("airtap.hardware.ios_agent.pointer.asyncio.sleep", new_callable=AsyncMock), \
                patch.object(ptr, "_frame_after", new_callable=AsyncMock, return_value=blank), \
                patch("airtap.hardware.ios_agent.pointer.gray", side_effect=lambda x: x):
            # (250, 250) is inside 0.12 * 2532 (~304) but outside 0.12 * 1170 (~140): must not count as a corner.
            with patch("airtap.hardware.ios_agent.pointer.moved_discs", return_value=[(250.0, 250.0, 20.0)]):
                self.assertFalse(await ptr.detect_orientation())
                self.assertEqual(ptr.rot, 0)

            # (55, 55) is genuinely in the top-left corner (< 0.12 * 1170): detects 90-degree rotation.
            with patch("airtap.hardware.ios_agent.pointer.moved_discs", return_value=[(55.0, 55.0, 20.0)]):
                self.assertTrue(await ptr.detect_orientation())
                self.assertEqual(ptr.rot, 90)


if __name__ == "__main__":
    unittest.main()
