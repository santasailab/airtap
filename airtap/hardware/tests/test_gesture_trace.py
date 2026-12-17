"""The shared adapter, HID socket protocol and daemon, with an in-memory stream and a simulated phone."""

import hashlib
import json
import logging
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from airtap.charger.ios_hardware import IOSHardware
from airtap.hardware.ios_agent import hid_client
from airtap.hardware.ios_agent.hid_core import NotConnected
from airtap.hardware.ios_agent.hid_descriptor import mouse_report
from airtap.hardware.tests.test_guards import Room


LOGGER = "ios-agent.hid.gesture"
ENABLED = {"IOS_AGENT_GESTURE_TRACE": "1"}


class GestureTraceTests(unittest.TestCase):
    def setUp(self):
        self.room = Room()
        self.daemon = self.room.charger()
        self.room.phone()
        self.requests = []
        self.enterContext(patch("asyncio.open_unix_connection", self.connect))
        self.screen = dict(width=1200, height=1800)
        image = SimpleNamespace(**self.screen, mtime=100, jpeg=b"private frame")
        self.adapter = IOSHardware(
            self.daemon.guard, self.room.PHONE, input_enabled=True, frame_reader=lambda: image,
            state_reader=lambda: dict(state="mirroring", backend="usb"), pointer=Mock(move_path=AsyncMock(return_value=0)),
            hid_call=hid_client.call, clock=lambda: 100, monotonic=lambda: 0)
        self.adapter.absolute = True
        self.addCleanup(self.adapter.close)
        self.tap = dict(commandId="untrusted id\nprivate text", action=dict(kind="tap", x=517, y=1028))

    async def connect(self, path):
        writer = Mock(drain=AsyncMock())

        async def answer():
            request = json.loads(writer.write.call_args.args[0])
            self.requests.append(request)
            return json.dumps(await self.daemon.dispatch(request)).encode()

        return SimpleNamespace(readline=answer), writer

    def phases(self, logs, kind):
        digest = hashlib.sha256(self.tap["commandId"].encode()).hexdigest()[:16]
        phases = []
        for record in logs.records:
            line = record.getMessage()
            self.assertRegex(line, rf"^Gesture tag={kind}-{digest} phase=[a-z_]+ mono_ms=[0-9]+$")
            phases.append(line.split("phase=")[1].split()[0])
        return phases

    def test_no_trace_by_default_even_if_the_request_supplies_a_tag(self):
        self.enterContext(patch.dict("os.environ", {"IOS_AGENT_GESTURE_TRACE": ""}))
        with self.assertNoLogs(LOGGER, "INFO"):
            self.adapter.execute(self.tap, self.screen)
            self.adapter._loop.run_until_complete(self.daemon.dispatch(dict(
                cmd="mouse_click", hold=0, expected_attachment="attachment-one", gesture_trace="tap-" + "a" * 16)))
        self.assertFalse(any("gesture_trace" in req for req in self.requests))
        self.assertEqual(self.room.sent()[-2:], [mouse_report(1), mouse_report()])

    @patch.dict("os.environ", ENABLED)
    def test_a_tap_and_a_run_tap_trace_only_the_aim_and_button_reports(self):
        with self.assertLogs(LOGGER, "INFO") as logs:
            self.adapter.execute(self.tap, self.screen)
            self.adapter.execute_run_tap(self.tap, self.screen, self.adapter.capture())
        self.assertEqual(self.phases(logs, "tap"), [
            "absolute_sent", "absolute_sent", "down_sent", "up_sent", "absolute_sent", "down_sent", "up_sent"])
        self.assertEqual(self.room.sent().count(mouse_report(1)), 2)
        self.assertNotIn("gesture_trace", self.requests[0])  # status
        self.assertNotIn("private text", str(self.requests))

    @patch.dict("os.environ", ENABLED)
    def test_a_scroll_groups_the_hold_movement_and_release(self):
        async def move(*args, **kwargs):
            await hid_client.call("mouse_stream", dx=1, dy=0, n=1, interval=0)
            return 1

        self.adapter.pointer.move_by = move
        action = dict(kind="scroll", direction="left", amount=120)
        with self.assertLogs(LOGGER, "INFO") as logs:
            self.adapter.execute(dict(self.tap, action=action), self.screen)
        self.assertEqual(self.phases(logs, "scroll"), [
            "absolute_sent", "absolute_sent", "down_sent", "motion_finished", "up_sent"])
        self.assertEqual(self.room.sent()[-3:], [mouse_report(1), mouse_report(1, 1, 0), mouse_report()])

    @patch.dict("os.environ", ENABLED)
    def test_a_failed_press_never_reports_success(self):
        send = self.daemon.keyboard.send

        def lose_press(report):
            if report == mouse_report(1):
                raise OSError("private failure")
            send(report)

        self.daemon.keyboard.send = lose_press
        with self.assertLogs(LOGGER, "INFO") as logs, self.assertRaises(NotConnected):
            self.adapter.execute(self.tap, self.screen)
        self.assertEqual(self.phases(logs, "tap"), [
            "absolute_sent", "absolute_sent", "down_failed", "request_failed"])
        self.assertNotIn(mouse_report(1), self.room.sent())

    @patch.dict("os.environ", ENABLED)
    def test_a_failed_release_is_traced_once_and_still_fails(self):
        send = self.daemon.keyboard.send

        def lose_release(report):
            if report == mouse_report() and self.room.sent()[-1:] == [mouse_report(1)]:
                raise OSError("private failure")
            send(report)

        self.daemon.keyboard.send = lose_release
        with self.assertLogs(LOGGER, "INFO") as logs, self.assertRaises(NotConnected):
            self.adapter.execute(self.tap, self.screen)
        self.assertEqual(self.phases(logs, "tap"), [
            "absolute_sent", "absolute_sent", "down_sent", "up_failed", "request_failed"])
        self.assertEqual(self.room.sent().count(mouse_report(1)), 1)
        self.assertEqual(self.daemon.core.buttons, 0)

    @patch.dict("os.environ", ENABLED)
    def test_invalid_tags_and_keyboard_input_cannot_write_trace_lines(self):
        with self.assertNoLogs(LOGGER, "INFO"):
            for cmd, tag in (("mouse_click", "tap-injected\nprivate"), ("mouse_click", ["tap"]), ("key", "tap-" + "b" * 16)):
                self.adapter._loop.run_until_complete(self.daemon.dispatch(dict(
                    cmd=cmd, hold=0, combo="enter", expected_attachment="attachment-one", gesture_trace=tag)))

    @patch.dict("os.environ", ENABLED)
    def test_a_log_error_does_not_interrupt_a_drag_or_its_release(self):
        action = dict(kind="drag", points=[dict(x=100, y=200), dict(x=200, y=300)])
        with patch.object(logging.getLogger(LOGGER), "info", side_effect=OSError("log unavailable")) as log:
            self.adapter.execute(dict(self.tap, action=action), self.screen)
        self.assertEqual(log.call_count, 4)
        self.assertEqual(self.room.sent()[-2:], [mouse_report(1), mouse_report()])
